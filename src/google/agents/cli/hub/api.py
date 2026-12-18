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

"""Types shared by the hub server and its `/api/v1` routes.

Routes see only these types, never the HTTP server, so a route module stays a
plain function from `ApiRequest` to `ApiResponse` whatever serves it.
"""

from __future__ import annotations

import contextvars
import json
import queue
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import InitVar, dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote

from google.agents.cli._credentials import LocalCredentials, current_person
from google.agents.cli._json_output import ErrorCode
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli._project import find_project_root
from google.agents.cli._runner import agents_cli_argv
from google.agents.cli.deployments._cloud_trace import TRACE_QUOTA_ERROR_CODE
from google.agents.cli.deployments._gcp import DEPLOYMENT_NOT_FOUND_CODE
from google.agents.cli.hub.activity_feed import ActivityFeed
from google.agents.cli.hub.brand import Logo
from google.agents.cli.hub.cache import (
    LOCAL_SYNC_INTERVAL_SECONDS,
    CacheScope,
    HubCache,
    affects_for_scopes,
    scopes_for_job_operation,
    write_operation,
)
from google.agents.cli.hub.executor import (
    HubExecutor,
    HubOperation,
    StreamableOperation,
)
from google.agents.cli.hub.freshness import UNCACHED, Freshness
from google.agents.cli.hub.jobs import JobManager, Launcher
from google.agents.cli.hub.runner import (
    CliResult,
    CommandRunner,
    CommandStreamer,
    ExtensionScope,
    ParamError,
    PersonProjectIds,
    RunPlan,
    json_error_code,
    json_error_message,
    name_param,
    seeding_project_ids,
    text_param,
    without_values,
)
from google.agents.cli.hub.usage import HubUsage

API_PREFIX = "/api/v1"
# Skew notices a hub remembers; a caller cannot grow the set without bound.
MAX_WARNED_CLI_VERSIONS = 32
# Request bodies are small JSON option objects.
MAX_BODY_BYTES = 1024 * 1024
# Where the hub reverse-proxies each agent's runtime API server (`hub/runtime/`).
# The rest of the path after it goes to that agent's runtime unchanged.
RUNTIME_ROUTE = f"{API_PREFIX}/agents/{{agent}}/runtime"
# The same for a deployed environment's runtime, reached as the person.
DEPLOYED_RUNTIME_ROUTE = f"{API_PREFIX}/agents/{{agent}}/envs/{{env}}/runtime"
# The route table version this hub serves, and the oldest UI contract it still
# answers (hub-info/v1). MINOR grows with additive changes.
CONTRACT_VERSION = "1.1"
MIN_CONTRACT_VERSION = "1.0"
# The fleet read (route 1).
AGENTS_LIST_COMMAND = ("hub", "agents", "list")
# Metrics reads running at once on one hub, each with up to `metrics.PARALLEL`
# hooks, so a burst of people cannot start unbounded hook processes.
MAX_METRICS_READS = 2
# Per-person core `/agents/{agent}/traces` cache misses running at once on one hub.
MAX_TRACE_LIST_READS = 3
# A streamed read's answer: one JSON event per line.
NDJSON = "application/x-ndjson"

_FLEET_PROJECT_ID_COMMANDS = (("hub", "agents", "list"), ("hub", "agents", "search"))
_UNSET_EXECUTOR = cast(HubExecutor, object())


