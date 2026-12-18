# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""In-process fleet and deployment reads sharing one `HubCache` and credential-less TLS pool.

A child `agents-cli` pays startup overhead and a fresh TCP/TLS connection per
host. Here one `GcpClient` keeps a shared credential-less `HTTPAdapter` pool
between reads. Locally it uses single-user `LocalCredentials`; on the team
instance it uses `RequestCredentials`, creating an ephemeral per-request
`AuthorizedSession` bound to `current_person()` so no token or cookie is ever
shared between people while all per-person caches stay isolated by email.
"""

from __future__ import annotations

import contextvars
import json
import logging
import queue
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from google.agents.cli._credentials import LocalCredentials
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli._project import find_project_root
from google.agents.cli.deployments._telemetry_cache import active_telemetry_cache
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.hub import timing
from google.agents.cli.hub.cache import HubCache
from google.agents.cli.hub.executor import (
    DEPLOYMENT_OPS,
    EVAL_OPS,
    ActionsOp,
    AgentsListOp,
    AgentsSearchOp,
    EvalRunsSummaryOp,
    ExtensionActionsOp,
    ExtensionPanelsOp,
    ExtensionStatusOp,
    FastPathOperation,
    FleetMetricsOp,
    FleetOperation,
    PanelsOp,
    SignalDetailOp,
    SignalsOp,
    StreamableOperation,
    TabsOp,
)
from google.agents.cli.hub.fleet_snapshot import (
    FleetSnapshot,
    active_fleet_snapshot,
    active_workspace_loader,
    snapshot_key,
)
from google.agents.cli.hub.runner import CliResult, ExtensionScope, RunPlan

if TYPE_CHECKING:
    from google.agents.cli.extension._spec import ExtensionSpec
    from google.agents.cli.hub.executor import SpecsLoader

logger = logging.getLogger(__name__)


class InProcessFleet:
    """`FleetExecutor` for local in-process fleet reads sharing one `HubCache`.

    Handles `AgentsListOp`, `AgentsSearchOp`, `FleetMetricsOp`, `SignalsOp`,
    and `EvalRunsSummaryOp` directly from typed operation dataclasses so one
    `GcpClient` and one `HubCache` serve the whole Builder Home page load.
    """

    def __init__(
        self,
        credentials: LocalCredentials | None = None,
        *,
        client: GcpClient | None = None,
        cache: HubCache | None = None,
        project_dir: Path | None = None,
    ) -> None:
        if client is not None:
            self._client = client
        elif credentials is not None:
            self._client = GcpClient(credentials)
        else:
            raise ValueError("InProcessFleet requires credentials or client.")
        self._cache = cache if cache is not None else HubCache()
        self._project_dir = project_dir
        self._person_project_ids_lock = threading.Lock()
        self._person_project_ids: dict[str, Any] = {}

    def _workspace_loader(self, cwd: Path | None, user_dir: Path | None) -> Any:
        target_dir = self._project_dir or cwd or Path.cwd()
        eff_user_dir = user_dir if user_dir is not None else user_config_root()
        return self._cache.local_workspace(target_dir, eff_user_dir)

    def _project_ids_for_caller(self) -> Any:
        """Per-person `ProjectIdCache` on the team instance; None locally (uses PROCESS_PROJECT_IDS)."""
        from google.agents.cli._credentials import current_person

        person = current_person()
        if person is None:
            return None
        from google.agents.cli.hub.remote import ProjectIdCache

        with self._person_project_ids_lock:
            cache = self._person_project_ids.get(person.email)
            if cache is None:
                if len(self._person_project_ids) >= 256:
                    self._person_project_ids.clear()
                cache = ProjectIdCache()
                self._person_project_ids[person.email] = cache
            return cache

    @property
    def cache(self) -> HubCache:
        return self._cache

    def summarize_eval_runs(
        self,
        agents: Sequence[str],
        *,
        project: str | None = None,
        catalog_project: str | None = None,
        cwd: Path | None = None,
        user_config_dir: Path | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """`eval-runs-summary/v1` backed by the shared per-agent eval cache."""
        from google.agents.cli.eval._bundles import summarize_eval_runs

        config_dir = user_config_dir or user_config_root()
        return self._cache.summarize_evals(
            agents,
            loader=lambda missing: summarize_eval_runs(
                missing,
                project=project,
                catalog_project=catalog_project,
                cwd=cwd,
                user_config_dir=config_dir,
                client=self._client,
            ),
            project=project,
            catalog_project=catalog_project,
            cwd=cwd,
            user_config_dir=config_dir,
            refresh=refresh,
        )

    def run_op(self, op: FleetOperation, plan: RunPlan) -> CliResult:
        started = time.monotonic()
        try:
            with active_telemetry_cache(self._cache.telemetry):
                return self._dispatch(op, plan)
        finally:
            request = timing.current()
            if request is not None:
                request.add("cli", "in-process", (time.monotonic() - started) * 1000)

    def stream_op(self, op: StreamableOperation, plan: RunPlan) -> Iterator[str]:
        """Stream `AgentsListOp` or `SignalsOp` in process as JSONL event lines.

        The read starts in a thread before this returns, in a copy of this context.
        """
        if isinstance(op, SignalsOp):
            return self._stream_signals(op, plan)
        # Lazy import: the command module pulls in the listing code.
        from google.agents.cli.hub.agents_stream import AgentsStream

        lines: queue.Queue[str | None] = queue.Queue()
        stream = AgentsStream(lines.put)
        started = time.monotonic()
        request = timing.current()

        def read() -> None:
            try:
                stream.result(self._listing(op, plan, stream))
            except click.ClickException as e:
                stream.error(e.message)
            # A failed read must end the stream with an error, as a crashed child would.
            except Exception as e:
                logger.warning("The fleet read failed: %s", e)
                stream.error(f"{type(e).__name__}: {e}")
            finally:
                if request is not None:
                    request.add("cli", "in-process", (time.monotonic() - started) * 1000)
                lines.put(None)

        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(read,), daemon=True).start()
        return iter(lines.get, None)

    def _stream_signals(self, op: SignalsOp, plan: RunPlan) -> Iterator[str]:
        """Stream `SignalsOp` in process as JSONL lines as each producer completes."""
        lines: queue.Queue[str | None] = queue.Queue()
        started = time.monotonic()
        request = timing.current()

        def on_source(
            partial: dict[str, Any],
            source_id: str,
            pending: int,
            attention_pending: int,
        ) -> None:
            lines.put(
                json.dumps(
                    {
                        "type": "signals",
                        "source": source_id,
                        "pending": pending,
                        "attention_pending": attention_pending,
                        "document": partial,
                    },
                    allow_nan=False,
                )
            )

        def read() -> None:
            try:
                with active_telemetry_cache(self._cache.telemetry):
                    doc = self._signals(op, plan, on_source=on_source)
                lines.put(json.dumps({"type": "result", "result": doc}, allow_nan=False))
            except click.ClickException as e:
                lines.put(
                    json.dumps({"type": "error", "message": e.message}, allow_nan=False)
                )
            # A failed read must end the stream with an error, as a crashed child would.
            except Exception as e:
                logger.warning("The signals read failed: %s", e)
                lines.put(
                    json.dumps(
                        {"type": "error", "message": f"{type(e).__name__}: {e}"},
                        allow_nan=False,
                    )
                )
            finally:
                if request is not None:
                    request.add("cli", "in-process", (time.monotonic() - started) * 1000)
                lines.put(None)

        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(read,), daemon=True).start()
        return iter(lines.get, None)

    def _dispatch(self, op: FleetOperation, plan: RunPlan) -> CliResult:
        # Lazy import: the command modules pull in the listing, metrics, and signals code.
        from google.agents.cli.hub.cmd_agents_search import agents_search

        try:
            if isinstance(op, AgentsListOp):
                doc = self._listing(op, plan)
            elif isinstance(op, AgentsSearchOp):
                doc = agents_search(
                    self._client,
                    query=op.query,
                    cwd=plan.cwd,
                    project_ids=self._project_ids_for_caller(),
                )
            elif isinstance(op, FleetMetricsOp):
                doc = self._fleet_metrics(op, plan)
            elif isinstance(op, SignalsOp):
                doc = self._signals(op, plan)
            elif isinstance(op, SignalDetailOp):
                doc = self._signal_detail(op, plan)
            elif isinstance(op, EvalRunsSummaryOp):
                doc = self._eval_runs_summary(op, plan)
            elif isinstance(op, (*DEPLOYMENT_OPS, *EVAL_OPS)):
                with (
                    active_fleet_snapshot(self._peek_hub_snapshot(plan)),
                    active_workspace_loader(self._workspace_loader),
                ):
                    doc = op.execute_in_process(
                        self._client,
                        cwd=Path(plan.cwd),
                        user_config_dir=user_config_root(),
                    )
            else:
                raise click.UsageError(f"Unsupported fleet operation: {op!r}")
        except click.ClickException as e:
            return CliResult(
                e.exit_code,
                error=e.message,
                error_code=getattr(e, "code", ""),
            )
        # A failed read must answer as an error, as a crashed child would.
        except Exception as e:
            logger.warning("The fleet read failed: %s", e)
            return CliResult(1, error=f"{type(e).__name__}: {e}")
        return CliResult(0, payload=doc)

    def _run_agents_listing(
        self,
        *,
        project: str | None,
        include_all: bool,
        include_unlisted: bool,
        refresh: bool,
        cwd: Path,
        extensions: Sequence[ExtensionSpec],
        extension_rows: bool,
        with_lifecycle: bool = False,
        stream: Any = None,
        summarize_evals: Any = None,
    ) -> tuple[
        dict[str, Any], Mapping[tuple[str, str, str | None, str | None], Any], Any
    ]:
        from google.agents.cli.hub import cmd_agents_list

        # Respect test monkeypatches of `cmd_agents_list.agents_listing`; use typed result otherwise.
        if cmd_agents_list.agents_listing is cmd_agents_list._DEFAULT_AGENTS_LISTING:
            result = cmd_agents_list.read_agents_listing(
                self._client,
                project=project,
                include_all=include_all,
                include_unlisted=include_unlisted,
                refresh=refresh,
                cwd=cwd,
                extensions=extensions,
                extension_rows=extension_rows,
                with_lifecycle=with_lifecycle,
                stream=stream,
                summarize_evals=summarize_evals,
                project_ids=self._project_ids_for_caller(),
            )
            return result.document, result.deployments, result.workspace
        doc = cmd_agents_list.agents_listing(
            self._client,
            project=project,
            include_all=include_all,
            include_unlisted=include_unlisted,
            refresh=refresh,
            cwd=cwd,
            extensions=extensions,
            extension_rows=extension_rows,
            with_lifecycle=with_lifecycle,
            stream=stream,
            summarize_evals=summarize_evals,
        )
        return doc, {}, None

    def _listing(
        self, op: AgentsListOp, plan: RunPlan, stream: Any = None
    ) -> dict[str, Any]:
        """`hub agents list` for `op`; `stream` (an `AgentsStream`) hears each source."""
        cwd = Path(plan.cwd)
        key = snapshot_key(
            cwd=cwd,
            project=op.project,
            include_all=op.include_all,
            include_unlisted=op.include_unlisted,
            include_extensions=op.extension_rows,
            with_lifecycle=op.with_lifecycle,
        )
        loaded_deployments: dict[tuple[str, str, str | None, str | None], Any] = {}
        loaded_workspace: list[Any] = []

        def load() -> dict[str, Any]:
            doc, deployments, workspace = self._run_agents_listing(
                project=op.project,
                include_all=op.include_all,
                include_unlisted=op.include_unlisted,
                refresh=op.refresh,
                cwd=cwd,
                # Fleet rows come from user-scope extensions only.
                extensions=(
                    extension_set(None, user_config_root()).extensions
                    if op.extension_rows
                    else ()
                ),
                extension_rows=op.extension_rows,
                with_lifecycle=op.with_lifecycle,
                stream=stream,
                summarize_evals=(
                    (
                        lambda names: self.summarize_eval_runs(
                            names,
                            cwd=cwd,
                            user_config_dir=user_config_root(),
                            refresh=op.refresh,
                        )
                    )
                    if op.with_lifecycle
                    else None
                ),
            )
            loaded_deployments.update(deployments)
            if workspace is not None:
                loaded_workspace.append(workspace)
            return doc

        if stream is not None:
            if not op.refresh:
                pending, finish_fleet = self._cache.start_fleet_flight(key)
                if pending is not None:
                    return pending.result().listing
                assert finish_fleet is not None
                started = time.monotonic()
                try:
                    doc = load()
                    snap = FleetSnapshot(
                        doc,
                        include_extensions=key.include_extensions,
                        started_at=started,
                    )
                    snap.seed_deployments(loaded_deployments)
                    if loaded_workspace:
                        snap.seed_local_workspace(
                            cwd, user_config_root(), loaded_workspace[-1]
                        )
                    finish_fleet(snap, None)
                    return doc
                except BaseException as exc:
                    finish_fleet(None, exc)
                    raise
            keep = self._cache.fleet_keeper(key)
            doc = load()
            snap = keep(doc)
            snap.seed_deployments(loaded_deployments)
            if loaded_workspace:
                snap.seed_local_workspace(cwd, user_config_root(), loaded_workspace[-1])
            return doc
        if (
            not op.extension_rows
            and not op.refresh
            and not op.include_all
            and not op.include_unlisted
            and not op.with_lifecycle
        ):
            full = self._cache.peek_fleet(
                snapshot_key(cwd=cwd, project=op.project, include_extensions=True),
                allow_stale=False,
            )
            if full is not None:
                return full.core_listing()
        if (
            op.with_lifecycle
            and stream is None
            and not op.include_all
            and not op.include_unlisted
            and op.extension_rows
        ):

            def load_with_lifecycle() -> dict[str, Any]:
                from google.agents.cli.hub.cmd_agents_list import (
                    attach_lifecycle_to_listing,
                )

                base = self._canonical_snapshot(
                    plan, project=op.project, refresh=op.refresh
                )
                return attach_lifecycle_to_listing(
                    base.listing,
                    self._client,
                    user_config_root(),
                    cwd=cwd,
                    summarize=lambda names: self.summarize_eval_runs(
                        names,
                        cwd=cwd,
                        user_config_dir=user_config_root(),
                        refresh=op.refresh,
                    ),
                )

            # Outer read cache owns SWR; a miss or revalidation must never stamp stale rows as fresh.
            return self._cache.get_fleet(
                key, load_with_lifecycle, refresh=op.refresh, allow_stale=False
            ).listing
        snap = self._cache.get_fleet(key, load, refresh=op.refresh, allow_stale=False)
        snap.seed_deployments(loaded_deployments)
        if loaded_workspace:
            snap.seed_local_workspace(cwd, user_config_root(), loaded_workspace[-1])
        return snap.listing

    def _canonical_snapshot(
        self, plan: RunPlan, *, project: str | None, refresh: bool = False
    ) -> FleetSnapshot:
        """The shared canonical fleet snapshot (`extension_rows=True`) for this person."""
        cwd = Path(plan.cwd)
        key = snapshot_key(cwd=cwd, project=project, include_extensions=True)
        loaded_deployments: dict[tuple[str, str, str | None, str | None], Any] = {}
        loaded_workspace: list[Any] = []

        def _load_canonical() -> dict[str, Any]:
            doc, deployments, workspace = self._run_agents_listing(
                project=project,
                include_all=False,
                include_unlisted=False,
                refresh=refresh,
                cwd=cwd,
                extensions=extension_set(None, user_config_root()).extensions,
                extension_rows=True,
                with_lifecycle=False,
            )
            loaded_deployments.update(deployments)
            if workspace is not None:
                loaded_workspace.append(workspace)
            return doc

        snap = self._cache.get_fleet(
            key,
            _load_canonical,
            refresh=refresh,
            allow_stale=False,
        )
        snap.seed_deployments(loaded_deployments)
        if loaded_workspace:
            snap.seed_local_workspace(cwd, user_config_root(), loaded_workspace[-1])
        return snap

    def _peek_hub_snapshot(self, plan: RunPlan) -> FleetSnapshot | None:
        """Return any fresh canonical `FleetSnapshot` for this hub, never triggering a read."""
        for candidate in dict.fromkeys(
            p for p in (self._project_dir, Path(plan.cwd)) if p is not None
        ):
            snap = self._cache.peek_fleet(
                snapshot_key(cwd=candidate, include_extensions=True),
                allow_stale=False,
            )
            if snap is not None:
                return snap
        return None

    def _fleet_metrics(self, op: FleetMetricsOp, plan: RunPlan) -> dict[str, Any]:
        from google.agents.cli.deployments import _trace_quota
        from google.agents.cli.hub.cmd_fleet_metrics import fleet_metrics_document
        from google.agents.cli.hub.fleet_metrics import (
            Deployment,
            MetricsWindow,
            Readers,
            TurnReadingCache,
            read_deployment,
        )

        snapshot = self._canonical_snapshot(plan, project=op.project)

        def read_serving_cached(
            dep: Deployment,
            window: MetricsWindow,
            readers: Readers,
            turn_cache: TurnReadingCache | None = None,
        ) -> Any:
            dep_key = (
                dep.agent,
                dep.env,
                dep.target,
                dep.tier,
                dep.has_tier,
                op.project,
                op.catalog_project,
                op.include_turns,
            )
            return self._cache.get_serving_reading(
                op.range_id,
                dep_key,
                lambda: read_deployment(dep, window, readers, turn_cache),
            )

        config_dir = user_config_root()
        with _trace_quota.hub_caller():
            return fleet_metrics_document(
                self._client,
                range_id=op.range_id,
                agents=op.agents,
                project=op.project,
                catalog_project=op.catalog_project,
                include_turns=op.include_turns,
                cwd=Path(plan.cwd),
                user_config_dir=config_dir,
                snapshot=snapshot,
                read_serving=read_serving_cached,
                summarize_evals=lambda names: self.summarize_eval_runs(
                    names,
                    project=op.project,
                    catalog_project=op.catalog_project,
                    cwd=Path(plan.cwd),
                    user_config_dir=config_dir,
                ),
            )

    def _signals(
        self,
        op: SignalsOp,
        plan: RunPlan,
        *,
        on_source: Any = None,
    ) -> dict[str, Any]:
        from google.agents.cli.hub.cmd_signals import signals_document
        from google.agents.cli.hub.freshness import ACTIVITY
        from google.agents.cli.hub.signals.feed import PolledSource
        from google.agents.cli.hub.signals.views import ViewFilter

        user_dir = user_config_root()
        specs = extension_set(None, user_dir).extensions
        cwd = Path(plan.cwd)

        def poll_source(
            producer: Any,
            context: Any,
            loader: Any,
        ) -> PolledSource:
            ttl_seconds, stale_seconds = _signal_source_ttl(producer)
            if ttl_seconds <= 0 and stale_seconds <= 0:
                return loader()
            return self._cache.get_signal_source(
                source_id=producer.source_id,
                cwd=cwd,
                project=op.project,
                catalog_project=op.catalog_project,
                agents=context.scope.agents,
                loader=loader,
                ttl_seconds=ttl_seconds,
                stale_seconds=stale_seconds,
                refresh=op.refresh,
                allow_stale=not op.refresh,
            )

        def build(
            target_view: str,
            target_agents: tuple[str, ...],
            target_categories: tuple[str, ...],
            target_states: tuple[str, ...],
        ) -> dict[str, Any]:
            from google.agents.cli.deployments import _trace_quota

            snapshot = self._canonical_snapshot(plan, project=op.project)
            with active_fleet_snapshot(snapshot), _trace_quota.hub_caller():
                return signals_document(
                    self._client,
                    view=target_view,
                    agents=target_agents,
                    categories=target_categories,
                    states=target_states,
                    project=op.project,
                    catalog_project=op.catalog_project,
                    cwd=cwd,
                    user_config_dir=user_dir,
                    specs=specs,
                    snapshot=snapshot,
                    summarize_evals=lambda names, proj, cat_proj: (
                        self.summarize_eval_runs(
                            names,
                            project=proj,
                            catalog_project=cat_proj,
                            cwd=cwd,
                            user_config_dir=user_dir,
                            refresh=op.refresh,
                        )
                    ),
                    poll_source=poll_source,
                    on_source=on_source,
                )

        # Outer read cache owns SWR; a miss or revalidation must never stamp a stale feed as fresh.
        if not op.agents and not op.categories and not op.states:
            if op.view != "all" and not op.refresh:
                warm_all = self._cache.peek_signals_feed(
                    view="all",
                    cwd=cwd,
                    project=op.project,
                    catalog_project=op.catalog_project,
                    allow_stale=False,
                )
                if warm_all is not None:
                    raw_signals = warm_all.get("signals")
                    filtered = (
                        ViewFilter(op.view).apply_dicts(raw_signals)
                        if isinstance(raw_signals, list)
                        else []
                    )
                    return {**warm_all, "signals": filtered}
            doc = self._cache.get_signals_feed(
                view=op.view,
                cwd=cwd,
                project=op.project,
                catalog_project=op.catalog_project,
                loader=lambda: build(op.view, (), (), ()),
                freshness=ACTIVITY.lasting(30),
                refresh=op.refresh,
                allow_stale=False,
            )
            return dict(doc)
        return build(op.view, op.agents, op.categories, op.states)

    def _signal_detail(self, op: SignalDetailOp, plan: RunPlan) -> dict[str, Any]:
        from google.agents.cli.hub.cmd_signals import signal_detail_document

        user_dir = user_config_root()
        cwd = Path(plan.cwd)
        if op.signal_id.startswith("osv:"):
            specs = extension_set(None, user_dir).extensions
            snapshot = self._canonical_snapshot(plan, project=op.project)
            with active_fleet_snapshot(snapshot):
                return signal_detail_document(
                    self._client,
                    signal_id=op.signal_id,
                    agent=op.agent,
                    project=op.project,
                    catalog_project=op.catalog_project,
                    cwd=cwd,
                    user_config_dir=user_dir,
                    specs=specs,
                    snapshot=snapshot,
                )
        return signal_detail_document(
            self._client,
            signal_id=op.signal_id,
            agent=op.agent,
            project=op.project,
            catalog_project=op.catalog_project,
            cwd=cwd,
            user_config_dir=user_dir,
        )

    def _eval_runs_summary(self, op: EvalRunsSummaryOp, plan: RunPlan) -> dict[str, Any]:
        return self.summarize_eval_runs(
            op.agents,
            project=op.project,
            catalog_project=op.catalog_project,
            cwd=Path(plan.cwd),
            user_config_dir=user_config_root(),
        )

    def _cached_bindings_doc(
        self,
        spec: ExtensionSpec,
        plan: RunPlan,
        specs: Sequence[ExtensionSpec],
        user_config_dir: Path,
    ) -> Mapping[str, Any] | None:
        """Read unfiltered `extension-bindings/v1` through the shared `HubCache` entry."""
        from google.agents.cli.hub.bindings import (
            read_extension_bindings,
            run_user_scope_extension_hook,
        )
        from google.agents.cli.hub.freshness import CATALOG, extension_freshness

        bindings_plan = RunPlan(self._project_dir or plan.cwd, ExtensionScope.USER)
        freshness = extension_freshness(CATALOG, specs, spec.name, "bindings")
        args = ["hub", "bindings", spec.name, "--json"]

        def _load(args: Sequence[str], plan: RunPlan) -> CliResult:
            del args, plan
            doc = read_extension_bindings(
                spec.name,
                specs,
                lambda hook_args: run_user_scope_extension_hook(
                    hook_args, user_config_dir=user_config_dir
                ),
            )
            return CliResult(0, payload=doc.document())

        res = self._cache.get_read(
            _load,
            args,
            bindings_plan,
            freshness.ttl_seconds,
            stale_seconds=freshness.stale_seconds,
            variant=str(user_config_dir),
        )
        if res.returncode == 0 and isinstance(res.payload, Mapping):
            return res.payload
        return None

    def run_hook_op(
        self,
        op: FastPathOperation,
        plan: RunPlan,
        *,
        user_config_dir: Path,
        specs_loader: SpecsLoader,
        host: str = "local",
    ) -> CliResult | None:
        """Run an extension hook read op in-process, avoiding outer CLI child startup."""
        from google.agents.cli.hub.executor import _limiting_env_blocks_repo_scope

        if _limiting_env_blocks_repo_scope(plan):
            return None
        started = time.monotonic()
        project = (
            find_project_root(plan.cwd) if plan.scope is ExtensionScope.REPO else None
        )
        specs = specs_loader(project, user_config_dir)
        try:
            doc = self._execute_hook_op(op, plan, specs, user_config_dir, host=host)
        except Exception as e:
            logger.warning("In-process hook op %s failed: %s", type(op).__name__, e)
            return CliResult(1, error=f"{type(e).__name__}: {e}")
        if doc is None:
            return None
        elapsed_ms = (time.monotonic() - started) * 1000
        timing.record_entry("cli", "in-process", elapsed_ms)
        return CliResult(0, payload=doc)

    def _execute_hook_op(
        self,
        op: FastPathOperation,
        plan: RunPlan,
        specs: Sequence[ExtensionSpec],
        user_config_dir: Path,
        *,
        host: str = "local",
    ) -> dict[str, Any] | None:
        from google.agents.cli.extension._hook_dispatch import hook_runner

        if isinstance(op, PanelsOp):
            from google.agents.cli.hub.panels import (
                list_agent_panels,
                read_agent_panel,
            )

            run_hook = hook_runner(
                user_scope=True,
                id_token=lambda args: (
                    any(a == "--fleet" or a.startswith("--fleet=") for a in args)
                    or (len(args) >= 3 and args[2] == "bindings")
                ),
                user_config_dir=user_config_dir,
                cwd=plan.cwd,
            )

            def _read_bindings(spec: ExtensionSpec) -> Mapping[str, Any] | None:
                return self._cached_bindings_doc(spec, plan, specs, user_config_dir)

            panels_doc = (
                list_agent_panels(
                    op.agent,
                    specs,
                    run_hook,
                    target=op.target,
                    fleet=op.fleet,
                    read_bindings=_read_bindings,
                )
                if op.panel is None
                else read_agent_panel(
                    op.agent,
                    op.panel,
                    specs,
                    run_hook,
                    target=op.target,
                    fleet=op.fleet,
                    item=op.item,
                    read_bindings=_read_bindings,
                )
            )
            return panels_doc.document()

        if isinstance(op, ExtensionPanelsOp):
            from google.agents.cli.hub.panels import (
                list_extension_panels,
                read_extension_panel,
            )

            run_hook = hook_runner(
                user_scope=True,
                id_token=True,
                user_config_dir=user_config_dir,
                cwd=plan.cwd,
            )
            ext_panels_doc = (
                list_extension_panels(op.extension, specs, run_hook)
                if op.panel is None
                else read_extension_panel(op.extension, op.panel, specs, run_hook)
            )
            return ext_panels_doc.document()

        if isinstance(op, ExtensionActionsOp):
            import os

            from google.agents.cli.extension._hook_dispatch import HOST_ENV
            from google.agents.cli.hub import actions

            remote = host == "remote" or os.environ.get(HOST_ENV) == "remote"
            ctx = actions.ActionContext(remote=remote)
            run_hook = hook_runner(
                user_scope=True,
                id_token=False,
                timeout=actions.LIST_TIMEOUT_SECONDS,
                user_config_dir=user_config_dir,
                cwd=plan.cwd,
            )
            return actions.list_extension_actions(
                op.extension,
                specs,
                ctx=ctx,
                run_hook=run_hook,
            )

        if isinstance(op, ExtensionStatusOp):
            from google.agents.cli.hub.status import read_extension_status

            run_hook = hook_runner(
                user_scope=True,
                id_token=True,
                user_config_dir=user_config_dir,
                cwd=plan.cwd,
            )
            return read_extension_status(
                op.extension, specs, run_hook, fleet=op.fleet
            ).document()

        if isinstance(op, ActionsOp):
            import os

            from google.agents.cli._credentials import current_person
            from google.agents.cli.extension._hook_dispatch import (
                HOST_ENV,
                id_token_extensions,
            )
            from google.agents.cli.hub import actions

            remote = host == "remote" or os.environ.get(HOST_ENV) == "remote"
            person = current_person()
            ctx = actions.ActionContext(
                remote=remote,
                id_token_extensions=id_token_extensions(),
                has_id_token=person is not None and bool(person.cloud_run_token()),
            )
            run_hook = hook_runner(
                user_scope=True,
                id_token=remote,
                timeout=actions.LIST_TIMEOUT_SECONDS,
                user_config_dir=user_config_dir,
                cwd=plan.cwd,
            )
            return actions.list_actions(
                op.agent,
                specs,
                target=op.target,
                fleet=op.fleet,
                ctx=ctx,
                run_hook=run_hook,
            )

        if isinstance(op, TabsOp):
            from google.agents.cli.hub import _tab_target, tabs
            from google.agents.cli.hub.record_check import is_extension_target

            target, driver = _tab_target.target_and_driver(
                op.agent,
                op.target,
                op.driver,
                cwd=plan.cwd,
                user_config_dir=user_config_dir,
            )
            scopes = {s.name: s.scope for s in tabs.hook_extensions(specs)}
            ext_target = is_extension_target(target)
            row_fleet = op.fleet if ext_target else None
            pass_token = bool(op.fleet) or not ext_target
            run_hook = hook_runner(
                user_scope=lambda args: scopes.get(args[1]) == "user",
                id_token=pass_token,
                user_config_dir=user_config_dir,
                cwd=plan.cwd,
            )
            return tabs.resolve_agent_tabs(
                op.agent,
                specs,
                target,
                driver,
                run_hook,
                fleet=row_fleet,
            ).document()

        return None


_FAST_SIGNAL_SOURCES = frozenset({"deploy", "approvals", "governance"})
_HEAVY_SIGNAL_SOURCES = frozenset({"eval", "osv", "artifact_analysis"})


def _signal_source_ttl(producer: Any) -> tuple[float, float]:
    """Return `(ttl_seconds, stale_seconds)` for one signal producer."""
    raw_ttl = getattr(producer, "ttl_seconds", None)
    if raw_ttl is not None:
        ttl = float(raw_ttl)
        return (ttl, 0.0 if ttl == 0 else max(300.0, ttl * 10.0))
    source_id = getattr(producer, "source_id", "")
    if source_id in _FAST_SIGNAL_SOURCES:
        return (30.0, 300.0)
    if source_id in _HEAVY_SIGNAL_SOURCES:
        return (120.0, 900.0)
    return (60.0, 600.0)
