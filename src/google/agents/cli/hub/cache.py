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

"""Unified per-person hub cache for CLI reads, fleet snapshots, and eval summaries.

One module owns TTL, stale-while-revalidate, single-flight coalescing, per-person
eviction caps, invalidation generations, and the typed `CacheScope` cascade table.
Callers and routes talk to `HubContext.cache` (`get_read`, `get_fleet`,
`summarize_evals`, `invalidate`) and never drop raw argv tuples or wire `on_drop`
callbacks.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar

import click

from google.agents.cli._credentials import adc_file_stamp, current_person
from google.agents.cli._local_repos import (
    HUB_CONFIG_FILE,
    auto_learned_repos,
    read_hub_config,
    recent_path,
    scan_local_workspace,
    session_repo_path,
)
from google.agents.cli._project import (
    LEGACY_MANIFEST_FILENAME,
    MANIFEST_RELPATH,
)
from google.agents.cli.deployments._telemetry_cache import TelemetryReadCache
from google.agents.cli.eval import _paths
from google.agents.cli.eval._datasets import resolve_local_eval_repo
from google.agents.cli.eval._run_model import EVAL_RUNS_SUMMARY_SCHEMA
from google.agents.cli.eval._shared_reads import sharing_reads
from google.agents.cli.extension import _paths as _ext_paths
from google.agents.cli.extension._shared_sets import own_extension_sets
from google.agents.cli.hub import timing
from google.agents.cli.hub.fleet_snapshot import (
    FleetSnapshot,
    SnapshotKey,
    freshness_for,
    seeding_fleet_snapshot,
    snapshot_key,
)
from google.agents.cli.hub.freshness import Freshness
from google.agents.cli.hub.live_cache import (
    DiskJsonStore,
    default_fleet_disk_stores,
)
from google.agents.cli.hub.runner import CliResult, CommandRunner, RunPlan
from google.agents.cli.hub.unread import has_unread

if TYPE_CHECKING:
    from google.agents.cli.hub.executor import HubExecutor, HubOperation

logger = logging.getLogger(__name__)

# Results the read cache keeps at most: about 20 reads for each of 25 people.
READ_CACHE_MAX_ENTRIES = 512
# Results kept for one signed-in person, so one person cannot push the others out.
READ_CACHE_MAX_PER_PERSON = 64
# A refresh asked for this soon after a read's run started answers with that result.
REFRESH_MIN_AGE_SECONDS = 5
# A slow read whose run outlasted its ttl stays fresh this long after it lands (at most its ttl).
_FRESH_AFTER_LANDING_SECONDS = 5

MAX_SNAPSHOT_ENTRIES = 128
MAX_SNAPSHOTS_PER_PERSON = 16

EVAL_DEFAULT_TTL_SECONDS = 60.0
MAX_EVAL_ENTRIES = 256
MAX_EVAL_PER_PERSON = 64
# Minimum interval between full local-repo/eval directory scans in `HubCache.sync_local`.
LOCAL_SYNC_INTERVAL_SECONDS = 1.0
# Reuse a stamp-validated local workspace scan up to CATALOG freshness when sync_local tracks disk stamps.
_LOCAL_WORKSPACE_TTL_SECONDS = 30.0

_CANONICAL_FLEET_ARGV = ("hub", "agents", "list", "--json")

K = TypeVar("K")
V = TypeVar("V")

# (argv, plan, person, variant)
_ReadKey = tuple[tuple[str, ...], RunPlan, str, str]
# (person, view, cwd, project, catalog_project)
_SignalsKey = tuple[str, str, Path, str | None, str | None]
# (person, source_id, cwd, project, catalog_project, agents)
_SignalSourceKey = tuple[str, str, Path, str | None, str | None, tuple[str, ...]]
# (person, range_id, deployment_key)
_ServingMetricKey = tuple[str, str, tuple[Any, ...]]
SummaryLoader = Callable[[Sequence[str]], Mapping[str, Any]]
_StatToken = tuple[int, int, int] | None
_InflightEval = tuple[str, dict[str, Any], list[Any]]


class CacheScope(Enum):
    """Named command-prefix scopes for `HubCache.invalidate`."""

    FLEET = ("hub", "agents", "list")
    AGENTS_SEARCH = ("hub", "agents", "search")
    REVISIONS = ("deployments", "revisions")
    FLEET_METRICS = ("hub", "fleet-metrics")
    SIGNALS = ("hub", "signals")
    PANELS = ("hub", "panels")
    ACTIONS = ("hub", "actions")
    BINDINGS = ("hub", "bindings")
    TABS = ("hub", "tabs")
    EXTENSIONS = ("extension", "list")
    EXTENSION_STATUS = ("hub", "status")
    EVAL_RUNS = ("eval", "runs")
    EVAL_SUMMARY = ("eval", "runs", "summary")
    EVAL_EXPERIMENTS = ("eval", "experiment")
    EVAL_DATASETS = ("eval", "dataset")
    EVAL_LABELS = ("eval", "labels")
    SESSION = ("hub", "session")
    PROJECTS = ("hub", "projects")
    SOURCES = ("sources", "status")
    # Local run outputs (`artifacts/agent_events/*`, local sessions/traces, and local-session fleet turns).
    LOCAL_TRACES = ("hub", "local-traces")


@dataclass(frozen=True)
class ScopeEffect:
    """What invalidating one `CacheScope` clears (expanded transitively)."""

    scopes: tuple[CacheScope, ...] = ()
    # Clear every `FleetSnapshot` (plain and lifecycle).
    fleet_snapshots: bool = False
    # Clear only lifecycle fleet entries (`SnapshotKey.with_lifecycle` and
    # `hub agents list ... --lifecycle` reads), preserving plain fleet listings
    # and `FLEET_METRICS`.
    fleet_lifecycle: bool = False
    eval_snapshots: bool = False
    signal_sources: bool = False


@dataclass(frozen=True)
class ExpandedScope:
    """Transitive invalidation plan produced by `expand_scopes`."""

    scopes: tuple[CacheScope, ...]
    fleet_snapshots: bool
    fleet_lifecycle: bool
    eval_snapshots: bool
    signal_sources: bool = False


# Explicit cascade table: every cross-store dependency lives here.
SCOPE_CASCADE: Mapping[CacheScope, ScopeEffect] = {
    CacheScope.FLEET: ScopeEffect(
        scopes=(
            CacheScope.REVISIONS,
            CacheScope.AGENTS_SEARCH,
            CacheScope.TABS,
            CacheScope.FLEET_METRICS,
            CacheScope.SIGNALS,
        ),
        fleet_snapshots=True,
        signal_sources=True,
    ),
    CacheScope.EVAL_RUNS: ScopeEffect(
        scopes=(CacheScope.EVAL_SUMMARY, CacheScope.SIGNALS),
        fleet_lifecycle=True,
        eval_snapshots=True,
    ),
    CacheScope.EVAL_SUMMARY: ScopeEffect(
        scopes=(CacheScope.SIGNALS,),
        fleet_lifecycle=True,
        eval_snapshots=True,
        signal_sources=True,
    ),
    CacheScope.SOURCES: ScopeEffect(signal_sources=True),
}

# Scopes invalidated when a background hub job finishes.
JOB_END_SCOPES: tuple[CacheScope, ...] = (
    CacheScope.FLEET,
    CacheScope.EVAL_RUNS,
    CacheScope.EVAL_EXPERIMENTS,
    CacheScope.PANELS,
    CacheScope.ACTIONS,
    CacheScope.BINDINGS,
)

# Scopes invalidated when local `hub.yaml` changes on disk.
HUB_CONFIG_SCOPES: tuple[CacheScope, ...] = (
    CacheScope.SESSION,
    CacheScope.FLEET,
    CacheScope.PROJECTS,
    CacheScope.SOURCES,
)

# Scopes invalidated when a CLI eval run/grade/experiment changes local eval outputs.
# Uses LOCAL_TRACES (not FLEET_METRICS) so local-session fleet turns refresh while remote
# Cloud Monitoring / BigQuery deployment readings stay warm in `_serving_metrics`.
LOCAL_EVAL_SCOPES: tuple[CacheScope, ...] = (
    CacheScope.EVAL_RUNS,
    CacheScope.EVAL_EXPERIMENTS,
    CacheScope.EVAL_DATASETS,
    CacheScope.LOCAL_TRACES,
)


@dataclass(frozen=True)
class WriteOperation:
    """Single source of truth for one write operation's cache invalidation."""

    scopes: tuple[CacheScope, ...]
    # Exact CLI command paths (e.g. "eval.run", "extension.config.set") that trigger this rule.
    command_paths: tuple[str, ...] = ()
    # CLI command-path prefixes (e.g. "eval.", "scaffold.", "publish.") that trigger this rule
    # when no exact `command_paths` entry or `_READ_ONLY_EVAL_COMMANDS` matches.
    command_prefixes: tuple[str, ...] = ()
    # True when started via `JobManager.start` (deduplicated against CLI activity records).
    is_job: bool = False
    # Scopes invalidated only for the current viewer (`mine=True`) on synchronous routes.
    viewer_scopes: tuple[CacheScope, ...] = ()