@dataclass(frozen=True)
class HubContext:
    """What every route may read: where the hub runs and whose config it uses."""

    # The folder `hub serve` started in. Its nearest manifest is a local repo.
    project_dir: Path
    # The user config folder holding `hub.yaml`.
    user_config_dir: Path
    # Where ACC runs (hub-session/v1 `host`). `hub serve` is always local.
    host: str = "local"
    # The team instance's home projects: the only ones whose Cloud Run services
    # may receive a person's ID token.
    home_projects: tuple[str, ...] = ()
    # The team instance's OAuth client id: the `aud` of every person's sign-in ID
    # token, so a Cloud Run agent must list it as a custom audience.
    sign_in_client_id: str = ""
    # The person's Google Cloud credentials, resolved on first use.
    credentials: LocalCredentials = field(
        default_factory=lambda: LocalCredentials(compare_gcloud=True)
    )
    # Runs and streams `agents-cli` commands for this hub instance.
    executor: HubExecutor = field(default=_UNSET_EXECUTOR)
    # Test conveniences wrapped into `executor` when `executor` is omitted.
    run_command: InitVar[CommandRunner | None] = None
    stream_command: InitVar[CommandStreamer | None] = None
    # Shared per-person hub cache for CLI reads, fleet snapshots, and eval summaries.
    cache: HubCache = field(default_factory=HubCache)
    # Bounded concurrency for `/api/v1/metrics` reads on this hub instance.
    metrics_reads: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(MAX_METRICS_READS),
        repr=False,
    )
    _metrics_reads_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    _metrics_reads_sems: dict[str, threading.BoundedSemaphore] = field(
        default_factory=dict, init=False, repr=False
    )
    # Per-person bounded concurrency for core `/agents/{agent}/traces` cache misses.
    _trace_list_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    _trace_list_sems: dict[str, threading.BoundedSemaphore] = field(
        default_factory=dict, init=False, repr=False
    )
    # Each person's project number to id answers (team instance only).
    project_ids: PersonProjectIds = field(default_factory=PersonProjectIds)
    # Builds a job's argv; tests swap in another program at this boundary.
    job_launcher: Launcher = agents_cli_argv
    # The custom logo this hub serves at `/brand/logo`, checked when it started.
    logo: Logo | None = None
    # Usage telemetry for browser reads (`hub/usage.py`); set by a local `hub serve`.
    usage: HubUsage | None = None
    # CLI versions L1 has already warned about (version skew), once each.
    warned_cli_versions: set[str] = field(default_factory=set)
    _warned_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # Minimum interval between full local-repo/eval scans in `HubCache.sync_local`.
    sync_interval: float = LOCAL_SYNC_INTERVAL_SECONDS
    # Set by `cmd_serve` so job-end invalidations emit once via `DebouncedInvalidator`
    # and suppress duplicate activity-end invalidations for the same ACC job.
    on_job_end_invalidated: (
        Callable[[tuple[CacheScope, ...], str | None], None] | None
    ) = field(default=None, init=False, repr=False)
    # Long commands this hub started, kept in each agent's `<repo>/artifacts/jobs`.
    jobs: JobManager = field(init=False)
    # The local hub's activity feed; `hub serve` sets it, None elsewhere.
    activity: ActivityFeed | None = None

    def metrics_reads_semaphore(self) -> threading.BoundedSemaphore:
        """Per-person bounded semaphore on the team instance; shared `metrics_reads` locally."""
        person = current_person()
        if person is None:
            return self.metrics_reads
        key = person.email
        with self._metrics_reads_lock:
            sem = self._metrics_reads_sems.get(key)
            if sem is None:
                if len(self._metrics_reads_sems) >= 256:
                    self._metrics_reads_sems.clear()
                sem = threading.BoundedSemaphore(MAX_METRICS_READS)
                self._metrics_reads_sems[key] = sem
            return sem

    def trace_list_semaphore(self) -> threading.BoundedSemaphore:
        """Per-person bounded semaphore for core `/agents/{agent}/traces` cache misses."""
        person = current_person()
        key = person.email if person is not None else ""
        with self._trace_list_lock:
            sem = self._trace_list_sems.get(key)
            if sem is None:
                sem = threading.BoundedSemaphore(MAX_TRACE_LIST_READS)
                self._trace_list_sems[key] = sem
            return sem

    def first_ask_from(self, cli_version: str) -> bool:
        """Whether this is the first time `cli_version` asked; false once the set is full."""
        with self._warned_lock:
            if cli_version in self.warned_cli_versions:
                return False
            if len(self.warned_cli_versions) >= MAX_WARNED_CLI_VERSIONS:
                return False
            self.warned_cli_versions.add(cli_version)
            return True

    def fleet_plan(self) -> RunPlan:
        """Where a fleet-wide read runs: the hub's project folder, with its own extensions if it is a repo.

        The team instance and a project folder outside any repo get user scope, so
        fleet rows come from user-scope extensions. A local hub's project folder is
        its cache folder, so its fleet reads run at user scope.
        """
        if self.host != "local" or find_project_root(self.project_dir) is None:
            return RunPlan(self.project_dir, ExtensionScope.USER)
        return RunPlan(self.project_dir, ExtensionScope.REPO)

    def agent_plan(self, agent: str, repo: str | None = None) -> RunPlan:
        """Where a command about one agent's row runs.

        A row backed by a local repo runs in that repo with the repo's own
        extensions, as from a terminal. Any other row, and every row on the team
        instance, gets user scope. `repo` (a row's `repo` path) picks among
        same-name local agents.
        """
        found = (
            self.cache.local_workspace(
                self.project_dir,
                self.user_config_dir,
                sync_interval=self.sync_interval,
            ).find(agent, repo)
            if self.host == "local"
            else None
        )
        root = found.root if found is not None else None
        if root is None:
            return RunPlan(self.project_dir, ExtensionScope.USER)
        return RunPlan(root, ExtensionScope.REPO)

    def invalidate_and_notify(
        self,
        *scopes: CacheScope,
        agents: Sequence[str] = (),
    ) -> None:
        """Clear `scopes` from the hub cache and broadcast `event: invalidated` to open SSE tabs."""
        if not scopes:
            return
        self.cache.invalidate(*scopes)
        if self.activity is not None:
            self.activity.emit_invalidated(affects_for_scopes(scopes), agents=agents)

    def invalidate_write(
        self,
        operation: str,
        *,
        agents: Sequence[str] = (),
    ) -> None:
        """Clear the cache scopes declared for `operation` in `WRITE_OPERATIONS` and notify SSE tabs."""
        spec = write_operation(operation)
        if spec.scopes:
            self.invalidate_and_notify(*spec.scopes, agents=agents)
        if spec.viewer_scopes:
            self.cache.invalidate(*spec.viewer_scopes, mine=True)

    def __post_init__(
        self,
        run_command: CommandRunner | None,
        stream_command: CommandStreamer | None,
    ) -> None:
        if self.host == "local":
            self.cache.configure_local_sync(
                self.project_dir,
                self.user_config_dir,
                sync_interval=self.sync_interval,
            )
        if self.executor is _UNSET_EXECUTOR:
            if run_command is not None or stream_command is not None:
                executor = HubExecutor(
                    fallback_run=run_command,
                    fallback_stream=stream_command,
                )
            else:
                executor = HubExecutor.default(
                    user_config_dir=self.user_config_dir,
                    host=self.host,
                )
            object.__setattr__(self, "executor", executor)
        elif run_command is not None or stream_command is not None:
            raise ValueError(
                "Pass either executor or run_command/stream_command, not both."
            )
        fleet = self.executor.in_process_fleet
        if fleet is not None:
            from google.agents.cli.hub.fleet_runner import InProcessFleet

            if isinstance(fleet, InProcessFleet) and fleet.cache is not self.cache:
                raise ValueError(
                    "InProcessFleet and HubContext must share the same HubCache instance."
                )

        def _handle_job_end(operation: str, agent: str) -> None:
            scopes = scopes_for_job_operation(operation)
            self.cache.invalidate(*scopes)
            hook = self.on_job_end_invalidated
            if hook is not None:
                hook(scopes, agent or None)

        def _handle_job_progress(operation: str, agent: str, step: str) -> None:
            if operation == "deploy" and step == "register_start":
                self.invalidate_and_notify(
                    CacheScope.FLEET, agents=(agent,) if agent else ()
                )

        jobs = JobManager(
            None,
            self.job_launcher,
            on_job_end=_handle_job_end,
            on_job_progress=_handle_job_progress,
            repos=lambda: scan_local_workspace(
                self.project_dir, self.user_config_dir
            ).local_repo_folders(),
        )
        object.__setattr__(self, "jobs", jobs)


