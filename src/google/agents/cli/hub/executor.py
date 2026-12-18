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

"""Structured Hub read operations and command execution for one hub instance.

Each local/fast-path Hub read operation is a typed dataclass that owns both its
in-process execution (calling the CLI command core directly with no argv
round-trip) and its `to_argv()` rendering (for remote child execution and
`HubCache` keying). `HubExecutor` dispatches structured operations through
`run_op`/`stream_op` and raw CLI commands through `run`/`stream`, falling back
to a child process (forked from this instance's `ForkServer` when started, else
spawned) or an injected test runner/streamer.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, Self, runtime_checkable

from google.agents.cli._credentials import current_person
from google.agents.cli._project import find_project_root
from google.agents.cli._runner import (
    INSTALLED_EXTENSIONS_ONLY_ENV,
    USER_EXTENSIONS_ONLY_ENV,
)
from google.agents.cli.extension._hook_dispatch import HOST_ENV, id_token_extensions
from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.hub import timing
from google.agents.cli.hub.eval_ops import (
    EVAL_OPS as EVAL_OPS,
)
from google.agents.cli.hub.eval_ops import (
    EvalDatasetShowOp as EvalDatasetShowOp,
)
from google.agents.cli.hub.eval_ops import (
    EvalDatasetsListOp as EvalDatasetsListOp,
)
from google.agents.cli.hub.eval_ops import (
    EvalExperimentShowOp as EvalExperimentShowOp,
)
from google.agents.cli.hub.eval_ops import (
    EvalExperimentsListOp as EvalExperimentsListOp,
)
from google.agents.cli.hub.eval_ops import (
    EvalLabelsListOp as EvalLabelsListOp,
)
from google.agents.cli.hub.eval_ops import (
    EvalMetricsListOp as EvalMetricsListOp,
)
from google.agents.cli.hub.eval_ops import (
    EvalRunShowOp as EvalRunShowOp,
)
from google.agents.cli.hub.eval_ops import (
    EvalRunsListOp as EvalRunsListOp,
)
from google.agents.cli.hub.eval_ops import (
    EvalRunTrajectoryOp as EvalRunTrajectoryOp,
)
from google.agents.cli.hub.forkserver import FORKSERVER_ENV, ForkServer
from google.agents.cli.hub.forkserver import supported as forkserver_supported
from google.agents.cli.hub.runner import (
    CliResult,
    CommandRunner,
    CommandStreamer,
    ExtensionScope,
    RunPlan,
    read_env,
    run_agents_cli,
    stream_agents_cli,
)

if TYPE_CHECKING:
    from google.agents.cli.extension._spec import ExtensionSpec

_LIMITING_ENV = (INSTALLED_EXTENSIONS_ONLY_ENV, USER_EXTENSIONS_ONLY_ENV)

SpecsLoader = Callable[[Path | None, Path], Sequence["ExtensionSpec"]]


def _default_specs(
    project: Path | None, user_config_dir: Path
) -> Sequence[ExtensionSpec]:
    return extension_set(project, user_config_dir).extensions


def _limiting_env_blocks_repo_scope(plan: RunPlan) -> bool:
    # A REPO-scope child clears these, so it may see extensions this process skips.
    return plan.scope is ExtensionScope.REPO and any(
        os.environ.get(name) == "1" for name in _LIMITING_ENV
    )


def _load_fast_path_specs(
    plan: RunPlan, user_config_dir: Path, specs_loader: SpecsLoader
) -> Sequence[ExtensionSpec] | None:
    if _limiting_env_blocks_repo_scope(plan):
        return None
    project = find_project_root(plan.cwd) if plan.scope is ExtensionScope.REPO else None
    return specs_loader(project, user_config_dir)


# ---------------------------------------------------------------- operations


@dataclass(frozen=True)
class _HubOp:
    """Shared default for typed Hub operations."""

    def with_refresh(self) -> Self:
        return self


@dataclass(frozen=True)
class AgentsListOp(_HubOp):
    """`agents-cli hub agents list`."""

    project: str | None = None
    include_all: bool = False
    include_unlisted: bool = False
    extension_rows: bool = True
    with_lifecycle: bool = False
    refresh: bool = False

    def with_refresh(self) -> Self:
        return replace(self, refresh=True)

    def _option_flags(self) -> list[str]:
        flags: list[str] = []
        if self.project is not None:
            flags += ["--project", self.project]
        if self.include_unlisted:
            flags.append("--unlisted")
        if self.include_all:
            flags.append("--all")
        if self.with_lifecycle:
            flags.append("--lifecycle")
        if not self.extension_rows:
            flags.append("--no-extensions")
        if self.refresh:
            flags.append("--refresh")
        return flags

    def to_argv(self) -> tuple[str, ...]:
        return ("hub", "agents", "list", "--json", *self._option_flags())

    def to_stream_argv(self) -> tuple[str, ...]:
        return ("hub", "agents", "list", *self._option_flags(), "--events", "jsonl")


@dataclass(frozen=True)
class AgentsSearchOp(_HubOp):
    """`agents-cli hub agents search`."""

    query: str

    def to_argv(self) -> tuple[str, ...]:
        return ("hub", "agents", "search", self.query, "--json")


@dataclass(frozen=True)
class FleetMetricsOp(_HubOp):
    """`agents-cli hub fleet-metrics`."""

    range_id: str = "7d"
    agents: tuple[str, ...] = ()
    project: str | None = None
    catalog_project: str | None = None
    include_turns: bool = True

    def to_argv(self) -> tuple[str, ...]:
        args = ["hub", "fleet-metrics", "--range", self.range_id]
        for agent in self.agents:
            args += ["--agent", agent]
        if self.project is not None:
            args += ["--project", self.project]
        if self.catalog_project is not None:
            args += ["--catalog-project", self.catalog_project]
        if not self.include_turns:
            args.append("--no-turns")
        args.append("--json")
        return tuple(args)


@dataclass(frozen=True)
class SignalsOp(_HubOp):
    """`agents-cli hub signals` (read-only feed)."""

    view: str = "all"
    agents: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    states: tuple[str, ...] = ()
    project: str | None = None
    catalog_project: str | None = None
    refresh: bool = False

    def with_refresh(self) -> Self:
        return replace(self, refresh=True)

    def to_argv(self) -> tuple[str, ...]:
        args = ["hub", "signals", "--view", self.view]
        for agent in self.agents:
            args += ["--agent", agent]
        for category in self.categories:
            args += ["--category", category]
        for state in self.states:
            args += ["--state", state]
        if self.project is not None:
            args += ["--project", self.project]
        if self.catalog_project is not None:
            args += ["--catalog-project", self.catalog_project]
        args.append("--json")
        return tuple(args)


@dataclass(frozen=True)
class SignalDetailOp(_HubOp):
    """`agents-cli hub signals show` (on-demand signal detail)."""

    signal_id: str
    agent: str | None = None
    project: str | None = None
    catalog_project: str | None = None
    refresh: bool = False

    def with_refresh(self) -> Self:
        return replace(self, refresh=True)

    def to_argv(self) -> tuple[str, ...]:
        args = ["hub", "signals", "show"]
        if self.agent is not None:
            args += ["--agent", self.agent]
        if self.project is not None:
            args += ["--project", self.project]
        if self.catalog_project is not None:
            args += ["--catalog-project", self.catalog_project]
        args += ["--json", "--", self.signal_id]
        return tuple(args)


@dataclass(frozen=True)
class EvalRunsSummaryOp(_HubOp):
    """`agents-cli eval runs summary`."""

    agents: tuple[str, ...] = ()
    project: str | None = None
    catalog_project: str | None = None

    def can_run_in_process(self, plan: RunPlan) -> bool:
        return not _limiting_env_blocks_repo_scope(plan)

    def to_argv(self) -> tuple[str, ...]:
        args = ["eval", "runs", "summary"]
        for agent in self.agents:
            args += ["--agent", agent]
        if self.project is not None:
            args += ["--project", self.project]
        if self.catalog_project is not None:
            args += ["--catalog-project", self.catalog_project]
        args.append("--json")
        return tuple(args)


@dataclass(frozen=True)
class PanelsOp(_HubOp):
    """`agents-cli hub panels --agent ...` (zero-hook fast path in process)."""

    agent: str
    target: str | None = None
    fleet: str | None = None
    panel: str | None = None
    # One item of the panel (one insight); part of the argv, so each item has its own cache entry.
    item: str | None = None

    def __post_init__(self) -> None:
        # An item belongs to one panel; without `--panel` the hook and the in-process read would answer the list.
        if self.item and self.panel is None:
            raise ValueError("PanelsOp.item needs PanelsOp.panel.")

    def to_argv(self) -> tuple[str, ...]:
        args = ["hub", "panels", "--agent", self.agent]
        if self.target is not None:
            args += ["--target", self.target]
        if self.fleet is not None:
            args += ["--fleet", self.fleet]
        if self.panel is not None:
            args += ["--panel", self.panel]
        if self.item:
            args += ["--item", self.item]
        args.append("--json")
        return tuple(args)

    def try_in_process(
        self,
        plan: RunPlan,
        *,
        user_config_dir: Path,
        host: str,
        specs_loader: SpecsLoader,
    ) -> dict[str, Any] | None:
        del host
        if self.target is None:
            return None
        specs = _load_fast_path_specs(plan, user_config_dir, specs_loader)
        if specs is None:
            return None
        from google.agents.cli.hub import panels

        return panels.try_fast_path(self.agent, specs, self.target, self.panel, self.item)


@dataclass(frozen=True)
class ActionsOp(_HubOp):
    """`agents-cli hub actions --agent ...` (zero-hook fast path in process)."""

    agent: str
    target: str | None = None
    fleet: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        args = ["hub", "actions", "--agent", self.agent]
        if self.target is not None:
            args += ["--target", self.target]
        if self.fleet is not None:
            args += ["--fleet", self.fleet]
        args.append("--json")
        return tuple(args)

    def try_in_process(
        self,
        plan: RunPlan,
        *,
        user_config_dir: Path,
        host: str,
        specs_loader: SpecsLoader,
    ) -> dict[str, Any] | None:
        if self.target is None:
            return None
        specs = _load_fast_path_specs(plan, user_config_dir, specs_loader)
        if specs is None:
            return None
        from google.agents.cli.hub import actions

        remote = host == "remote" or os.environ.get(HOST_ENV) == "remote"
        person = current_person()
        # Only the team instance asks; there a child gets the token of the signed-in person alone.
        ctx = actions.ActionContext(
            remote=remote,
            id_token_extensions=id_token_extensions(),
            has_id_token=person is not None and bool(person.cloud_run_token()),
        )
        return actions.try_fast_path(
            self.agent,
            specs,
            target=self.target,
            fleet=self.fleet,
            ctx=ctx,
        )


@dataclass(frozen=True)
class TabsOp(_HubOp):
    """`agents-cli hub tabs --agent ...` (zero-hook fast path in process)."""

    agent: str
    target: str | None = None
    driver: str | None = None
    fleet: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        args = ["hub", "tabs", "--agent", self.agent]
        if self.target is not None:
            args += ["--target", self.target]
        if self.driver is not None:
            args += ["--driver", self.driver]
        if self.fleet is not None:
            args += ["--fleet", self.fleet]
        args.append("--json")
        return tuple(args)

    def try_in_process(
        self,
        plan: RunPlan,
        *,
        user_config_dir: Path,
        host: str,
        specs_loader: SpecsLoader,
    ) -> dict[str, Any] | None:
        del host
        if self.target is None:
            return None
        specs = _load_fast_path_specs(plan, user_config_dir, specs_loader)
        if specs is None:
            return None
        from google.agents.cli.hub import _tab_target, tabs

        target: str | None = self.target
        driver = self.driver
        # Avoid scanning local manifests unless an installed extension scopes by driver.
        if driver is None and any(s.serves_drivers for s in specs):
            target, driver = _tab_target.target_and_driver(
                self.agent,
                target,
                driver,
                cwd=plan.cwd,
                user_config_dir=user_config_dir,
            )
        return tabs.try_fast_path(self.agent, specs, target=target, driver=driver)


@dataclass(frozen=True)
class ExtensionPanelsOp(_HubOp):
    """`agents-cli hub panels --extension ...` (zero-hook fast path in process)."""

    extension: str
    panel: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        args = ["hub", "panels", "--extension", self.extension]
        if self.panel is not None:
            args += ["--panel", self.panel]
        args.append("--json")
        return tuple(args)

    def try_in_process(
        self,
        plan: RunPlan,
        *,
        user_config_dir: Path,
        host: str,
        specs_loader: SpecsLoader,
    ) -> dict[str, Any] | None:
        del host
        specs = _load_fast_path_specs(plan, user_config_dir, specs_loader)
        if specs is None:
            return None
        from google.agents.cli.hub import panels

        return panels.try_extension_fast_path(self.extension, specs, self.panel)


@dataclass(frozen=True)
class ExtensionActionsOp(_HubOp):
    """`agents-cli hub actions --extension ...` (zero-hook fast path in process)."""

    extension: str

    def to_argv(self) -> tuple[str, ...]:
        return ("hub", "actions", "--extension", self.extension, "--json")

    def try_in_process(
        self,
        plan: RunPlan,
        *,
        user_config_dir: Path,
        host: str,
        specs_loader: SpecsLoader,
    ) -> dict[str, Any] | None:
        specs = _load_fast_path_specs(plan, user_config_dir, specs_loader)
        if specs is None:
            return None
        from google.agents.cli.hub import actions

        remote = host == "remote" or os.environ.get(HOST_ENV) == "remote"
        return actions.try_extension_fast_path(
            self.extension,
            specs,
            ctx=actions.ActionContext(remote=remote),
        )


@dataclass(frozen=True)
class ExtensionStatusOp(_HubOp):
    """`agents-cli hub status --extension ...` (zero-hook fast path in process)."""

    extension: str
    fleet: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        args = ["hub", "status", "--extension", self.extension]
        if self.fleet is not None:
            args += ["--fleet", self.fleet]
        args.append("--json")
        return tuple(args)

    def try_in_process(
        self,
        plan: RunPlan,
        *,
        user_config_dir: Path,
        host: str,
        specs_loader: SpecsLoader,
    ) -> dict[str, Any] | None:
        del host
        specs = _load_fast_path_specs(plan, user_config_dir, specs_loader)
        if specs is None:
            return None
        from google.agents.cli.hub.owners import user_hook_extension
        from google.agents.cli.hub.status import ExtensionStatus

        if user_hook_extension(self.extension, specs, ("status",)) is None:
            return ExtensionStatus(self.extension).document()
        return None


@dataclass(frozen=True)
class MetricsOp(_HubOp):
    """`agents-cli hub metrics --window ...` (zero-hook fast path in process)."""

    window: str = "7d"

    def to_argv(self) -> tuple[str, ...]:
        return ("hub", "metrics", "--window", self.window, "--json")

    def try_in_process(
        self,
        plan: RunPlan,
        *,
        user_config_dir: Path,
        host: str,
        specs_loader: SpecsLoader,
    ) -> dict[str, Any] | None:
        del host
        specs = _load_fast_path_specs(plan, user_config_dir, specs_loader)
        if specs is None:
            return None
        from google.agents.cli.hub import metrics

        return metrics.try_fast_path(self.window, specs)


def _opt_flags(pairs: Sequence[tuple[str, str | None]]) -> list[str]:
    flags: list[str] = []
    for flag, value in pairs:
        if value is not None:
            flags += [flag, value]
    return flags


@dataclass(frozen=True)
class AgentMetricsOp(_HubOp):
    """`agents-cli deployments metrics --agent ...`."""

    agent: str
    env: str | None = None
    project: str | None = None
    region: str | None = None
    catalog_project: str | None = None
    resource: str | None = None
    range_id: str | None = None
    revision: str | None = None
    target: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        flags = _opt_flags(
            (
                ("--environment", self.env),
                ("--project", self.project),
                ("--region", self.region),
                ("--catalog-project", self.catalog_project),
                ("--resource", self.resource),
                ("--range", self.range_id),
                ("--revision", self.revision),
                ("--target", self.target),
            )
        )
        return ("deployments", "metrics", "--agent", self.agent, *flags, "--json")

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.deployments._cloud_monitoring import (
            DEFAULT_METRICS_RANGE,
            fetch_deployment_metrics,
        )

        return fetch_deployment_metrics(
            client,
            agent=self.agent,
            env=self.env,
            project=self.project,
            region=self.region,
            target=self.target,
            resource=self.resource,
            catalog_project=self.catalog_project,
            range_id=self.range_id or DEFAULT_METRICS_RANGE,
            revision=self.revision,
            cwd=cwd,
            user_config_dir=user_config_dir,
        )


@dataclass(frozen=True)
class AgentTraceSeriesOp(_HubOp):
    """`agents-cli deployments trace-series --agent ...`."""

    agent: str
    env: str | None = None
    project: str | None = None
    region: str | None = None
    catalog_project: str | None = None
    resource: str | None = None
    billing_project: str | None = None
    bucket: str | None = None
    align: str | None = None
    since: str | None = None
    until: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        flags = _opt_flags(
            (
                ("--environment", self.env),
                ("--project", self.project),
                ("--region", self.region),
                ("--catalog-project", self.catalog_project),
                ("--resource", self.resource),
                ("--billing-project", self.billing_project),
                ("--bucket", self.bucket),
                ("--align", self.align),
                ("--since", self.since),
                ("--until", self.until),
            )
        )
        return ("deployments", "trace-series", "--agent", self.agent, *flags, "--json")

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.deployments import _trace_quota
        from google.agents.cli.deployments.cmd_trace_series import (
            ALIGN_EPOCH,
            DEFAULT_BUCKET,
            deployment_trace_series,
        )

        with _trace_quota.hub_caller():
            return deployment_trace_series(
                client,
                agent=self.agent,
                env=self.env,
                project=self.project,
                region=self.region,
                resource=self.resource,
                catalog_project=self.catalog_project,
                billing_project=self.billing_project,
                since=self.since,
                until=self.until,
                bucket=self.bucket or DEFAULT_BUCKET,
                align=self.align or ALIGN_EPOCH,
                cwd=cwd,
                user_config_dir=user_config_dir,
            )


@dataclass(frozen=True)
class AgentTracesOp(_HubOp):
    """`agents-cli deployments traces --agent ...`."""

    agent: str
    env: str | None = None
    project: str | None = None
    region: str | None = None
    catalog_project: str | None = None
    resource: str | None = None
    billing_project: str | None = None
    limit: int | None = None
    since: str | None = None
    until: str | None = None
    page_token: str | None = None
    search: str | None = None
    session: str | None = None
    atif: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        flags = _opt_flags(
            (
                ("--environment", self.env),
                ("--project", self.project),
                ("--region", self.region),
                ("--catalog-project", self.catalog_project),
                ("--resource", self.resource),
                ("--billing-project", self.billing_project),
                ("--limit", str(self.limit) if self.limit is not None else None),
                ("--since", self.since),
                ("--until", self.until),
                ("--page-token", self.page_token),
                ("--search", self.search),
                ("--session", self.session),
                ("--atif", self.atif),
            )
        )
        return ("deployments", "traces", "--agent", self.agent, *flags, "--json")

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.deployments import _trace_quota
        from google.agents.cli.deployments._trajectory_store import (
            DEFAULT_ATIF,
            DEFAULT_TRACE_LIMIT,
            label_atif,
            list_deployment_traces,
        )

        eff_atif = self.atif or DEFAULT_ATIF
        with _trace_quota.hub_caller():
            doc = list_deployment_traces(
                client,
                agent=self.agent,
                env=self.env,
                project=self.project,
                region=self.region,
                resource=self.resource,
                catalog_project=self.catalog_project,
                billing_project=self.billing_project,
                since=self.since,
                until=self.until,
                limit=self.limit if self.limit is not None else DEFAULT_TRACE_LIMIT,
                page_token=self.page_token,
                search=self.search,
                session=self.session,
                atif=eff_atif,
                cwd=cwd,
                user_config_dir=user_config_dir,
            )
        label_atif(doc, eff_atif)
        return doc


@dataclass(frozen=True)
class AgentRevisionsOp(_HubOp):
    """`agents-cli deployments revisions --agent ...`."""

    agent: str
    env: str | None = None
    project: str | None = None
    region: str | None = None
    catalog_project: str | None = None
    resource: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        flags = _opt_flags(
            (
                ("--environment", self.env),
                ("--project", self.project),
                ("--region", self.region),
                ("--catalog-project", self.catalog_project),
                ("--resource", self.resource),
            )
        )
        return ("deployments", "revisions", "--agent", self.agent, *flags, "--json")

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.deployments.cmd_revisions import (
            fetch_deployment_revisions,
        )

        return fetch_deployment_revisions(
            client,
            agent=self.agent,
            env=self.env,
            project=self.project,
            region=self.region,
            resource=self.resource,
            catalog_project=self.catalog_project,
            cwd=cwd,
            user_config_dir=user_config_dir,
        )


DEPLOYMENT_OPS = (
    AgentMetricsOp,
    AgentTraceSeriesOp,
    AgentTracesOp,
    AgentRevisionsOp,
)


FleetOperation = (
    AgentsListOp
    | AgentsSearchOp
    | FleetMetricsOp
    | SignalsOp
    | SignalDetailOp
    | EvalRunsSummaryOp
    | AgentMetricsOp
    | AgentTraceSeriesOp
    | AgentTracesOp
    | AgentRevisionsOp
    | EvalRunsListOp
    | EvalRunShowOp
    | EvalRunTrajectoryOp
    | EvalDatasetsListOp
    | EvalDatasetShowOp
    | EvalExperimentsListOp
    | EvalExperimentShowOp
    | EvalLabelsListOp
    | EvalMetricsListOp
)
FastPathOperation = (
    PanelsOp
    | ActionsOp
    | TabsOp
    | ExtensionPanelsOp
    | ExtensionActionsOp
    | ExtensionStatusOp
    | MetricsOp
)
StreamableOperation = AgentsListOp | SignalsOp
HubOperation = FleetOperation | FastPathOperation

_FLEET_OPS = (
    AgentsListOp,
    AgentsSearchOp,
    FleetMetricsOp,
    SignalsOp,
    SignalDetailOp,
    EvalRunsSummaryOp,
    *DEPLOYMENT_OPS,
    *EVAL_OPS,
)
_FAST_PATH_OPS = (
    PanelsOp,
    ActionsOp,
    TabsOp,
    ExtensionPanelsOp,
    ExtensionActionsOp,
    ExtensionStatusOp,
    MetricsOp,
)


class FleetExecutor(Protocol):
    """In-process runner and streamer for local fleet operations."""

    def run_op(self, op: FleetOperation, plan: RunPlan) -> CliResult: ...

    def stream_op(self, op: StreamableOperation, plan: RunPlan) -> Iterator[str]: ...


@runtime_checkable
class HookOpExecutor(Protocol):
    """Optional in-process runner for extension hook read operations."""

    def run_hook_op(
        self,
        op: FastPathOperation,
        plan: RunPlan,
        *,
        user_config_dir: Path,
        specs_loader: SpecsLoader,
        host: str = "local",
    ) -> CliResult | None: ...


# ---------------------------------------------------------------- executor


class HubExecutor:
    """Runs and streams `agents-cli` commands and typed Hub operations for one hub instance."""

    def __init__(
        self,
        *,
        user_config_dir: Path | None = None,
        host: str = "local",
        specs_loader: SpecsLoader = _default_specs,
        in_process_fleet: FleetExecutor | None = None,
        fallback_run: CommandRunner | None = None,
        fallback_stream: CommandStreamer | None = None,
    ) -> None:
        self._user_config_dir = user_config_dir
        self._host = host
        self._specs_loader = specs_loader
        self._in_process_fleet = in_process_fleet
        self._fallback_run = fallback_run
        self._fallback_stream = fallback_stream
        self._fork_lock = threading.Lock()
        self._fork_server: ForkServer | None = None
        self._fork_retry: ForkServer | None = None
        self._fork_starting = False
        self._closed = False

    @property
    def in_process_fleet(self) -> FleetExecutor | None:
        """The in-process fleet adapter attached to this executor, if any."""
        return self._in_process_fleet

    @classmethod
    def default(
        cls,
        *,
        user_config_dir: Path,
        host: str = "local",
        in_process_fleet: FleetExecutor | None = None,
    ) -> HubExecutor:
        """Production executor: in-process fast paths, optional local fleet, child fallback."""
        return cls(
            user_config_dir=user_config_dir,
            host=host,
            in_process_fleet=in_process_fleet,
        )

    def run_op(self, op: HubOperation, plan: RunPlan) -> CliResult:
        """Run a typed Hub operation in process when eligible, else render argv for a child."""
        if self._in_process_fleet is not None and isinstance(op, _FLEET_OPS):
            if not isinstance(
                op, (EvalRunsSummaryOp, *EVAL_OPS)
            ) or op.can_run_in_process(plan):
                return self._in_process_fleet.run_op(op, plan)
        if self._user_config_dir is not None and isinstance(op, _FAST_PATH_OPS):
            started = time.monotonic()
            payload = op.try_in_process(
                plan,
                user_config_dir=self._user_config_dir,
                host=self._host,
                specs_loader=self._specs_loader,
            )
            if payload is not None:
                request = timing.current()
                if request is not None:
                    request.add("cli", "in-process", (time.monotonic() - started) * 1000)
                return CliResult(0, payload=payload)
            if self._fallback_run is None and isinstance(
                self._in_process_fleet, HookOpExecutor
            ):
                hook_result = self._in_process_fleet.run_hook_op(
                    op,
                    plan,
                    user_config_dir=self._user_config_dir,
                    specs_loader=self._specs_loader,
                    host=self._host,
                )
                if hook_result is not None:
                    return hook_result
        return self.run(list(op.to_argv()), plan)

    def stream_op(self, op: StreamableOperation, plan: RunPlan) -> Iterator[str]:
        """Stream `op` in process when available, else render argv for a child."""
        if self._in_process_fleet is not None:
            return self._in_process_fleet.stream_op(op, plan)
        if isinstance(op, AgentsListOp):
            return self.stream(op.to_stream_argv(), plan)
        result = self.run(op.to_argv(), plan)
        if result.returncode != 0:
            msg = result.error or "The signals read failed."
            return iter([json.dumps({"type": "error", "message": msg}, allow_nan=False)])
        return iter(
            [json.dumps({"type": "result", "result": result.payload}, allow_nan=False)]
        )

    def run(self, args: Sequence[str], plan: RunPlan) -> CliResult:
        """Run `agents-cli <args>` under `plan` via fallback runner or a child process."""
        if self._fallback_run is not None:
            return self._fallback_run(args, plan)
        with self._fork_lock:
            fork_server = self._fork_server
            retry = (
                self._fork_retry
                if fork_server is None and not self._fork_starting and not self._closed
                else None
            )
            if retry is not None:
                self._fork_starting = True
        if retry is not None:
            threading.Thread(
                target=self._finish_fork_start,
                args=(retry,),
                name="fork-server-retry",
                daemon=True,
            ).start()
        return run_agents_cli(args, plan, fork_server=fork_server)

    def stream(self, args: Sequence[str], plan: RunPlan) -> Iterator[str]:
        """Start `agents-cli <args>` (`--events jsonl`) and yield its event lines."""
        if self._fallback_stream is not None:
            return self._fallback_stream(args, plan)
        return stream_agents_cli(args, plan)

    def start_fork_server(self, cwd: Path) -> ForkServer | None:
        """Start this instance's warm `agents-cli` zygote; None when disabled or unsupported."""
        if os.environ.get(FORKSERVER_ENV) == "0" or not forkserver_supported():
            return None
        with self._fork_lock:
            if self._closed:
                return None
            if self._fork_server is not None:
                return self._fork_server
            server = self._fork_retry
            if server is None:
                server = ForkServer(read_env(RunPlan(cwd, ExtensionScope.USER)), cwd)
            self._fork_starting = True
        return self._finish_fork_start(server)

    def _finish_fork_start(self, server: ForkServer) -> ForkServer | None:
        try:
            started = server.start()
        except Exception:
            with self._fork_lock:
                self._fork_starting = False
            raise
        result: ForkServer | None
        with self._fork_lock:
            self._fork_starting = False
            if self._closed:
                self._fork_retry = None
                should_close = started
                result = None
            elif not started:
                # A transient startup timeout (such as Cloud Run idle CPU throttling)
                # leaves `broken` False so the next active command retries in the background.
                self._fork_retry = None if getattr(server, "broken", True) else server
                should_close = False
                result = None
            elif self._fork_server is not None:
                self._fork_retry = None
                should_close = True
                result = self._fork_server
            else:
                self._fork_server = server
                self._fork_retry = None
                should_close = False
                result = server
        if should_close:
            server.close()
        return result

    def close(self) -> None:
        """Stop this instance's fork server, if started."""
        with self._fork_lock:
            self._closed = True
            server, self._fork_server = self._fork_server, None
            self._fork_retry = None
        if server is not None:
            server.close()