# Single write-to-cache-scope table driving hub routes, background jobs, and CLI activity.
WRITE_OPERATIONS: Mapping[str, WriteOperation] = {
    # Background hub jobs (`JobManager.start`).
    "eval-run": WriteOperation(
        scopes=LOCAL_EVAL_SCOPES,
        command_paths=("eval.run",),
        is_job=True,
    ),
    "eval-grade": WriteOperation(
        scopes=LOCAL_EVAL_SCOPES,
        command_paths=("eval.grade",),
        is_job=True,
    ),
    "deploy": WriteOperation(
        scopes=(*JOB_END_SCOPES, CacheScope.SESSION),
        command_paths=("deploy",),
        is_job=True,
    ),
    "source-setup": WriteOperation(
        scopes=(CacheScope.SOURCES, CacheScope.SIGNALS, CacheScope.FLEET_METRICS),
        command_paths=("sources.setup",),
        is_job=True,
    ),
    "alerts-sync": WriteOperation(
        scopes=(CacheScope.SIGNALS, CacheScope.FLEET),
        command_paths=("deployments.alerts.sync",),
        is_job=True,
    ),
    "action": WriteOperation(
        scopes=JOB_END_SCOPES,
        command_paths=("hub.actions.run",),
        is_job=True,
    ),
    # Synchronous write routes.
    "extension-settings": WriteOperation(
        scopes=(
            CacheScope.FLEET,
            CacheScope.SESSION,
            CacheScope.PANELS,
            CacheScope.ACTIONS,
            CacheScope.BINDINGS,
            CacheScope.EXTENSION_STATUS,
        ),
        command_paths=("extension.config.set",),
    ),
    "eval-run-tag": WriteOperation(
        scopes=(CacheScope.EVAL_RUNS,),
        command_paths=("eval.runs.tag",),
    ),
    "eval-experiment-save": WriteOperation(
        scopes=(CacheScope.EVAL_EXPERIMENTS,),
        command_paths=("eval.experiment.save",),
    ),
    "eval-experiment-update": WriteOperation(
        scopes=(CacheScope.EVAL_EXPERIMENTS,),
        command_paths=("eval.experiment.update",),
    ),
    "eval-experiment-delete": WriteOperation(
        scopes=(CacheScope.EVAL_EXPERIMENTS,),
        command_paths=("eval.experiment.delete",),
    ),
    "eval-dataset-create": WriteOperation(
        scopes=(CacheScope.EVAL_DATASETS,),
        command_paths=("eval.dataset.create",),
    ),
    "eval-dataset-add-case": WriteOperation(
        scopes=(CacheScope.EVAL_DATASETS,),
        command_paths=("eval.dataset.add-case",),
    ),
    "eval-dataset-remove-case": WriteOperation(
        scopes=(CacheScope.EVAL_DATASETS,),
        command_paths=("eval.dataset.remove-case",),
    ),
    "eval-annotate": WriteOperation(
        scopes=(CacheScope.EVAL_LABELS,),
        command_paths=("eval.annotate",),
    ),
    "settings-project": WriteOperation(
        scopes=(
            CacheScope.SESSION,
            CacheScope.FLEET,
            CacheScope.PROJECTS,
            CacheScope.SOURCES,
        ),
        command_paths=("hub.projects.set",),
    ),
    "action-run": WriteOperation(
        scopes=(CacheScope.FLEET,),
        viewer_scopes=(CacheScope.PANELS, CacheScope.ACTIONS, CacheScope.BINDINGS),
    ),
    "google-access": WriteOperation(
        scopes=(),
        viewer_scopes=(CacheScope.FLEET, CacheScope.PANELS, CacheScope.ACTIONS),
    ),
    # CLI-only mutating activity commands (no HTTP route or background job).
    "local-run": WriteOperation(
        scopes=(CacheScope.LOCAL_TRACES,),
        command_paths=("run",),
    ),
    "eval-write": WriteOperation(
        scopes=LOCAL_EVAL_SCOPES,
        command_prefixes=("eval.",),
    ),
    "fleet-write": WriteOperation(
        scopes=(CacheScope.FLEET, CacheScope.SESSION),
        command_paths=(
            "create",
            "hub.add",
            "hub.remove",
            "hub.link",
            "hub.migrate-registry",
        ),
        command_prefixes=("scaffold.", "publish."),
    ),
    "extension-write": WriteOperation(
        scopes=(
            CacheScope.FLEET,
            CacheScope.SESSION,
            CacheScope.EXTENSIONS,
            CacheScope.EXTENSION_STATUS,
        ),
        command_paths=(
            "extension.add",
            "extension.remove",
            "extension.sync",
            "extension.update",
        ),
    ),
    "alert-create": WriteOperation(
        scopes=(CacheScope.SIGNALS, CacheScope.SOURCES),
        command_paths=("deployments.alerts.create",),
    ),
    "action-finish": WriteOperation(
        scopes=(CacheScope.FLEET, CacheScope.ACTIONS),
        command_paths=("hub.actions.finish",),
    ),
    "telemetry-setup": WriteOperation(
        scopes=(CacheScope.SOURCES,),
        command_paths=("telemetry.setup",),
    ),
    "observability-write": WriteOperation(
        scopes=(CacheScope.FLEET, CacheScope.SOURCES),
        command_paths=("observability.enable", "observability.disable"),
    ),
}

# Activity commands started by `JobManager` (`caller == "acc"`), mapped to their job
# operation name. When this hub owns the job (`JobManager.owns`), `_wait` invalidates
# and broadcasts on job end, so `_on_activity_end` skips the activity end.
_HUB_JOB_OPERATION_BY_COMMAND: Mapping[str, str] = {
    cmd: op
    for op, spec in WRITE_OPERATIONS.items()
    if spec.is_job
    for cmd in spec.command_paths
}

_SCOPES_BY_COMMAND_PATH: Mapping[str, tuple[CacheScope, ...]] = {
    cmd: spec.scopes for spec in WRITE_OPERATIONS.values() for cmd in spec.command_paths
}

_SCOPES_BY_COMMAND_PREFIX: tuple[tuple[str, tuple[CacheScope, ...]], ...] = tuple(
    (prefix, spec.scopes)
    for spec in WRITE_OPERATIONS.values()
    for prefix in spec.command_prefixes
)


def write_operation(operation: str) -> WriteOperation:
    """Look up the `WriteOperation` cache invalidation rule for `operation`."""
    return WRITE_OPERATIONS[operation]


def scopes_for_job_operation(operation: str | None) -> tuple[CacheScope, ...]:
    """Cache scopes invalidated when a background hub job of `operation` ends."""
    if operation and operation in WRITE_OPERATIONS:
        return WRITE_OPERATIONS[operation].scopes
    return JOB_END_SCOPES


def hub_job_operation(command_path: str | None) -> str | None:
    """The `JobManager` operation matching `command_path`, or None if not a hub job command."""
    if not command_path:
        return None
    return _HUB_JOB_OPERATION_BY_COMMAND.get(command_path)


# Read-only `eval.*` commands excluded from the `"eval."` prefix rule in `WRITE_OPERATIONS`.
_READ_ONLY_EVAL_COMMANDS = frozenset(
    {
        "eval.runs.list",
        "eval.runs.show",
        "eval.runs.summary",
        "eval.runs.trajectory",
        "eval.dataset.list",
        "eval.dataset.show",
        "eval.metric.list",
        "eval.compare",
        "eval.analyze",
        "eval.results",
        "eval.experiment.list",
        "eval.experiment.show",
        "eval.labels.list",
    }
)


# Coalesce window for burst CLI activity invalidations.
ACTIVITY_DEBOUNCE_SECONDS = 2.0

# Stable cache-domain tokens attached to streamed activity `end` events (`affects`).
ACTIVITY_AFFECT_DOMAINS: tuple[str, ...] = (
    "fleet",
    "lifecycle",
    "evals",
    "signals",
    "fleet_metrics",
    "session",
    "traces",
    "info",
)


def scopes_for_activity_command(command_path: str | None) -> tuple[CacheScope, ...]:
    """Cache scopes a finished mutating CLI command invalidates, or empty for pure reads.

    A local `run` writes only local session/event files: it invalidates `LOCAL_TRACES`
    (local trace reads and local-session fleet turns) without dropping remote Cloud
    Monitoring / BigQuery deployment readings (`FLEET_METRICS`).
    """
    if not command_path or command_path in _READ_ONLY_EVAL_COMMANDS:
        return ()
    if command_path in _SCOPES_BY_COMMAND_PATH:
        return _SCOPES_BY_COMMAND_PATH[command_path]
    for prefix, scopes in _SCOPES_BY_COMMAND_PREFIX:
        if command_path.startswith(prefix):
            return scopes
    return ()


def affects_for_scopes(scopes: Sequence[CacheScope]) -> tuple[str, ...]:
    """Derive stable wire `affects` domain tokens from `scopes` via `SCOPE_CASCADE`."""
    if not scopes:
        return ()
    plan = expand_scopes(scopes)
    domains: list[str] = []
    if CacheScope.FLEET in plan.scopes or plan.fleet_snapshots:
        domains.append("fleet")
    elif plan.fleet_lifecycle:
        domains.append("lifecycle")
    if (
        plan.eval_snapshots
        or CacheScope.EVAL_RUNS in plan.scopes
        or CacheScope.EVAL_SUMMARY in plan.scopes
        or CacheScope.EVAL_EXPERIMENTS in plan.scopes
        or CacheScope.EVAL_DATASETS in plan.scopes
        or CacheScope.EVAL_LABELS in plan.scopes
    ):
        domains.append("evals")
    if CacheScope.SIGNALS in plan.scopes:
        domains.append("signals")
    if CacheScope.FLEET_METRICS in plan.scopes:
        domains.append("fleet_metrics")
    if CacheScope.SESSION in plan.scopes:
        domains.append("session")
    if CacheScope.LOCAL_TRACES in plan.scopes:
        domains.append("traces")
    return tuple(domains)


def activity_affects(command_path: str | None) -> tuple[str, ...]:
    """Wire `affects` tokens for a finished mutating CLI command (including ACC-started ones)."""
    return affects_for_scopes(scopes_for_activity_command(command_path))


class DebouncedInvalidator:
    """Coalesce burst activity invalidations within `window_seconds` (leading + trailing).

    `on_flush`, when given, runs immediately *after* each `invalidate(*scopes)` call
    (both on leading-edge flushes and on trailing-edge coalesced flushes) with the
    invalidated scopes and the distinct affected agent names.
    """

    def __init__(
        self,
        invalidate: Callable[..., None],
        *,
        on_flush: Callable[[tuple[CacheScope, ...], tuple[str, ...]], None] | None = None,
        window_seconds: float = ACTIVITY_DEBOUNCE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        schedule_timer: Callable[[float, Callable[[], None]], Any] | None = None,
    ) -> None:
        self._invalidate = invalidate
        self._on_flush = on_flush
        self._window = window_seconds
        self._clock = clock
        self._schedule_timer = schedule_timer
        self._lock = threading.Lock()
        self._last_flushed = float("-inf")
        self._pending: dict[CacheScope, None] = {}
        self._pending_agents: dict[str, None] = {}
        self._timer: Any = None
        self._closed = False

    def schedule(self, scopes: Sequence[CacheScope], *, agent: str | None = None) -> bool:
        """Invalidate immediately outside the coalesce window; else coalesce until it ends.

        Returns True when invalidated immediately (leading edge), False when deferred or skipped.
        """
        if not scopes:
            return False
        flush_now: tuple[CacheScope, ...] = ()
        agents_now: tuple[str, ...] = ()
        with self._lock:
            if self._closed:
                return False
            now = self._clock()
            elapsed = now - self._last_flushed
            if elapsed >= self._window and self._timer is None:
                self._last_flushed = now
                flush_now = tuple(dict.fromkeys(scopes))
                agents_now = (agent,) if agent else ()
            else:
                for scope in scopes:
                    self._pending[scope] = None
                if agent:
                    self._pending_agents[agent] = None
                if self._timer is None:
                    delay = max(0.0, self._window - elapsed)
                    if self._schedule_timer is not None:
                        self._timer = self._schedule_timer(delay, self._flush)
                    else:
                        timer = threading.Timer(delay, self._flush)
                        timer.daemon = True
                        self._timer = timer
                        timer.start()
        if flush_now:
            self._invalidate(*flush_now)
            if self._on_flush is not None:
                self._on_flush(flush_now, agents_now)
            return True
        return False

    def _flush(self) -> None:
        with self._lock:
            self._timer = None
            if self._closed or not self._pending:
                self._pending.clear()
                self._pending_agents.clear()
                return
            to_drop = tuple(self._pending)
            agents = tuple(self._pending_agents)
            self._pending.clear()
            self._pending_agents.clear()
            self._last_flushed = self._clock()
        self._invalidate(*to_drop)
        if self._on_flush is not None:
            self._on_flush(to_drop, agents)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending.clear()
            self._pending_agents.clear()
            timer = self._timer
            self._timer = None
        if timer is not None:
            cancel = getattr(timer, "cancel", None)
            if callable(cancel):
                cancel()