@dataclass(frozen=True)
class ApiRequest:
    context: HubContext
    # Values of `{name}` segments in the route path.
    params: Mapping[str, str] = field(default_factory=dict)
    query: Mapping[str, list[str]] = field(default_factory=dict)
    # The raw request body; empty for GET.
    body: bytes = b""
    # The `Last-Event-ID` header of an SSE reconnect; empty when absent.
    last_event_id: str = ""
    # True for a browser's request (`server.py`), whose reads `HubUsage` records;
    # warm-ups and the MCP bridge build requests that are not ACC use.
    records_usage: bool = False
    _usage_paths: set[str] = field(default_factory=set, repr=False, compare=False)

    def refuse_writes(self) -> ApiResponse | None:
        """403 `writes_refused` on the team instance, else None.

        The hub knows only the host; Manager mode is the UI's own and hides
        writes there.
        """
        if self.context.host == "local":
            return None
        return error_response(
            403, "writes_refused", "The team instance offers no cloud writes."
        )

    def json_body(self) -> dict[str, Any]:
        """The body as a JSON object; empty when there is none."""
        if not self.body.strip():
            return {}
        try:
            value = json.loads(self.body)
        except ValueError as e:
            raise ParamError("The body must be a JSON object.") from e
        if not isinstance(value, dict):
            raise ParamError("The body must be a JSON object.")
        return value

    @property
    def repo(self) -> str | None:
        """`?repo=`: the local repo that picks among same-name agents, when sent."""
        return self.query.get("repo", [""])[0] or None

    def agent_plan(self, agent: str) -> RunPlan:
        """`HubContext.agent_plan` for this request's `?repo=`."""
        return self.context.agent_plan(agent, self.repo)

    def query_flags(
        self,
        names: Sequence[str] = (),
        texts: Sequence[str] = (),
        *,
        renames: Mapping[str, str] | None = None,
    ) -> list[str]:
        """`--<key> <value>` for each listed query key the request sends.

        Keys in `names` must be names (`name_param`), keys in `texts` free text
        (`text_param`); `catalog_project` becomes `--catalog-project`, and
        `renames` maps a query key to a different CLI flag name (such as
        `{"env": "environment"}`). Other query keys are ignored, so a route
        passes on only what it lists.
        """
        flags: list[str] = []
        for key in (*names, *texts):
            values = self.query.get(key)
            if not values:
                continue
            check = name_param if key in names else text_param
            flag = (renames.get(key, key) if renames else key).replace("_", "-")
            flags += [f"--{flag}", check(values[0], key)]
        return flags

    def query_name(self, key: str) -> str | None:
        """Validated `name_param` for query `key` when present, else None."""
        values = self.query.get(key)
        return name_param(values[0], key) if values else None

    def query_text(self, key: str) -> str | None:
        """Validated `text_param` for query `key` when present, else None."""
        values = self.query.get(key)
        return text_param(values[0], key) if values else None

    @property
    def is_refresh(self) -> bool:
        """Whether the request asked for `?refresh=1` / `?refresh=true`."""
        return self.query.get("refresh", [""])[0] in ("1", "true")

    def note_usage(
        self,
        args: Sequence[str],
        returncode: int,
        started: float,
        *,
        plan: RunPlan | None = None,
    ) -> None:
        """Record a browser request's command/op read in `HubUsage`."""
        if self.records_usage and self.context.usage is not None:
            duration_ms = int((time.monotonic() - started) * 1000)
            project_dir = (
                plan.cwd
                if plan is not None and plan.scope == ExtensionScope.REPO
                else None
            )
            self.context.usage.record(
                args,
                returncode,
                duration_ms,
                self._usage_paths,
                project_dir=project_dir,
            )

    def read_op(
        self,
        op: HubOperation,
        freshness: Freshness = UNCACHED,
        *,
        plan: RunPlan | None = None,
        cache_variant: str = "",
        max_cache_bytes: int = 0,
        skip_refresh_cascade: bool = False,
    ) -> CliResult:
        """Run a typed `HubOperation` through `HubCache` and `HubExecutor`."""
        started = time.monotonic()
        result = self._read_op(
            op,
            freshness,
            plan=plan,
            cache_variant=cache_variant,
            max_cache_bytes=max_cache_bytes,
            skip_refresh_cascade=skip_refresh_cascade,
        )
        self.note_usage(op.to_argv(), result.returncode, started, plan=plan)
        return result

    def read_cli(
        self,
        args: Sequence[str],
        freshness: Freshness = UNCACHED,
        *,
        plan: RunPlan | None = None,
        refresh_args: Sequence[str] = (),
        cache_variant: str = "",
        runner: CommandRunner | None = None,
        max_cache_bytes: int = 0,
    ) -> CliResult:
        """`_read_cli`, recorded in usage telemetry for a browser request."""
        started = time.monotonic()
        result = self._read_cli(
            args,
            freshness,
            plan=plan,
            refresh_args=refresh_args,
            cache_variant=cache_variant,
            runner=runner,
            max_cache_bytes=max_cache_bytes,
        )
        self.note_usage(args, result.returncode, started, plan=plan)
        return result

    def _read_op(
        self,
        op: HubOperation,
        freshness: Freshness = UNCACHED,
        *,
        plan: RunPlan | None = None,
        cache_variant: str = "",
        max_cache_bytes: int = 0,
        skip_refresh_cascade: bool = False,
    ) -> CliResult:
        """`read_op` without the usage record."""
        target_plan = plan or self.context.fleet_plan()
        key_args = op.to_argv()
        refresh = self.is_refresh
        person = current_person()
        seed_ids = (
            self.context.host != "local"
            and person is not None
            and _seeds_project_ids(key_args)
        )
        if seed_ids and person is not None:
            with seeding_project_ids(self.context.project_ids.known(person.email)):
                result = self.context.cache.get_op_read(
                    self.context.executor,
                    op,
                    target_plan,
                    freshness.ttl_seconds,
                    refresh=refresh,
                    stale_seconds=freshness.stale_seconds,
                    variant=cache_variant,
                    max_bytes=max_cache_bytes,
                    skip_refresh_cascade=skip_refresh_cascade,
                )
            if result.returncode == 0:
                self.context.project_ids.learn(person.email, result.payload)
            return result
        return self.context.cache.get_op_read(
            self.context.executor,
            op,
            target_plan,
            freshness.ttl_seconds,
            refresh=refresh,
            stale_seconds=freshness.stale_seconds,
            variant=cache_variant,
            max_bytes=max_cache_bytes,
            skip_refresh_cascade=skip_refresh_cascade,
        )

    def run_op(
        self,
        op: HubOperation,
        freshness: Freshness = UNCACHED,
        *,
        plan: RunPlan | None = None,
        max_cache_bytes: int = 0,
    ) -> ApiResponse:
        """`read_op`, answered as the route's response: the JSON or an error."""
        result = self.read_op(
            op,
            freshness,
            plan=plan,
            max_cache_bytes=max_cache_bytes,
        )
        return cli_response(op.to_argv(), result)

    def peek_op(
        self,
        op: HubOperation,
        *,
        plan: RunPlan | None = None,
    ) -> CliResult | None:
        """This person's kept result for `op` (after local fs sync); never executes it."""
        target_plan = plan or self.context.fleet_plan()
        return self.context.cache.peek_read(op.to_argv(), target_plan)

    def read_ops_parallel(
        self,
        items: Sequence[tuple[HubOperation, RunPlan]],
        freshness: Freshness,
        *,
        max_workers: int = 4,
    ) -> list[tuple[tuple[str, ...], CliResult]]:
        """Run a batch of `(op, plan)` reads in parallel, cascading `?refresh=1` once up front."""
        if not items:
            return []
        self.context.cache.sync_local()
        if self.is_refresh:
            self.context.cache.cascade_refresh(items[0][0].to_argv())

        def read_one(
            caller: contextvars.Context, op: HubOperation, plan: RunPlan
        ) -> tuple[tuple[str, ...], CliResult]:
            return caller.run(
                lambda: (
                    op.to_argv(),
                    self.read_op(
                        op,
                        freshness,
                        plan=plan,
                        skip_refresh_cascade=True,
                    ),
                )
            )

        with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
            futures = [
                pool.submit(read_one, contextvars.copy_context(), op, plan)
                for op, plan in items
            ]
            return [f.result() for f in futures]

    def stream_op(
        self,
        op: StreamableOperation,
        freshness: Freshness,
        *,
        plan: RunPlan | None = None,
    ) -> ApiResponse:
        """Stream `op` as NDJSON, serving a kept read immediately when warm."""
        started = time.monotonic()
        target_plan = plan or self.context.fleet_plan()
        key_args = op.to_argv()
        refresh = self.is_refresh
        if (
            not refresh
            and self.context.cache.peek_read(key_args, target_plan) is not None
        ):
            # Through the cache again, so a stale result starts its refresh.
            result = self.read_op(op, freshness, plan=target_plan)
            if result.returncode != 0:
                return cli_response(key_args, result)
            line = json.dumps(
                {"type": "result", "result": result.payload}, allow_nan=False
            )
            return stream_response(NDJSON, iter([f"{line}\n".encode()]))
        pending, finish_flight = self.context.cache.start_read_flight(
            key_args,
            target_plan,
            freshness.ttl_seconds,
            stale_seconds=freshness.stale_seconds,
            refresh=refresh,
        )
        if pending is not None:
            # Join an already-running listing (e.g. warmup or another tab) with zero extra RPCs.
            result = pending.result()
            self.note_usage(key_args, result.returncode, started, plan=target_plan)
            if result.returncode != 0:
                return cli_response(key_args, result)
            line = json.dumps(
                {"type": "result", "result": result.payload}, allow_nan=False
            )
            return stream_response(NDJSON, iter([f"{line}\n".encode()]))
        assert finish_flight is not None
        person = current_person()
        seed_ids = (
            self.context.host != "local"
            and person is not None
            and _seeds_project_ids(key_args)
        )
        stream_target = op.with_refresh() if refresh else op
        try:
            with seeding_project_ids(
                self.context.project_ids.known(person.email)
                if seed_ids and person is not None
                else {}
            ):
                lines = self.context.executor.stream_op(stream_target, target_plan)
        except BaseException as exc:
            finish_flight(None, exc)
            raise

        # Drive the flight on a producer thread so an uniterated response or a client
        # disconnect mid-stream (GeneratorExit) never leaks the flight or kills joiners.
        chunks: queue.Queue[bytes | None] = queue.Queue()
        client_closed = threading.Event()

        def _pump() -> None:
            saw_result = False
            last_error = ""
            try:
                for line in lines:
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        event = json.loads(text)
                    except ValueError:
                        event = None
                    if isinstance(event, dict):
                        etype = event.get("type")
                        if etype == "result" and isinstance(event.get("result"), dict):
                            payload = event["result"]
                            saw_result = True
                            finish_flight(CliResult(0, payload=payload), None)
                            if seed_ids and person is not None:
                                self.context.project_ids.learn(person.email, payload)
                        elif etype == "error":
                            msg = event.get("message") or event.get("error")
                            if isinstance(msg, str) and msg:
                                last_error = msg
                    if not client_closed.is_set():
                        chunks.put(f"{text}\n".encode())
            except Exception as exc:
                finish_flight(
                    CliResult(1, error=last_error or str(exc) or type(exc).__name__),
                    None,
                )
            finally:
                if not saw_result:
                    finish_flight(
                        CliResult(
                            1,
                            error=last_error
                            or "The fleet stream ended before producing a result.",
                        ),
                        None,
                    )
                chunks.put(None)

        ctx = contextvars.copy_context()
        threading.Thread(
            target=ctx.run, args=(_pump,), name="fleet-stream-pump", daemon=True
        ).start()

        def _client_stream() -> Iterator[bytes]:
            try:
                while True:
                    item = chunks.get()
                    if item is None:
                        break
                    yield item
            finally:
                client_closed.set()

        # A stream's outcome is not known here; it counts as a read that started.
        self.note_usage(key_args, 0, started, plan=target_plan)
        return stream_response(NDJSON, _client_stream())

    def _read_cli(
        self,
        args: Sequence[str],
        freshness: Freshness = UNCACHED,
        *,
        plan: RunPlan | None = None,
        refresh_args: Sequence[str] = (),
        cache_variant: str = "",
        runner: CommandRunner | None = None,
        max_cache_bytes: int = 0,
    ) -> CliResult:
        """Run `agents-cli <args>` under `plan` (the fleet plan by default).

        A read may reuse a result for `freshness.ttl_seconds` with the same
        `cache_variant`, or for its `stale_seconds` more while a background run
        replaces it (`hub/freshness.py`); `?refresh=1` on the request runs the command again, with
        `refresh_args` added (`HubCache.get_read` says when it reuses a run instead). A result over `max_cache_bytes` (above 0) is not kept.
        """
        target_plan = plan or self.context.fleet_plan()
        target_runner = runner or self.context.executor.run
        refresh = self.is_refresh
        person = current_person()
        seed_ids = (
            self.context.host != "local"
            and person is not None
            and _seeds_project_ids(args)
        )
        if seed_ids and person is not None:
            with seeding_project_ids(self.context.project_ids.known(person.email)):
                result = self.context.cache.get_read(
                    target_runner,
                    args,
                    target_plan,
                    freshness.ttl_seconds,
                    refresh=refresh,
                    stale_seconds=freshness.stale_seconds,
                    refresh_args=refresh_args,
                    variant=cache_variant,
                    max_bytes=max_cache_bytes,
                )
            if result.returncode == 0:
                self.context.project_ids.learn(person.email, result.payload)
            return result
        return self.context.cache.get_read(
            target_runner,
            args,
            target_plan,
            freshness.ttl_seconds,
            refresh=refresh,
            stale_seconds=freshness.stale_seconds,
            refresh_args=refresh_args,
            variant=cache_variant,
            max_bytes=max_cache_bytes,
        )

    def run_cli(
        self,
        args: Sequence[str],
        freshness: Freshness = UNCACHED,
        *,
        plan: RunPlan | None = None,
        refresh_args: Sequence[str] = (),
        runner: CommandRunner | None = None,
        max_cache_bytes: int = 0,
    ) -> ApiResponse:
        """`read_cli`, answered as the route's response: the JSON or an error."""
        result = self.read_cli(
            args,
            freshness,
            plan=plan,
            refresh_args=refresh_args,
            runner=runner,
            max_cache_bytes=max_cache_bytes,
        )
        return cli_response(args, result)

    def run_cli_for_agent(
        self,
        agent: str,
        args: Sequence[str],
        freshness: Freshness = UNCACHED,
        *,
        max_cache_bytes: int = 0,
    ) -> ApiResponse:
        """`run_cli` where the agent's own row decides which extensions load."""
        return self.run_cli(
            args,
            freshness,
            plan=self.agent_plan(agent),
            max_cache_bytes=max_cache_bytes,
        )


def _seeds_project_ids(args: Sequence[str]) -> bool:
    return tuple(args[:3]) in _FLEET_PROJECT_ID_COMMANDS


CLICK_USAGE_EXIT = 2
TRACE_BUSY_ERROR_CODE = "trace_busy"
TRACE_QUOTA_RETRY_AFTER_MS = 15_000
TRACE_BUSY_RETRY_AFTER_MS = 5_000


@dataclass(frozen=True)
class CliErrorMapping:
    """HTTP response mapping for one typed CLI error code."""

    status: int
    code: str
    default_message: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)


# Single HTTP status table for typed CLI `CommandError` / `--json` error codes.
CLI_ERROR_STATUS: Mapping[str, CliErrorMapping] = {
    ErrorCode.BAD_PARAM: CliErrorMapping(400, ErrorCode.BAD_PARAM, "Invalid parameters."),
    ErrorCode.INVALID_PATH: CliErrorMapping(400, ErrorCode.BAD_PARAM, "Invalid path."),
    ErrorCode.NOT_SIGNED_IN: CliErrorMapping(
        401, ErrorCode.NOT_SIGNED_IN, "Not signed in."
    ),
    ErrorCode.FORBIDDEN: CliErrorMapping(403, ErrorCode.FORBIDDEN, "Access denied."),
    ErrorCode.NOT_FOUND: CliErrorMapping(404, ErrorCode.NOT_FOUND, "Not found."),
    DEPLOYMENT_NOT_FOUND_CODE: CliErrorMapping(
        404, ErrorCode.NOT_FOUND, "Deployment not found."
    ),
    ErrorCode.ALREADY_EXISTS: CliErrorMapping(
        409, ErrorCode.ALREADY_EXISTS, "Already exists."
    ),
    ErrorCode.RATE_LIMITED: CliErrorMapping(
        429, ErrorCode.RATE_LIMITED, "Rate limited; try again shortly."
    ),
    TRACE_QUOTA_ERROR_CODE: CliErrorMapping(
        429,
        ErrorCode.RATE_LIMITED,
        "Cloud Trace quota exceeded; try again shortly.",
        {"retry_after_ms": TRACE_QUOTA_RETRY_AFTER_MS},
    ),
    TRACE_BUSY_ERROR_CODE: CliErrorMapping(
        429,
        ErrorCode.RATE_LIMITED,
        "Too many trace reads at once; try again shortly.",
        {"retry_after_ms": TRACE_BUSY_RETRY_AFTER_MS},
    ),
    ErrorCode.STORE_UNAVAILABLE: CliErrorMapping(
        503, ErrorCode.STORE_UNAVAILABLE, "Signal state is unavailable."
    ),
}