def expand_scopes(scopes: Sequence[CacheScope]) -> ExpandedScope:
    """Transitively expand `scopes` through `SCOPE_CASCADE`."""
    seen: dict[CacheScope, None] = {}
    queue = list(scopes)
    drop_fleet = False
    drop_fleet_lifecycle = False
    drop_eval = False
    drop_signal_sources = False
    while queue:
        scope = queue.pop(0)
        if scope in seen:
            continue
        seen[scope] = None
        effect = SCOPE_CASCADE.get(scope)
        if effect is not None:
            drop_fleet = drop_fleet or effect.fleet_snapshots
            drop_fleet_lifecycle = drop_fleet_lifecycle or effect.fleet_lifecycle
            drop_eval = drop_eval or effect.eval_snapshots
            drop_signal_sources = drop_signal_sources or effect.signal_sources
            queue.extend(effect.scopes)
    return ExpandedScope(
        scopes=tuple(seen),
        fleet_snapshots=drop_fleet,
        fleet_lifecycle=drop_fleet_lifecycle and not drop_fleet,
        eval_snapshots=drop_eval,
        signal_sources=drop_signal_sources,
    )


# Viewer scopes invalidated (`mine=True`) before running a read with `?refresh=1`.
REFRESH_CASCADE: tuple[tuple[tuple[str, ...], tuple[CacheScope, ...]], ...] = (
    (
        CacheScope.SESSION.value,
        (
            CacheScope.SESSION,
            CacheScope.FLEET,
            CacheScope.PROJECTS,
            CacheScope.SOURCES,
        ),
    ),
    (CacheScope.FLEET_METRICS.value, (CacheScope.FLEET_METRICS,)),
    (CacheScope.SIGNALS.value, (CacheScope.SIGNALS, CacheScope.SOURCES)),
    (CacheScope.EVAL_SUMMARY.value, (CacheScope.EVAL_SUMMARY,)),
    (("eval", "runs", "list"), (CacheScope.EVAL_SUMMARY,)),
)

# Read prefixes that skip `refresh_min_age_seconds` cooldown when `?refresh=1` is requested.
_IMMEDIATE_REFRESH_PREFIXES: tuple[tuple[str, ...], ...] = (CacheScope.SESSION.value,)

# Read prefixes that consume a seeded canonical `FleetSnapshot` in child processes.
_SNAPSHOT_CONSUMER_PREFIXES: tuple[tuple[str, ...], ...] = (
    CacheScope.FLEET_METRICS.value,
    CacheScope.SIGNALS.value,
)


def _is_lifecycle_fleet_read(argv: tuple[str, ...]) -> bool:
    return argv[: len(CacheScope.FLEET.value)] == CacheScope.FLEET.value and (
        "--lifecycle" in argv
    )


def _is_canonical_fleet_read(argv: tuple[str, ...]) -> bool:
    return argv == _CANONICAL_FLEET_ARGV


def _is_snapshot_consumer(argv: tuple[str, ...]) -> bool:
    if any(argv[: len(prefix)] == prefix for prefix in _SNAPSHOT_CONSUMER_PREFIXES):
        return True
    # Team-instance `?lifecycle=1` reuses the canonical snapshot instead of re-listing the fleet.
    return (
        _is_lifecycle_fleet_read(argv)
        and "--all" not in argv
        and "--unlisted" not in argv
        and "--no-extensions" not in argv
        and "--refresh" not in argv
    )


def _hub_yaml_agent_paths(user_config_dir: Path) -> tuple[str, ...]:
    """Resolved `agents:` paths from `hub.yaml` for lightweight manifest/eval statting."""
    config = read_hub_config(user_config_dir, [])
    out: list[str] = []
    for entry in config.agents:
        path = Path(entry).expanduser()
        if not path.is_absolute():
            path = user_config_dir / path
        out.append(str(path))
    return tuple(sorted(set(out)))


def _recent_file_stamps() -> tuple[_StatToken, _StatToken]:
    return (_stat_token(recent_path()), _stat_token(session_repo_path()))


def _tracked_recent_paths() -> tuple[str, ...]:
    # Preserve merged recency order so switching the active checkout of a
    # same-name agent invalidates `CacheScope.FLEET`.
    return tuple(dict.fromkeys(auto_learned_repos()))


def _local_repos_and_eval_stamps(
    project_dir: Path,
    hub_agent_paths: tuple[str, ...],
    recent_paths: tuple[str, ...],
) -> tuple[tuple[Any, ...], tuple[Any, ...], tuple[Any, ...]]:
    """Cheap stat-only stamps of local repo membership/manifests, evals, and labels."""
    tracked = tuple(sorted({*recent_paths, *hub_agent_paths}))
    manifest_stamps = tuple((p, _manifest_stat_tokens(Path(p))) for p in tracked)
    project_manifest_tokens = _manifest_stat_tokens(project_dir)
    repos_stamp: tuple[Any, ...] = (
        recent_paths,
        manifest_stamps,
        project_manifest_tokens,
    )
    eval_roots = list(tracked)
    if any(token is not None for token in project_manifest_tokens):
        eval_roots.append(str(project_dir))
    sorted_roots = sorted(set(eval_roots))
    evals_stamp: tuple[Any, ...] = tuple(
        (
            p,
            local_eval_stamp(Path(p)),
            _stat_token(Path(p) / _paths.ARTIFACTS_DIR / _paths.EXPERIMENTS_SUBDIR),
        )
        for p in sorted_roots
    )
    labels_stamp: tuple[Any, ...] = tuple(
        (p, local_labels_stamp(Path(p))) for p in sorted_roots
    )
    return repos_stamp, evals_stamp, labels_stamp


def _manifest_stat_tokens(repo_dir: Path) -> tuple[Any, Any]:
    return (
        _stat_token(repo_dir / MANIFEST_RELPATH),
        _stat_token(repo_dir / LEGACY_MANIFEST_FILENAME),
    )


def _default_local_disk_stores() -> tuple[DiskJsonStore, ...]:
    return default_fleet_disk_stores(_ext_paths.user_cache_root())


@dataclass(frozen=True)
class EvalSummaryKey:
    """Cache key for one agent's `eval-runs-list/v1` document."""

    person: str
    agent: str
    project: str | None = None
    catalog_project: str | None = None
    repo_root: Path | None = None


def _stat_token(path: Path) -> _StatToken:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns)


# Non-eval runtime outputs written under `artifacts/` during local Playground chats.
# Excluding them keeps chat/session/log writes from invalidating sibling agents' eval caches.
_RUNTIME_ARTIFACT_NAMES = frozenset(
    {
        "logs",
        "files",
        "agent_events",
        "sessions.db",
        "sessions.db-wal",
        "sessions.db-shm",
        "sessions.db-journal",
    }
)


def local_eval_stamp(repo_root: Path | None) -> tuple[Any, ...] | None:
    """Lightweight mtime/size stamp of a local repo's eval inputs, or None without a repo.

    Stats `artifacts/runs/*/run.json`, `artifacts/grade_results/results_*.json`,
    the default eval config, immediate children of `artifacts/` generically (no
    extension names), and root-level `*.yaml`/`*.yml` config files so any
    extension-owned local eval directory or config invalidates the cache.
    """
    if repo_root is None:
        return None
    artifacts_dir = repo_root / _paths.ARTIFACTS_DIR
    runs_dir = artifacts_dir / "runs"
    runs_dir_stat = _stat_token(runs_dir)
    run_stamps: list[tuple[str, _StatToken]] = []
    if runs_dir_stat is not None:
        try:
            children = sorted(runs_dir.iterdir())
        except OSError:
            children = []
        for child in children:
            st = _stat_token(child / "run.json")
            if st is not None:
                run_stamps.append((child.name, st))

    grade_dir = artifacts_dir / _paths.GRADE_RESULTS_SUBDIR
    grade_dir_stat = _stat_token(grade_dir)
    grade_stamps: list[tuple[str, _StatToken]] = []
    if grade_dir_stat is not None:
        try:
            files = sorted(grade_dir.glob("results_*.json"))
        except OSError:
            files = []
        for res in files:
            st = _stat_token(res)
            if st is not None:
                grade_stamps.append((res.name, st))

    # Generic immediate children of `artifacts/` (catches extension folders like
    # `artifacts/harbor` without naming any extension in core).
    artifacts_children: list[tuple[str, _StatToken]] = []
    if _stat_token(artifacts_dir) is not None:
        try:
            art_entries = sorted(artifacts_dir.iterdir())
        except OSError:
            art_entries = []
        for child in art_entries:
            if (
                child.name in ("runs", _paths.GRADE_RESULTS_SUBDIR, _paths.LABELS_SUBDIR)
                or child.name in _RUNTIME_ARTIFACT_NAMES
            ):
                continue
            st = _stat_token(child)
            if st is not None:
                artifacts_children.append((child.name, st))

    # Generic root-level YAML files (catches extension configs like `harbor.yaml`
    # and repo-root eval configs without naming any extension in core).
    root_yaml_stamps: list[tuple[str, _StatToken]] = []
    try:
        root_entries = sorted(repo_root.iterdir())
    except OSError:
        root_entries = []
    for entry in root_entries:
        if entry.suffix.lower() in (".yaml", ".yml"):
            st = _stat_token(entry)
            if st is not None:
                root_yaml_stamps.append((entry.name, st))

    cfg_stat = _stat_token(_paths.default_eval_config(repo_root))
    return (
        runs_dir_stat,
        tuple(run_stamps),
        grade_dir_stat,
        tuple(grade_stamps),
        tuple(artifacts_children),
        tuple(root_yaml_stamps),
        cfg_stat,
    )


def local_labels_stamp(repo_root: Path | None) -> tuple[Any, ...] | None:
    """Lightweight mtime/size stamp of `artifacts/labels/{human,external}/*.jsonl`."""
    if repo_root is None:
        return None
    labels_dir = repo_root / _paths.ARTIFACTS_DIR / _paths.LABELS_SUBDIR
    if _stat_token(labels_dir) is None:
        return None
    sub_stamps: list[tuple[str, _StatToken, tuple[tuple[str, _StatToken], ...]]] = []
    for sub in (_paths.HUMAN_LABELS_SUBDIR, _paths.EXTERNAL_LABELS_SUBDIR):
        sub_dir = labels_dir / sub
        dir_stat = _stat_token(sub_dir)
        file_stamps: list[tuple[str, _StatToken]] = []
        if dir_stat is not None:
            try:
                files = sorted(sub_dir.glob("*.jsonl"))
            except OSError:
                files = []
            for path in files:
                st = _stat_token(path)
                if st is not None:
                    file_stamps.append((path.name, st))
        sub_stamps.append((sub, dir_stat, tuple(file_stamps)))
    return tuple(sub_stamps)


def _start_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True).start()


def _current_email() -> str:
    person = current_person()
    return person.email if person is not None else ""


def _note_cache(state: str, dur_ms: float = 0.0) -> None:
    request = timing.current()
    if request is not None:
        request.note_cache(state, dur_ms)


def _drop_oldest(
    entries: dict[K, Any],
    keys: list[K],
    keep: int,
    expiry_of: Callable[[Any], float],
) -> None:
    """Delete earliest-expiring keys from `entries` until at most `keep` remain. Hold the lock."""
    if len(keys) <= keep:
        return
    keys.sort(key=lambda k: expiry_of(entries[k]))
    for key in keys[: len(keys) - max(keep, 0)]:
        del entries[key]


@dataclass(frozen=True)
class _SlotEntry(Generic[V]):
    fresh_until: float
    servable_until: float
    value: V
    started: float