# Global exit-code -> typed error code fallback (Click usage errors only).
# Route-specific exit codes (such as `hub signals set-state` exit 3) pass `exit_codes=`.
CLI_EXIT_ERROR_CODES: Mapping[int, str] = {
    CLICK_USAGE_EXIT: ErrorCode.BAD_PARAM,
}


def cli_error_code(
    result: CliResult,
    *,
    exit_codes: Mapping[int, str] | None = None,
) -> str:
    """Typed CLI error code for `result` (JSON/CliResult code, else exit-code maps)."""
    return (
        result.error_code
        or json_error_code(result.payload)
        or (exit_codes.get(result.returncode, "") if exit_codes else "")
        or CLI_EXIT_ERROR_CODES.get(result.returncode, "")
    )


def cli_response(
    args: Sequence[str],
    result: CliResult,
    *,
    success_status: int = 200,
    command_label: str | None = None,
    include_command: bool = True,
    timeout_message: str | None = None,
    usage_message: str | None = None,
    fallback_message: str | None = None,
    exit_codes: Mapping[int, str] | None = None,
) -> ApiResponse:
    """A command's result as a route response, keyed by `CLI_ERROR_STATUS`."""
    label = command_label or f"agents-cli {' '.join(without_values(args))}"
    message = result.error or json_error_message(result.payload) or ""
    if result.timed_out:
        if timeout_message is not None:
            text = timeout_message
        elif include_command:
            text = f"{label}: {message}"
        else:
            text = message
        return error_response(504, "command_timeout", text)
    if result.returncode != 0:
        code = cli_error_code(result, exit_codes=exit_codes)
        mapped = CLI_ERROR_STATUS.get(code)
        if mapped is not None:
            default_msg = (
                usage_message
                if (
                    usage_message is not None
                    and (
                        result.returncode == CLICK_USAGE_EXIT
                        or code in (ErrorCode.BAD_PARAM, ErrorCode.INVALID_PATH)
                    )
                )
                else mapped.default_message
            )
            return error_response(
                mapped.status,
                mapped.code,
                message or default_msg,
                **mapped.extra,
            )
        detail = message or fallback_message or "Command failed."
        text = (
            f"{command_label}: {detail}"
            if (include_command and command_label)
            else detail
        )
        return error_response(502, "command_failed", text)
    return ApiResponse(success_status, result.payload)