class _SlotStore(Generic[K, V]):
    """Shared TTL, stale-while-revalidate, single-flight, and per-person cap engine."""

    def __init__(
        self,
        *,
        clock: Callable[[], float],
        start_background: Callable[[Callable[[], None]], None],
        max_entries: int,
        max_per_person: int,
        person_of: Callable[[K], str],
        drops_of: Callable[[K], int],
    ) -> None:
        self._clock = clock
        self._start_background = start_background
        self._max_entries = max_entries
        self._max_per_person = max_per_person
        self._person_of = person_of
        self._drops_of = drops_of
        self._lock = threading.Lock()
        self._entries: dict[K, _SlotEntry[V]] = {}
        self._running: dict[K, Future[V]] = {}

    def get(
        self,
        key: K,
        load: Callable[[], V],
        *,
        ttl_seconds: float,
        stale_seconds: float = 0.0,
        refresh: bool = False,
        refresh_min_age: float = 0.0,
        refresh_load: Callable[[], V] | None = None,
        keepable: Callable[[V], bool],
        partial_window: Callable[[V], tuple[float, float]] | None = None,
        on_state: Callable[[str, float], None] | None = None,
        bg_label: str = "cache entry",
        allow_stale: bool = True,
    ) -> V:
        if ttl_seconds <= 0:
            if on_state is not None:
                on_state("miss", 0.0)
            return load()
        if refresh:
            if refresh_min_age > 0:
                with self._lock:
                    hit = self._entries.get(key)
                if hit is not None and self._clock() - hit.started < refresh_min_age:
                    if on_state is not None:
                        on_state("hit", 0.0)
                    return hit.value
            return self._shared(
                key,
                refresh_load or load,
                ttl_seconds=ttl_seconds,
                stale_seconds=stale_seconds,
                keepable=keepable,
                partial_window=partial_window,
                on_state=on_state,
            )
        now = self._clock()
        with self._lock:
            hit = self._entries.get(key)
        if hit is not None and now < hit.fresh_until:
            if on_state is not None:
                on_state("hit", 0.0)
            return hit.value
        if allow_stale and hit is not None and now < hit.servable_until:
            if on_state is not None:
                on_state("stale", 0.0)
            self._revalidate(
                key,
                load,
                ttl_seconds=ttl_seconds,
                stale_seconds=stale_seconds,
                keepable=keepable,
                partial_window=partial_window,
                bg_label=bg_label,
            )
            return hit.value
        return self._shared(
            key,
            load,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            keepable=keepable,
            partial_window=partial_window,
            on_state=on_state,
        )

    def peek(self, key: K, *, allow_stale: bool = True) -> V | None:
        with self._lock:
            hit = self._entries.get(key)
        if hit is None:
            return None
        deadline = hit.servable_until if allow_stale else hit.fresh_until
        return hit.value if self._clock() < deadline else None

    def keeper(
        self,
        key: K,
        *,
        ttl_seconds: float,
        stale_seconds: float,
        keepable: Callable[[V], bool],
    ) -> Callable[[V], None]:
        with self._lock:
            drops = self._drops_of(key)
        started = self._clock()
        return lambda value: self._keep(
            key,
            value,
            started=started,
            drops=drops,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            keepable=keepable,
        )

    def start_flight(
        self,
        key: K,
        *,
        ttl_seconds: float,
        stale_seconds: float,
        keepable: Callable[[V], bool],
    ) -> tuple[Future[V] | None, Callable[[V | None, BaseException | None], None] | None]:
        """Join an in-flight load for `key` if one exists, else register a new flight."""
        with self._lock:
            pending = self._running.get(key)
            if pending is not None:
                return pending, None
            drops = self._drops_of(key)
            fut: Future[V] = Future()
            self._running[key] = fut
        started = self._clock()
        done = False

        def finish(value: V | None, exc: BaseException | None = None) -> None:
            nonlocal done
            if done:
                return
            done = True
            try:
                if exc is not None:
                    if not fut.done():
                        fut.set_exception(exc)
                elif value is not None:
                    self._keep(
                        key,
                        value,
                        started=started,
                        drops=drops,
                        ttl_seconds=ttl_seconds,
                        stale_seconds=stale_seconds,
                        keepable=keepable,
                    )
                    if not fut.done():
                        fut.set_result(value)
                elif not fut.done():
                    fut.set_exception(RuntimeError("Stream ended without a result."))
            finally:
                with self._lock:
                    if self._running.get(key) is fut:
                        del self._running[key]

        return None, finish

    def evict(
        self,
        predicate: Callable[[K], bool],
        bump_drops: Callable[[], None],
    ) -> None:
        with self._lock:
            bump_drops()
            for key in [k for k in self._entries if predicate(k)]:
                del self._entries[key]
            for key in [k for k in self._running if predicate(k)]:
                del self._running[key]

    def _shared(
        self,
        key: K,
        load: Callable[[], V],
        *,
        ttl_seconds: float,
        stale_seconds: float,
        keepable: Callable[[V], bool],
        partial_window: Callable[[V], tuple[float, float]] | None = None,
        on_state: Callable[[str, float], None] | None,
    ) -> V:
        with self._lock:
            pending = self._running.get(key)
            mine = pending is None
            if pending is None:
                pending = self._running[key] = Future()
        if not mine:
            waited = time.monotonic()
            try:
                return pending.result()
            finally:
                if on_state is not None:
                    on_state("joined", (time.monotonic() - waited) * 1000)
        if on_state is not None:
            on_state("miss", 0.0)
        try:
            with self._lock:
                drops = self._drops_of(key)
            started = self._clock()
            value = load()
            self._keep(
                key,
                value,
                started=started,
                drops=drops,
                ttl_seconds=ttl_seconds,
                stale_seconds=stale_seconds,
                keepable=keepable,
                partial_window=partial_window,
            )
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        finally:
            with self._lock:
                # An invalidation may have placed a newer run under this key since.
                if self._running.get(key) is pending:
                    del self._running[key]
        pending.set_result(value)
        return value

    def _revalidate(
        self,
        key: K,
        load: Callable[[], V],
        *,
        ttl_seconds: float,
        stale_seconds: float,
        keepable: Callable[[V], bool],
        partial_window: Callable[[V], tuple[float, float]] | None = None,
        bg_label: str,
    ) -> None:
        with self._lock:
            if key in self._running:
                return
        context = contextvars.copy_context()

        def refresh() -> None:
            timing.stop_collecting()
            with own_extension_sets():
                self._shared(
                    key,
                    load,
                    ttl_seconds=ttl_seconds,
                    stale_seconds=stale_seconds,
                    keepable=keepable,
                    partial_window=partial_window,
                    on_state=None,
                )

        def work() -> None:
            try:
                context.run(refresh)
            except Exception:
                logger.exception("Refreshing %s failed", bg_label)

        self._start_background(work)

    def _keep(
        self,
        key: K,
        value: V,
        *,
        started: float,
        drops: int,
        ttl_seconds: float,
        stale_seconds: float,
        keepable: Callable[[V], bool],
        partial_window: Callable[[V], tuple[float, float]] | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            return
        if keepable(value):
            effective_ttl = ttl_seconds
            effective_stale = stale_seconds
            only_when_empty = False
        elif partial_window is not None and stale_seconds > 0:
            cooldown, partial_stale = partial_window(value)
            if cooldown <= 0:
                return
            effective_ttl = cooldown
            effective_stale = min(stale_seconds, max(0.0, partial_stale))
            only_when_empty = True
        else:
            return
        fresh_until = max(
            started + effective_ttl,
            self._clock() + min(effective_ttl, _FRESH_AFTER_LANDING_SECONDS),
        )
        with self._lock:
            if drops == self._drops_of(key):
                if only_when_empty:
                    existing = self._entries.get(key)
                    if (
                        existing is not None
                        and self._clock() < existing.servable_until
                        and keepable(existing.value)
                    ):
                        return
                self._entries[key] = _SlotEntry(
                    fresh_until=fresh_until,
                    servable_until=fresh_until + effective_stale,
                    value=value,
                    started=started,
                )
            self._forget_expired(key)

    def _forget_expired(self, kept: K) -> None:
        now = self._clock()
        for key in [
            k for k, entry in self._entries.items() if entry.servable_until <= now
        ]:
            del self._entries[key]
        person = self._person_of(kept)
        if person:
            _drop_oldest(
                self._entries,
                [k for k in self._entries if self._person_of(k) == person and k != kept],
                self._max_per_person - 1,
                lambda entry: entry.fresh_until,
            )
        _drop_oldest(
            self._entries,
            [k for k in self._entries if k != kept],
            self._max_entries - 1,
            lambda entry: entry.fresh_until,
        )


class HubCache:
    """Per-person cache for CLI reads, fleet snapshots, and eval summaries with scope cascades."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        start_background: Callable[[Callable[[], None]], None] = _start_thread,
        *,
        max_read_entries: int = READ_CACHE_MAX_ENTRIES,
        max_reads_per_person: int = READ_CACHE_MAX_PER_PERSON,
        max_fleet_entries: int = MAX_SNAPSHOT_ENTRIES,
        max_fleet_per_person: int = MAX_SNAPSHOTS_PER_PERSON,
        eval_ttl_seconds: float = EVAL_DEFAULT_TTL_SECONDS,
        max_eval_entries: int = MAX_EVAL_ENTRIES,
        max_eval_per_person: int = MAX_EVAL_PER_PERSON,
        fleet_disk_stores: Callable[[], Sequence[DiskJsonStore]] | None = None,
        refresh_min_age_seconds: float = REFRESH_MIN_AGE_SECONDS,
    ) -> None:
        self._clock = clock
        self._fleet_disk_stores = fleet_disk_stores
        self._refresh_min_age_seconds = max(0.0, float(refresh_min_age_seconds))
        # Per-person in-process cache for Cloud Trace and GCS trajectory reads.
        self.telemetry = TelemetryReadCache()
        # Cached local workspace scan invalidated automatically on fleet drops or sync_interval.
        self._workspace_lock = threading.Lock()
        self._workspace_cache: dict[tuple[Path, Path], tuple[float, Any, Any]] = {}
        self._workspace_inflight: dict[tuple[Path, Path], tuple[Any, Future[Any]]] = {}
        # Local filesystem sync state (configured for local hubs via `configure_local_sync`).
        self._local_sync_lock = threading.Lock()
        self._local_sync_target: tuple[Path, Path, float] | None = None
        self._hub_config_stamp: _StatToken = None
        self._adc_stamp: tuple[str | None, _StatToken] = (None, None)
        self._hub_agent_paths: tuple[str, ...] = ()
        self._recent_file_stamp: tuple[_StatToken, _StatToken] = (None, None)
        self._recent_paths: tuple[str, ...] = ()
        self._local_repos_stamp: tuple[Any, ...] = ()
        self._local_evals_stamp: tuple[Any, ...] = ()
        self._local_labels_stamp: tuple[Any, ...] = ()
        self._last_local_sync: float = float("-inf")
        self._sync_in_progress = False
        # Drop counters owned per store (read/written under that store's lock).
        self._read_global_drops: dict[tuple[str, ...], int] = {}
        self._read_person_drops: dict[tuple[str, tuple[str, ...]], int] = {}
        self._read_lifecycle_global_drops = 0
        self._read_lifecycle_person_drops: dict[str, int] = {}
        self._reads: _SlotStore[_ReadKey, CliResult] = _SlotStore(
            clock=clock,
            start_background=start_background,
            max_entries=max_read_entries,
            max_per_person=max_reads_per_person,
            person_of=lambda k: k[2],
            drops_of=self._read_drops_of,
        )

        self._fleet_global_drops = 0
        self._fleet_person_drops: dict[str, int] = {}
        self._fleet_lifecycle_global_drops = 0
        self._fleet_lifecycle_person_drops: dict[str, int] = {}
        self._fleet: _SlotStore[SnapshotKey, FleetSnapshot] = _SlotStore(
            clock=clock,
            start_background=start_background,
            max_entries=max_fleet_entries,
            max_per_person=max_fleet_per_person,
            person_of=lambda k: k.person,
            drops_of=self._fleet_drops_of,
        )

        self._signals_global_drops = 0
        self._signals_person_drops: dict[str, int] = {}
        self._signals: _SlotStore[_SignalsKey, dict[str, Any]] = _SlotStore(
            clock=clock,
            start_background=start_background,
            max_entries=64,
            max_per_person=8,
            person_of=lambda k: k[0],
            drops_of=self._signals_drops_of,
        )

        self._signal_sources_global_drops = 0
        self._signal_sources_person_drops: dict[str, int] = {}
        self._signal_sources: _SlotStore[_SignalSourceKey, Any] = _SlotStore(
            clock=clock,
            start_background=start_background,
            max_entries=256,
            max_per_person=64,
            person_of=lambda k: k[0],
            drops_of=self._signal_sources_drops_of,
        )

        self._serving_metrics_global_drops = 0
        self._serving_metrics_person_drops: dict[str, int] = {}
        self._serving_metrics: _SlotStore[_ServingMetricKey, Any] = _SlotStore(
            clock=clock,
            start_background=start_background,
            max_entries=512,
            max_per_person=256,
            person_of=lambda k: k[0],
            drops_of=self._serving_metrics_drops_of,
        )

        self._eval_ttl = eval_ttl_seconds
        self._max_eval_entries = max_eval_entries
        self._max_eval_per_person = max_eval_per_person
        self._eval_lock = threading.Lock()
        # key -> (expires_at, stamp, doc)
        self._eval_entries: dict[EvalSummaryKey, tuple[float, Any, dict[str, Any]]] = {}
        # key -> (stamp, future)
        self._eval_inflight: dict[EvalSummaryKey, tuple[Any, Future[_InflightEval]]] = {}
        self._eval_global_drops = 0
        self._eval_person_drops: dict[str, int] = {}

    @property
    def clock(self) -> Callable[[], float]:
        """Monotonic clock shared with callers that coordinate cache freshness windows."""
        return self._clock

    # ---------------------------------------------------------------- local fs sync

    def configure_local_sync(
        self,
        project_dir: Path,
        user_config_dir: Path,
        *,
        sync_interval: float = LOCAL_SYNC_INTERVAL_SECONDS,
        use_default_disk_stores: bool = True,
    ) -> None:
        """Enable local `hub.yaml` / `recent.json` / eval stat polling and disk cache clearing."""
        target = (project_dir, user_config_dir, sync_interval)
        with self._local_sync_lock:
            if self._local_sync_target == target:
                return
            hub_stamp = _stat_token(user_config_dir / HUB_CONFIG_FILE)
            adc_stamp = adc_file_stamp()
            hub_agents = _hub_yaml_agent_paths(user_config_dir)
            recent_stamp = _recent_file_stamps()
            recents = _tracked_recent_paths()
            repos_stamp, evals_stamp, labels_stamp = _local_repos_and_eval_stamps(
                project_dir, hub_agents, recents
            )
            self._local_sync_target = target
            self._hub_config_stamp = hub_stamp
            self._adc_stamp = adc_stamp
            self._hub_agent_paths = hub_agents
            self._recent_file_stamp = recent_stamp
            self._recent_paths = recents
            self._local_repos_stamp = repos_stamp
            self._local_evals_stamp = evals_stamp
            self._local_labels_stamp = labels_stamp
            self._last_local_sync = self._clock()
            if use_default_disk_stores and self._fleet_disk_stores is None:
                self._fleet_disk_stores = _default_local_disk_stores

    def sync_local(self) -> bool:
        """Invalidate cached fleet, session, and eval reads when local files changed on disk.

        Runs per-repo/eval directory scans at most once per `sync_interval` (1s) unless
        `hub.yaml` or `recent.json` changed, doing all disk I/O outside `_local_sync_lock`
        with non-blocking single-flight so concurrent requests never serialize on it.
        """
        target = self._local_sync_target
        if target is None:
            return False
        project_dir, user_config_dir, sync_interval = target
        hub_stamp = _stat_token(user_config_dir / HUB_CONFIG_FILE)
        adc_stamp = adc_file_stamp()
        recent_stamp = _recent_file_stamps()
        now = self._clock()
        with self._local_sync_lock:
            if self._local_sync_target != target:
                return False
            hub_changed = hub_stamp != self._hub_config_stamp
            adc_changed = adc_stamp != self._adc_stamp
            recent_changed = recent_stamp != self._recent_file_stamp
            due = (
                hub_changed
                or adc_changed
                or recent_changed
                or (now - self._last_local_sync >= sync_interval)
            )
            if not due or self._sync_in_progress:
                return False
            self._sync_in_progress = True
            prev_hub_agents = self._hub_agent_paths
            prev_recents = self._recent_paths

        try:
            hub_agents = (
                _hub_yaml_agent_paths(user_config_dir) if hub_changed else prev_hub_agents
            )
            recents = _tracked_recent_paths() if recent_changed else prev_recents
            repos_stamp, evals_stamp, labels_stamp = _local_repos_and_eval_stamps(
                project_dir, hub_agents, recents
            )
        except Exception:
            with self._local_sync_lock:
                self._sync_in_progress = False
            raise

        scopes: list[CacheScope] = []
        with self._local_sync_lock:
            try:
                if hub_stamp != self._hub_config_stamp:
                    self._hub_config_stamp = hub_stamp
                    self._hub_agent_paths = hub_agents
                    scopes.extend(HUB_CONFIG_SCOPES)
                if adc_stamp != self._adc_stamp:
                    self._adc_stamp = adc_stamp
                    for scope in HUB_CONFIG_SCOPES:
                        if scope not in scopes:
                            scopes.append(scope)
                if recent_stamp != self._recent_file_stamp:
                    self._recent_file_stamp = recent_stamp
                    self._recent_paths = recents
                if repos_stamp != self._local_repos_stamp:
                    self._local_repos_stamp = repos_stamp
                    if CacheScope.FLEET not in scopes:
                        scopes.append(CacheScope.FLEET)
                if evals_stamp != self._local_evals_stamp:
                    self._local_evals_stamp = evals_stamp
                    for scope in LOCAL_EVAL_SCOPES:
                        if scope not in scopes:
                            scopes.append(scope)
                if labels_stamp != self._local_labels_stamp:
                    self._local_labels_stamp = labels_stamp
                    if CacheScope.EVAL_LABELS not in scopes:
                        scopes.append(CacheScope.EVAL_LABELS)
                self._last_local_sync = self._clock()
            finally:
                self._sync_in_progress = False
        if not scopes:
            return False
        self.invalidate(*scopes)
        return True

    def cascade_refresh(self, args: Sequence[str]) -> None:
        """Invalidate dependent viewer scopes when a command runs with `?refresh=1`."""
        argv = tuple(args)
        for prefix, scopes in REFRESH_CASCADE:
            if argv[: len(prefix)] == prefix:
                self.invalidate(*scopes, mine=True)
                return

    # ---------------------------------------------------------------- reads

    def get_read(
        self,
        runner: CommandRunner,
        args: Sequence[str],
        plan: RunPlan,
        ttl_seconds: float,
        *,
        refresh: bool = False,
        stale_seconds: float = 0,
        refresh_args: Sequence[str] = (),
        variant: str = "",
        max_bytes: int = 0,
        skip_refresh_cascade: bool = False,
    ) -> CliResult:
        """Run `runner(args, plan)` or return its cached result under TTL/SWR/single-flight."""
        return self._get_read(
            args,
            plan,
            ttl_seconds,
            load=lambda: runner(args, plan),
            refresh_load=lambda: runner([*args, *refresh_args], plan),
            refresh=refresh,
            stale_seconds=stale_seconds,
            variant=variant,
            max_bytes=max_bytes,
            skip_refresh_cascade=skip_refresh_cascade,
        )

    def get_op_read(
        self,
        executor: HubExecutor,
        op: HubOperation,
        plan: RunPlan,
        ttl_seconds: float,
        *,
        refresh: bool = False,
        stale_seconds: float = 0,
        variant: str = "",
        max_bytes: int = 0,
        skip_refresh_cascade: bool = False,
    ) -> CliResult:
        """Run a typed `HubOperation` through `executor` under TTL/SWR/single-flight."""
        key_args = op.to_argv()
        return self._get_read(
            key_args,
            plan,
            ttl_seconds,
            load=lambda: executor.run_op(op, plan),
            refresh_load=lambda: executor.run_op(op.with_refresh(), plan),
            refresh=refresh,
            stale_seconds=stale_seconds,
            variant=variant,
            max_bytes=max_bytes,
            skip_refresh_cascade=skip_refresh_cascade,
        )

    def _get_read(
        self,
        args: Sequence[str],
        plan: RunPlan,
        ttl_seconds: float,
        *,
        load: Callable[[], CliResult],
        refresh_load: Callable[[], CliResult],
        refresh: bool = False,
        stale_seconds: float = 0,
        variant: str = "",
        max_bytes: int = 0,
        skip_refresh_cascade: bool = False,
    ) -> CliResult:
        self.sync_local()
        key = self._read_key(args, plan, variant)
        plain_args = key[0]
        if refresh and not skip_refresh_cascade:
            self.cascade_refresh(plain_args)
        canonical_fleet = _is_canonical_fleet_read(plain_args)
        seeds_snapshot = _is_snapshot_consumer(plain_args)

        def invoke(fn: Callable[[], CliResult], *, is_refresh: bool) -> CliResult:
            fleet_key = snapshot_key(cwd=plan.cwd) if canonical_fleet else None
            before_snap = (
                self.peek_fleet(fleet_key, allow_stale=False)
                if fleet_key is not None
                else None
            )
            keep_fleet = (
                self.fleet_keeper(
                    fleet_key,
                    freshness=Freshness("catalog", ttl_seconds, stale_seconds),
                )
                if fleet_key is not None
                else None
            )
            if seeds_snapshot:
                snap = self.peek_fleet(snapshot_key(cwd=plan.cwd), allow_stale=False)
                with seeding_fleet_snapshot(snap):
                    result = fn()
            else:
                result = fn()
            if (
                fleet_key is not None
                and keep_fleet is not None
                and result.returncode == 0
                and isinstance(result.payload, Mapping)
            ):
                after_snap = self.peek_fleet(fleet_key, allow_stale=False)
                if after_snap is None or (is_refresh and after_snap is before_snap):
                    keep_fleet(result.payload)
            return result

        refresh_min_age = (
            0.0
            if any(
                plain_args[: len(prefix)] == prefix
                for prefix in _IMMEDIATE_REFRESH_PREFIXES
            )
            else self._refresh_min_age_seconds
        )
        return self._reads.get(
            key,
            lambda: invoke(load, is_refresh=False),
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            refresh=refresh,
            refresh_min_age=refresh_min_age,
            refresh_load=lambda: invoke(refresh_load, is_refresh=True),
            keepable=lambda res: _read_keepable(res, max_bytes),
            partial_window=lambda res: _partial_read_window(res, max_bytes),
            on_state=_note_cache,
            bg_label=f"agents-cli {' '.join(plain_args)}",
        )

    def peek_read(
        self, args: Sequence[str], plan: RunPlan, variant: str = ""
    ) -> CliResult | None:
        """This person's kept result of a read (fresh or servable stale); never runs it."""
        self.sync_local()
        return self._reads.peek(self._read_key(args, plan, variant))

    def read_keeper(
        self,
        args: Sequence[str],
        plan: RunPlan,
        ttl_seconds: float,
        *,
        stale_seconds: float = 0,
        refresh: bool = False,
        variant: str = "",
        max_bytes: int = 0,
    ) -> Callable[[CliResult], None]:
        """Keep the result of a streamed read started now, unless invalidated before it lands."""
        self.sync_local()
        key = self._read_key(args, plan, variant)
        keep_read = self._reads.keeper(
            key,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            keepable=lambda res: _read_keepable(res, max_bytes),
        )
        if not _is_canonical_fleet_read(key[0]):
            return keep_read
        fleet_key = snapshot_key(cwd=plan.cwd)
        before_snap = self.peek_fleet(fleet_key, allow_stale=False)
        keep_fleet = self.fleet_keeper(
            fleet_key,
            freshness=Freshness("catalog", ttl_seconds, stale_seconds),
        )

        def record(result: CliResult) -> None:
            keep_read(result)
            if result.returncode == 0 and isinstance(result.payload, Mapping):
                after_snap = self.peek_fleet(fleet_key, allow_stale=False)
                if after_snap is None or (refresh and after_snap is before_snap):
                    keep_fleet(result.payload)

        return record

    def local_workspace(
        self,
        project_dir: Path,
        user_config_dir: Path,
        *,
        sync_interval: float = LOCAL_SYNC_INTERVAL_SECONDS,
    ) -> Any:
        """Scan `(project_dir, user_config_dir)` with single-flight, invalidated on fleet/sync drops."""
        self.sync_local()
        gen = self.fleet_generation()
        now = self._clock()
        key = (project_dir, user_config_dir)
        with self._local_sync_lock:
            target = self._local_sync_target
            sync_tracked = (
                target is not None
                and target[0] == project_dir
                and target[1] == user_config_dir
            )
            if sync_tracked:
                token: Any = (
                    gen,
                    self._hub_config_stamp,
                    self._recent_file_stamp,
                    self._local_repos_stamp,
                    _stat_token(project_dir),
                )
                effective_ttl = max(sync_interval, _LOCAL_WORKSPACE_TTL_SECONDS)
            else:
                token = gen
                effective_ttl = sync_interval

        flight: Future[Any] | None = None
        leader = False
        with self._workspace_lock:
            cached = self._workspace_cache.get(key)
            if (
                cached is not None
                and cached[1] == token
                and now - cached[0] < effective_ttl
            ):
                return cached[2]
            inflight = self._workspace_inflight.get(key)
            if inflight is not None and inflight[0] == token:
                flight = inflight[1]
            else:
                flight = Future()
                self._workspace_inflight[key] = (token, flight)
                leader = True

        if not leader:
            return flight.result()

        try:
            workspace = scan_local_workspace(project_dir, user_config_dir)
        except BaseException as exc:
            with self._workspace_lock:
                if self._workspace_inflight.get(key) == (token, flight):
                    del self._workspace_inflight[key]
            flight.set_exception(exc)
            raise

        with self._workspace_lock:
            if self._workspace_inflight.get(key) == (token, flight):
                del self._workspace_inflight[key]
            if self.fleet_generation() == gen:
                self._workspace_cache[key] = (self._clock(), token, workspace)
        flight.set_result(workspace)
        return workspace

    def fleet_generation(self) -> int:
        """Monotonic counter bumped whenever global fleet scope is invalidated."""
        with self._fleet._lock:
            return self._fleet_global_drops

    def start_read_flight(
        self,
        args: Sequence[str],
        plan: RunPlan,
        ttl_seconds: float,
        *,
        stale_seconds: float = 0,
        refresh: bool = False,
        variant: str = "",
        max_bytes: int = 0,
    ) -> tuple[
        Future[CliResult] | None,
        Callable[[CliResult | None, BaseException | None], None] | None,
    ]:
        """Single-flight coordination for streaming reads (`?stream=1`) against `_reads`."""
        self.sync_local()
        key = self._read_key(args, plan, variant)
        plain_args = key[0]
        if refresh:
            self.cascade_refresh(plain_args)
            keep = self.read_keeper(
                args,
                plan,
                ttl_seconds,
                stale_seconds=stale_seconds,
                refresh=True,
                variant=variant,
                max_bytes=max_bytes,
            )
            return None, lambda result, _exc: keep(result) if result is not None else None
        canonical_fleet = _is_canonical_fleet_read(plain_args)
        fleet_key = snapshot_key(cwd=plan.cwd) if canonical_fleet else None
        keep_fleet = (
            self.fleet_keeper(
                fleet_key,
                freshness=Freshness("catalog", ttl_seconds, stale_seconds),
            )
            if fleet_key is not None
            else None
        )
        pending, raw_finish = self._reads.start_flight(
            key,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            keepable=lambda r: _read_keepable(r, max_bytes),
        )
        if pending is not None or raw_finish is None:
            return pending, None

        def finish(result: CliResult | None, exc: BaseException | None = None) -> None:
            if (
                exc is None
                and result is not None
                and fleet_key is not None
                and keep_fleet is not None
                and result.returncode == 0
                and isinstance(result.payload, Mapping)
                and self.peek_fleet(fleet_key, allow_stale=False) is None
            ):
                keep_fleet(result.payload)
            raw_finish(result, exc)

        return None, finish

    def start_fleet_flight(
        self,
        key: SnapshotKey,
        *,
        freshness: Freshness | None = None,
    ) -> tuple[
        Future[FleetSnapshot] | None,
        Callable[[FleetSnapshot | None, BaseException | None], None] | None,
    ]:
        """Single-flight coordination for streaming `InProcessFleet._listing` against `_fleet`."""
        policy = freshness or freshness_for(key)
        return self._fleet.start_flight(
            key,
            ttl_seconds=policy.ttl_seconds,
            stale_seconds=policy.stale_seconds,
            keepable=lambda snap: not has_unread(snap.listing),
        )

    # ---------------------------------------------------------------- fleet snapshots

    def get_fleet(
        self,
        key: SnapshotKey,
        loader: Callable[[], Mapping[str, Any]],
        *,
        freshness: Freshness | None = None,
        refresh: bool = False,
        allow_stale: bool = True,
    ) -> FleetSnapshot:
        """Return a fresh or SWR `FleetSnapshot` for `key`, coalescing concurrent misses."""
        policy = freshness or freshness_for(key)

        def build() -> FleetSnapshot:
            started = self._clock()
            return FleetSnapshot(
                loader(),
                include_extensions=key.include_extensions,
                started_at=started,
            )

        return self._fleet.get(
            key,
            build,
            ttl_seconds=policy.ttl_seconds,
            stale_seconds=policy.stale_seconds,
            refresh=refresh,
            keepable=lambda snap: not has_unread(snap.listing),
            bg_label="fleet snapshot",
            allow_stale=allow_stale,
        )

    def peek_fleet(
        self, key: SnapshotKey, *, allow_stale: bool = True
    ) -> FleetSnapshot | None:
        """Return this person's kept `FleetSnapshot` (fresh, or servable stale when allowed), never loading."""
        return self._fleet.peek(key, allow_stale=allow_stale)

    def peek_local_fleet_doc(
        self, cwd: Path, *, projects: Sequence[str] = ()
    ) -> Mapping[str, Any] | None:
        """Return any kept `agents-list/v1` doc for `cwd` (full or core-only), never loading."""
        project_sets: tuple[Sequence[str] | None, ...] = (
            (projects, ()) if projects else ((),)
        )
        for proj_scope in project_sets:
            for include_extensions in (True, False):
                snap = self.peek_fleet(
                    snapshot_key(
                        cwd=cwd,
                        projects=proj_scope,
                        include_extensions=include_extensions,
                    ),
                    allow_stale=True,
                )
                if snap is not None:
                    return snap.listing
        return None

    def fleet_keeper(
        self,
        key: SnapshotKey,
        *,
        freshness: Freshness | None = None,
    ) -> Callable[[Mapping[str, Any]], FleetSnapshot]:
        """Keep a fleet listing started now (streamed or child-run) unless invalidated in between."""
        policy = freshness or freshness_for(key)
        started = self._clock()
        keep = self._fleet.keeper(
            key,
            ttl_seconds=policy.ttl_seconds,
            stale_seconds=policy.stale_seconds,
            keepable=lambda snap: not has_unread(snap.listing),
        )

        def record(doc: Mapping[str, Any]) -> FleetSnapshot:
            snapshot = FleetSnapshot(
                doc,
                include_extensions=key.include_extensions,
                started_at=started,
            )
            keep(snapshot)
            return snapshot

        return record

    # ---------------------------------------------------------------- signals feed

    def get_signals_feed(
        self,
        *,
        view: str = "all",
        cwd: Path,
        project: str | None,
        catalog_project: str | None,
        loader: Callable[[], dict[str, Any]],
        freshness: Freshness,
        refresh: bool = False,
        allow_stale: bool = True,
    ) -> dict[str, Any]:
        """Cache an unfiltered `signals/v1` feed keyed by `view` (with SWR)."""
        key: _SignalsKey = (_current_email(), view, cwd, project, catalog_project)
        return self._signals.get(
            key,
            loader,
            ttl_seconds=freshness.ttl_seconds,
            stale_seconds=freshness.stale_seconds,
            refresh=refresh,
            keepable=lambda doc: not has_unread(doc),
            bg_label="signals feed",
            allow_stale=allow_stale,
        )

    def peek_signals_feed(
        self,
        *,
        view: str = "all",
        cwd: Path,
        project: str | None,
        catalog_project: str | None,
        allow_stale: bool = False,
    ) -> dict[str, Any] | None:
        """Return this person's kept `signals/v1` feed for `view` when usable, never loading."""
        key: _SignalsKey = (_current_email(), view, cwd, project, catalog_project)
        return self._signals.peek(key, allow_stale=allow_stale)

    def get_signal_source(
        self,
        *,
        source_id: str,
        cwd: Path,
        project: str | None,
        catalog_project: str | None,
        agents: tuple[str, ...],
        loader: Callable[[], Any],
        ttl_seconds: float,
        stale_seconds: float,
        refresh: bool = False,
        allow_stale: bool = True,
    ) -> Any:
        """Cache one signal source's polled records and status with per-person SWR."""
        key: _SignalSourceKey = (
            _current_email(),
            source_id,
            cwd,
            project,
            catalog_project,
            agents,
        )
        return self._signal_sources.get(
            key,
            loader,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            refresh=refresh,
            keepable=lambda res: res.status == "ready" and not res.unread,
            bg_label=f"signal source {source_id}",
            allow_stale=allow_stale,
        )

    # ---------------------------------------------------------------- serving metrics

    def get_serving_reading(
        self,
        range_id: str,
        dep_key: tuple[Any, ...],
        loader: Callable[[], Any],
        *,
        ttl_seconds: float = 60.0,
        stale_seconds: float = 600.0,
    ) -> Any:
        """Cache one serving deployment's remote reading across local-run invalidations."""
        key: _ServingMetricKey = (_current_email(), range_id, dep_key)
        return self._serving_metrics.get(
            key,
            loader,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            refresh=False,
            keepable=_serving_reading_keepable,
            bg_label="serving metric",
            allow_stale=True,
        )

    # ---------------------------------------------------------------- eval summaries

    def summarize_evals(
        self,
        agents: Sequence[str],
        *,
        loader: SummaryLoader,
        project: str | None = None,
        catalog_project: str | None = None,
        cwd: Path | None = None,
        user_config_dir: Path | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Return `eval-runs-summary/v1` for `agents`, sharing mtime-validated per-agent reads."""
        started = time.monotonic()
        names = list(dict.fromkeys(agents))
        if not names:
            return {"schema": EVAL_RUNS_SUMMARY_SCHEMA, "agents": [], "errors": []}

        person = _current_email()
        resolved: dict[str, tuple[EvalSummaryKey, Any]] = {}
        # Scan the local workspace once per request instead of once per agent.
        with sharing_reads():
            for agent in names:
                repo_root, _, _ = resolve_local_eval_repo(
                    agent=agent,
                    repo_path=None,
                    cwd=cwd,
                    user_config_dir=user_config_dir,
                    notes=[],
                )
                key = EvalSummaryKey(
                    person=person,
                    agent=agent,
                    project=project,
                    catalog_project=catalog_project,
                    repo_root=repo_root,
                )
                resolved[agent] = (key, local_eval_stamp(repo_root))

        hits: dict[str, dict[str, Any]] = {}
        joined: dict[str, Future[_InflightEval]] = {}
        mine: list[tuple[str, EvalSummaryKey, Any, Future[_InflightEval]]] = []
        with self._eval_lock:
            drops = self._eval_drops_for(person)
            now = self._clock()
            for agent in names:
                key, stamp = resolved[agent]
                if not refresh:
                    entry = self._eval_entries.get(key)
                    if entry is not None and now < entry[0] and entry[1] == stamp:
                        hits[agent] = dict(entry[2])
                        continue
                    pending = self._eval_inflight.get(key)
                    if pending is not None and pending[0] == stamp:
                        joined[agent] = pending[1]
                        continue
                fut: Future[_InflightEval] = Future()
                self._eval_inflight[key] = (stamp, fut)
                mine.append((agent, key, stamp, fut))

        docs_by_agent: dict[str, dict[str, Any]] = dict(hits)
        errors_by_agent: dict[str, dict[str, Any]] = {}
        unread: list[Any] = []
        first_exc: click.ClickException | None = None

        if mine:
            mine_names = [agent for agent, _, _, _ in mine]
            try:
                loaded = loader(mine_names)
            except BaseException as exc:
                for _, _, _, fut in mine:
                    if not fut.done():
                        fut.set_exception(exc)
                if isinstance(exc, click.ClickException) and (hits or joined):
                    first_exc = exc
                    for agent in mine_names:
                        errors_by_agent[agent] = {"agent": agent, "message": exc.message}
                else:
                    raise
            else:
                loaded_unread = list(loaded.get("unread") or [])
                unread.extend(u for u in loaded_unread if u not in unread)
                keepable = not has_unread(loaded) and self._eval_ttl > 0
                returned_docs = {
                    str(d["agent"]): dict(d)
                    for d in loaded.get("agents", [])
                    if isinstance(d, Mapping) and isinstance(d.get("agent"), str)
                }
                returned_errs = {
                    str(e["agent"]): dict(e)
                    for e in loaded.get("errors", [])
                    if isinstance(e, Mapping) and isinstance(e.get("agent"), str)
                }
                expires_at = self._clock() + self._eval_ttl
                with self._eval_lock:
                    can_store = keepable and drops == self._eval_drops_for(person)
                    stored_keys: list[EvalSummaryKey] = []
                    for agent, key, stamp, fut in mine:
                        if agent in returned_docs:
                            doc = returned_docs[agent]
                            docs_by_agent[agent] = dict(doc)
                            if can_store:
                                self._eval_entries[key] = (expires_at, stamp, doc)
                                stored_keys.append(key)
                            fut.set_result(("doc", doc, loaded_unread))
                        elif agent in returned_errs:
                            err = returned_errs[agent]
                            errors_by_agent[agent] = dict(err)
                            fut.set_result(("error", err, loaded_unread))
                        else:
                            fut.set_result(("absent", {}, loaded_unread))
                    if stored_keys:
                        self._trim_evals_locked(person, set(stored_keys))
            finally:
                with self._eval_lock:
                    for _, key, _, fut in mine:
                        cur = self._eval_inflight.get(key)
                        if cur is not None and cur[1] is fut:
                            del self._eval_inflight[key]

        for agent, fut in joined.items():
            try:
                kind, payload, joined_unread = fut.result()
            except click.ClickException as exc:
                first_exc = first_exc or exc
                errors_by_agent[agent] = {"agent": agent, "message": exc.message}
                continue
            unread.extend(u for u in joined_unread if u not in unread)
            if kind == "doc":
                docs_by_agent[agent] = dict(payload)
            elif kind == "error":
                errors_by_agent[agent] = dict(payload)

        elapsed_ms = (time.monotonic() - started) * 1000
        if mine:
            timing.record_entry("evals", "snapshot-miss", elapsed_ms)
        elif joined:
            timing.record_entry("evals", "snapshot-joined", elapsed_ms)
        else:
            timing.record_entry("evals", "snapshot-hit", elapsed_ms)

        if not docs_by_agent and first_exc is not None:
            raise first_exc

        result: dict[str, Any] = {
            "schema": EVAL_RUNS_SUMMARY_SCHEMA,
            "agents": [docs_by_agent[a] for a in names if a in docs_by_agent],
            "errors": [errors_by_agent[a] for a in names if a in errors_by_agent],
        }
        if unread:
            result["unread"] = unread
        return result

    # ---------------------------------------------------------------- invalidation

    def invalidate(self, *scopes: CacheScope, mine: bool = False) -> None:
        """Forget kept and in-flight entries for `scopes` and their `SCOPE_CASCADE` dependents.

        With `mine`, only the current person's entries are dropped. Clears the
        underlying eval and fleet stores before the read cache so a concurrent
        caller missing the read cache cannot observe stale snapshots.
        """
        if not scopes:
            return
        plan = expand_scopes(scopes)
        prefixes = tuple(scope.value for scope in plan.scopes)
        email = _current_email()

        if plan.eval_snapshots:
            with self._eval_lock:
                if mine:
                    self._eval_person_drops[email] = (
                        self._eval_person_drops.get(email, 0) + 1
                    )
                else:
                    self._eval_global_drops += 1
                for key in [
                    k for k in self._eval_entries if not mine or k.person == email
                ]:
                    del self._eval_entries[key]
                for key in [
                    k for k in self._eval_inflight if not mine or k.person == email
                ]:
                    del self._eval_inflight[key]

        if CacheScope.FLEET_METRICS in plan.scopes or CacheScope.FLEET in plan.scopes:
            self.telemetry.invalidate(person=email if mine else None)

            def bump_serving_metrics() -> None:
                if mine:
                    self._serving_metrics_person_drops[email] = (
                        self._serving_metrics_person_drops.get(email, 0) + 1
                    )
                else:
                    self._serving_metrics_global_drops += 1

            self._serving_metrics.evict(
                lambda k: not mine or k[0] == email,
                bump_serving_metrics,
            )

        if CacheScope.LOCAL_TRACES in plan.scopes:
            # Drop cached fleet-metrics summaries so local-session turns re-read fresh
            # while remote `_serving_metrics` stay warm (local `deployments traces` is UNCACHED).
            fm_prefix = CacheScope.FLEET_METRICS.value

            def is_local_trace_read(k: _ReadKey) -> bool:
                if mine and k[2] != email:
                    return False
                return k[0][: len(fm_prefix)] == fm_prefix

            def bump_local_traces() -> None:
                if mine:
                    self._read_person_drops[email, fm_prefix] = (
                        self._read_person_drops.get((email, fm_prefix), 0) + 1
                    )
                else:
                    self._read_global_drops[fm_prefix] = (
                        self._read_global_drops.get(fm_prefix, 0) + 1
                    )

            self._reads.evict(is_local_trace_read, bump_local_traces)

        if CacheScope.SIGNALS in plan.scopes:

            def bump_signals() -> None:
                if mine:
                    self._signals_person_drops[email] = (
                        self._signals_person_drops.get(email, 0) + 1
                    )
                else:
                    self._signals_global_drops += 1

            self._signals.evict(
                lambda k: not mine or k[0] == email,
                bump_signals,
            )

        if plan.signal_sources:

            def bump_signal_sources() -> None:
                if mine:
                    self._signal_sources_person_drops[email] = (
                        self._signal_sources_person_drops.get(email, 0) + 1
                    )
                else:
                    self._signal_sources_global_drops += 1

            self._signal_sources.evict(
                lambda k: not mine or k[0] == email,
                bump_signal_sources,
            )

        if plan.fleet_snapshots:
            self._clear_fleet_disk_stores()

            def bump_fleet_all() -> None:
                if mine:
                    self._fleet_person_drops[email] = (
                        self._fleet_person_drops.get(email, 0) + 1
                    )
                else:
                    self._fleet_global_drops += 1

            self._fleet.evict(
                lambda k: not mine or k.person == email,
                bump_fleet_all,
            )
        elif plan.fleet_lifecycle:

            def bump_fleet_lifecycle() -> None:
                if mine:
                    self._fleet_lifecycle_person_drops[email] = (
                        self._fleet_lifecycle_person_drops.get(email, 0) + 1
                    )
                else:
                    self._fleet_lifecycle_global_drops += 1

            self._fleet.evict(
                lambda k: k.with_lifecycle and (not mine or k.person == email),
                bump_fleet_lifecycle,
            )

        def bump_read_drops() -> None:
            if mine:
                for p in prefixes:
                    key = (email, p)
                    self._read_person_drops[key] = self._read_person_drops.get(key, 0) + 1
                if plan.fleet_lifecycle:
                    self._read_lifecycle_person_drops[email] = (
                        self._read_lifecycle_person_drops.get(email, 0) + 1
                    )
            else:
                for p in prefixes:
                    self._read_global_drops[p] = self._read_global_drops.get(p, 0) + 1
                if plan.fleet_lifecycle:
                    self._read_lifecycle_global_drops += 1

        self._reads.evict(
            lambda k: (
                (not mine or k[2] == email)
                and (
                    any(k[0][: len(p)] == p for p in prefixes)
                    or (plan.fleet_lifecycle and _is_lifecycle_fleet_read(k[0]))
                )
            ),
            bump_read_drops,
        )

    # ---------------------------------------------------------------- internals

    def _clear_fleet_disk_stores(self) -> None:
        if self._fleet_disk_stores is None:
            return
        for store in self._fleet_disk_stores():
            store.clear()

    @staticmethod
    def _read_key(args: Sequence[str], plan: RunPlan, variant: str) -> _ReadKey:
        return (tuple(args), plan, _current_email(), variant)

    def _read_drops_of(self, key: _ReadKey) -> int:
        argv, _, person, _ = key
        total = sum(n for p, n in self._read_global_drops.items() if argv[: len(p)] == p)
        total += sum(
            n
            for (who, p), n in self._read_person_drops.items()
            if who == person and argv[: len(p)] == p
        )
        if _is_lifecycle_fleet_read(argv):
            total += (
                self._read_lifecycle_global_drops
                + self._read_lifecycle_person_drops.get(person, 0)
            )
        return total

    def _fleet_drops_of(self, key: SnapshotKey) -> int:
        total = self._fleet_global_drops + self._fleet_person_drops.get(key.person, 0)
        if key.with_lifecycle:
            total += (
                self._fleet_lifecycle_global_drops
                + self._fleet_lifecycle_person_drops.get(key.person, 0)
            )
        return total

    def _signals_drops_of(self, key: _SignalsKey) -> int:
        return self._signals_global_drops + self._signals_person_drops.get(key[0], 0)

    def _signal_sources_drops_of(self, key: _SignalSourceKey) -> int:
        return self._signal_sources_global_drops + (
            self._signal_sources_person_drops.get(key[0], 0)
        )

    def _serving_metrics_drops_of(self, key: _ServingMetricKey) -> int:
        return self._serving_metrics_global_drops + (
            self._serving_metrics_person_drops.get(key[0], 0)
        )

    def _eval_drops_for(self, person: str) -> int:
        return self._eval_global_drops + self._eval_person_drops.get(person, 0)

    def _trim_evals_locked(self, person: str, kept: set[EvalSummaryKey]) -> None:
        now = self._clock()
        for key in [k for k, (exp, _, _) in self._eval_entries.items() if now >= exp]:
            if key not in kept:
                del self._eval_entries[key]
        if person:
            _drop_oldest(
                self._eval_entries,
                [k for k in self._eval_entries if k.person == person and k not in kept],
                self._max_eval_per_person - len(kept),
                lambda entry: entry[0],
            )
        _drop_oldest(
            self._eval_entries,
            [k for k in self._eval_entries if k not in kept],
            self._max_eval_entries - len(kept),
            lambda entry: entry[0],
        )


def _serving_reading_keepable(reading: Any) -> bool:
    if getattr(reading, "unread", ()):
        return False
    turns = getattr(reading, "turns", None)
    return getattr(turns, "stale_age_seconds", None) is None


def _has_stale_fleet_metrics(payload: Any) -> bool:
    return (
        isinstance(payload, Mapping)
        and payload.get("schema") == "fleet-metrics/v1"
        and payload.get("stale") is True
    )


_TRANSIENT_QUOTA_COOLDOWN_SECONDS = 30.0
_TRANSIENT_QUOTA_STALE_SECONDS = 300.0


def _read_keepable(result: CliResult, max_bytes: int) -> bool:
    return (
        result.returncode == 0
        and not has_unread(result.payload)
        and not _has_stale_fleet_metrics(result.payload)
        and not (max_bytes and result.size > max_bytes)
    )


def _partial_read_window(result: CliResult, max_bytes: int) -> tuple[float, float]:
    """Short cooldown TTL plus bounded SWR for Cloud Trace budget-degraded `fleet-metrics/v1`."""
    if result.returncode != 0 or (max_bytes and result.size > max_bytes):
        return (0.0, 0.0)
    payload = result.payload
    if not isinstance(payload, Mapping) or payload.get("schema") != "fleet-metrics/v1":
        return (0.0, 0.0)
    unread = payload.get("unread")
    if unread is not None and not isinstance(unread, list):
        return (0.0, 0.0)
    unread_list = unread or []
    is_stale = _has_stale_fleet_metrics(payload)
    if not unread_list and not is_stale:
        return (0.0, 0.0)
    if unread_list and not all(
        isinstance(entry, Mapping)
        and entry.get("source") == "cloud_trace"
        and "budget" in str(entry.get("reason") or "").lower()
        for entry in unread_list
    ):
        return (0.0, 0.0)
    return (_TRANSIENT_QUOTA_COOLDOWN_SECONDS, _TRANSIENT_QUOTA_STALE_SECONDS)