@dataclass(frozen=True)
class ApiResponse:
    status: int
    # Serialized as JSON.
    body: Any
    # When set, sent instead of `body`, chunk by chunk as made (for example
    # server-sent events), with `content_type`.
    stream: Iterator[bytes] | None = None
    content_type: str = "application/json; charset=utf-8"
    # Extra response headers, such as `Location` or `Set-Cookie`.
    headers: tuple[tuple[str, str], ...] = ()
    # Built by `error_response`, not passed through from an agent or a command.
    hub_error: bool = field(default=False, compare=False)


def split_target(target: str) -> tuple[str, str] | None:
    """The `(path, query)` of an origin-form request target, else None.

    One parse for the gate and the router, so they cannot disagree about a path.
    `urlsplit` is avoided: it reads `//host/x` as a host and lets `host/x` through.
    """
    if not target.startswith("/") or target.startswith("//"):
        return None
    path, _, query = target.partition("#")[0].partition("?")
    return path, query


def stream_response(content_type: str, chunks: Iterator[bytes]) -> ApiResponse:
    """A 200 answer streamed chunk by chunk, such as `text/event-stream`."""
    return ApiResponse(200, None, stream=chunks, content_type=content_type)


def error_response(status: int, code: str, message: str, **fields: Any) -> ApiResponse:
    """The one error shape every `/api/v1` route returns; a code may add fields."""
    return ApiResponse(
        status, {"error": {"code": code, "message": message, **fields}}, hub_error=True
    )


Handler = Callable[[ApiRequest], ApiResponse]


@dataclass(frozen=True)
class Route:
    """One `/api/v1` route. `path` is relative to the prefix, e.g. `/agents/{agent}`."""

    method: str
    path: str
    handler: Handler
    # True when the hub should pre-warm this GET route on startup / sign-in.
    warm: bool = False
    # True when this warm route populates shared fleet snapshots that
    # downstream warm routes consume, so it runs before the remaining routes fan out.
    warm_leader: bool = False
    # Optional default query parameters for warm-up, e.g. `(("view", "attention"),)`.
    warm_query: tuple[tuple[str, str], ...] = ()
    # Hosts where warm-up applies; defaults to both local startup and remote sign-in.
    warm_hosts: tuple[str, ...] = ("local", "remote")

    def match(self, path: str) -> dict[str, str] | None:
        """The path parameters when `path` fits this route, else None."""
        want = self.path.strip("/").split("/")
        got = path.strip("/").split("/")
        if len(want) != len(got):
            return None
        params: dict[str, str] = {}
        for pattern, value in zip(want, got, strict=True):
            if pattern.startswith("{") and pattern.endswith("}"):
                decoded = unquote(value)
                if not decoded:
                    return None
                params[pattern[1:-1]] = decoded
            elif pattern != value:
                return None
        return params
