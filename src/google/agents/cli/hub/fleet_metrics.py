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

"""Fleet metrics (`fleet-metrics/v1`): one read for N agents, rolled up by kind.

Every number has one dictionary entry (`DICTIONARY`) whose kind says how it
rolls up across agents: counts and flows sum, ratios are the sum of numerators
over the sum of denominators, percentiles come from one merged distribution,
and stocks are point-in-time. Each value carries its basis (what measured it,
with attribution caveats) and each fleet value its coverage (agents measured
out of agents in scope), so a card never shows a bare number.

Reads go through `Readers` so the rollups are tested without a network. The
command (`agents-cli hub fleet-metrics`) and route 26 (`GET /api/v1/fleet/metrics`)
both build the document here.
"""

from __future__ import annotations

import contextvars
import datetime
import hashlib
import math
import os
import shutil
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

import click

from google.agents.cli._credentials import (
    ACCESS_EMAIL_ENV,
    ACCESS_TOKEN_ENV,
    NotSignedInError,
    current_person,
)
from google.agents.cli._environments import (
    ENV_TIERS,
    default_tier,
    parse_order,
)
from google.agents.cli._gcp_client import GcpClient, GcpHttpError
from google.agents.cli._json_output import CommandError, ErrorCode
from google.agents.cli._trajectory_source import (
    InvalidTrajectorySourceError,
    parse_trajectory_source,
)
from google.agents.cli.deployments._cloud_monitoring import (
    METRICS_RANGES,
    MetricsWindow,
    RequestRollup,
    read_fleet_request_rollups,
    read_request_rollup,
    resolve_metrics_window,
)
from google.agents.cli.deployments._gcp import (
    ExtensionDeployment,
    ResolvedDeployment,
    resolve_deployment,
    resource_key,
)
from google.agents.cli.deployments._latency_histogram import (
    LatencyHistogram,
    LatencySample,
    histogram_from_dict,
    merge_histograms,
    percentile,
    rollup_p95,
    sample_from_bucket,
)
from google.agents.cli.deployments.pricing import (
    SNAPSHOT_FALLBACK_CAVEAT,
    format_unpriced_models_caveat,
    normalize_model_name,
)
from google.agents.cli.extension import _paths as _ext_paths
from google.agents.cli.extension._hook_dispatch import HOST_ENV
from google.agents.cli.hub.fleet_snapshot import FleetSnapshot
from google.agents.cli.hub.live_cache import (
    FLEET_TURNS_CACHE_DIR_ENV,
    DiskJsonStore,
)
from google.agents.cli.hub.row_state import (
    is_deployed_row,
    is_serving_row,
    is_unlisted_row,
)
from google.agents.cli.hub.unread import unread_of

FLEET_METRICS_SCHEMA = "fleet-metrics/v1"
DEFAULT_RANGE = "7d"
RANGES: tuple[str, ...] = tuple(METRICS_RANGES)
# Keeps the request line well under proxy limits; the UI sends larger fleets in parts.
MAX_AGENTS = 200
# Matches UI's LOCAL_READ_CAP so local-only turn reads stay bounded.
MAX_LOCAL_AGENTS = 48
CLOUD_MONITORING_SOURCE = "cloud_monitoring"
CLOUD_TRACE_SOURCE = "cloud_trace"
CATALOG_SOURCE = "catalog"
EVAL_SOURCE = "eval"
_MAX_PARALLEL = 16
# Local-only disk scans run in their own small pool so they never starve GCP reads.
_MAX_LOCAL_PARALLEL = 4
_DAY_SECONDS = 86_400
_TRACE_SOURCE_LABELS = {
    "cloud_trace": "Cloud Trace",
    "bigquery": "BigQuery",
    "gcs": "Cloud Storage",
    "local": "Local sessions",
}

MetricKind = Literal["count", "ratio", "percentile", "flow", "stock"]
BasisKind = Literal["measured", "estimated", "reported", "unmeasured"]

SHARED_SERVICE_CAVEAT = (
    "Cloud Run and Agent Runtime count requests per service, so agents that share "
    "a service share its numbers; the fleet counts each service once."
)
STREAMING_CAVEAT = (
    "A streamed response is one request for its whole stream, so its latency is "
    "the stream's duration."
)
TRACE_CAP_CAVEAT = (
    "Trace reads stop at each agent's newest runs, so turns earlier in the window "
    "are missing; the prior window is not compared."
)


@dataclass(frozen=True)
class MetricDef:
    """One metric dictionary entry."""

    id: str
    label: str
    unit: str
    kind: MetricKind
    source_id: str | None
    caveats: tuple[str, ...] = ()


ACTIVE_DEPLOYMENTS = MetricDef(
    "active_deployments", "Active deployments", "agents", "stock", None
)
REQUESTS = MetricDef(
    "requests",
    "Requests",
    "count",
    "count",
    CLOUD_MONITORING_SOURCE,
    (SHARED_SERVICE_CAVEAT,),
)
ERROR_RATE = MetricDef(
    "error_rate",
    "Error rate",
    "ratio",
    "ratio",
    CLOUD_MONITORING_SOURCE,
    (SHARED_SERVICE_CAVEAT,),
)
LATENCY_P95 = MetricDef(
    "latency_p95",
    "Request p95 latency",
    "ms",
    "percentile",
    CLOUD_MONITORING_SOURCE,
    (SHARED_SERVICE_CAVEAT, STREAMING_CAVEAT),
)
TURNS = MetricDef("turns", "Turns", "count", "count", CLOUD_TRACE_SOURCE)
TURN_ERROR_RATE = MetricDef(
    "turn_error_rate", "Turn error rate", "ratio", "ratio", CLOUD_TRACE_SOURCE
)
# An agent's latency is its turn latency (a user message to the agent's reply),
# as LLM observability tools define it; request latency is the infrastructure view.
TURN_LATENCY_P95 = MetricDef(
    "turn_latency_p95", "p95 latency", "ms", "percentile", CLOUD_TRACE_SOURCE
)
TOKENS = MetricDef("tokens", "Tokens", "tokens", "flow", CLOUD_TRACE_SOURCE)
SPEND = MetricDef("spend", "Estimated spend", "usd", "flow", CLOUD_TRACE_SOURCE)
SPEND_MTD = MetricDef("spend_mtd", "Month to date", "usd", "stock", CLOUD_TRACE_SOURCE)
EVAL_COVERAGE = MetricDef("eval_coverage", "Eval coverage", "ratio", "ratio", None)

_REQUEST_METRICS = (REQUESTS, ERROR_RATE, LATENCY_P95)
_TURN_METRICS = (TURNS, TURN_ERROR_RATE, TURN_LATENCY_P95, TOKENS, SPEND)


@dataclass(frozen=True, order=True)
class Deployment:
    """One serving deployment in scope: an agent in one environment."""

    agent: str
    env: str
    target: str
    resource: str | None = None
    tier: str | None = field(default=None, compare=False)
    has_tier: bool = field(default=False, compare=False)
    order: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class FleetScope:
    """What a fleet read covers, from the `agents-list/v1` rows."""

    listed_agents: tuple[str, ...]
    serving: tuple[Deployment, ...]
    local_only: tuple[Deployment, ...] = ()


@dataclass(frozen=True)
class TurnBucket:
    """One step of a deployment's turn series in the current window."""

    start_epoch: int
    turns: int
    errors: int
    latency: LatencyHistogram | None
    tokens: int | None
    p95_ms: float | None = None
    cost_usd: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None


@dataclass(frozen=True)
class TurnReading:
    """A deployment's turns in the window and the prior one, from its trace source."""

    source: str
    complete: bool
    turns: int
    errors: int
    latency: LatencyHistogram | None
    tokens: int | None
    # None when the read stopped at its cap: an undercounted prior window is no trend.
    previous_turns: int | None
    previous_errors: int | None
    previous_latency: LatencyHistogram | None
    previous_tokens: int | None
    # The current window step by step (`agent_series_seconds`), for per-agent series.
    series: tuple[TurnBucket, ...] = ()
    # Rolled-up p95 via `rollup_p95`: exact bucket p95_ms when one active bucket covers the window, else merged histogram.
    p95_ms: float | None = None
    previous_p95_ms: float | None = None
    cost_usd: float | None = None
    previous_cost_usd: float | None = None
    cost_source: str | None = None
    cost_fallback: bool = False
    priced_turns: int = 0
    unpriced_turns: int = 0
    cost_by_model: tuple[tuple[str, float], ...] = ()
    unpriced_models: tuple[str, ...] = ()
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    tokens_by_model: tuple[tuple[str, int], ...] = ()
    # Present when this reading was stale-filled from a recent good read after a transient failure.
    stale_age_seconds: int | None = None
    stale_reason: str | None = None

    @property
    def has_latency(self) -> bool:
        if (
            self.p95_ms is not None
            or self.previous_p95_ms is not None
            or (self.latency is not None and self.latency.total > 0)
            or (self.previous_latency is not None and self.previous_latency.total > 0)
        ):
            return True
        return self.turns == 0 and (self.previous_turns or 0) == 0


@dataclass(frozen=True)
class Unread:
    source: str
    label: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return unread_of(self.source, self.label, None, self.reason, include_fleet=False)


@dataclass(frozen=True)
class EvalCoverageReading:
    """Per-agent and per-deployment passing eval coverage for `fleet-metrics/v1`."""

    per_agent: Mapping[str, bool | None]
    per_deployment: Mapping[tuple[str, str], bool | None]
    window_days: int
    unread: tuple[Unread, ...] = ()


@dataclass(frozen=True)
class DeploymentReading:
    """What one deployment's reads returned; None fields were not measured."""

    deployment: Deployment
    # Project-number-insensitive service key, so a shared service counts once.
    service: str | None = None
    requests: RequestRollup | None = None
    requests_note: str | None = None
    turns: TurnReading | None = None
    turns_note: str | None = None
    turns_transient_failure: bool = False
    turns_auth_error: bool = False
    mtd_turns: TurnReading | None = None
    mtd_turns_note: str | None = None
    unread: tuple[Unread, ...] = ()
    # Internal metadata used by Phase 2 MTD reads after Phase 1 range reads finish.
    cache_resource: str | None = None
    turns_source: str = CLOUD_TRACE_SOURCE


STALE_TURN_MAX_AGE_SECONDS = 1800
MTD_FRESH_MAX_AGE_SECONDS = 600
REMOTE_TURN_CACHE_MAX_ENTRIES_PER_PERSON = 256
REMOTE_TURN_CACHE_MAX_PERSONS = 64


def _remote_person_key() -> str | None:
    """Normalized email of the signed-in team-instance person, or None (fail closed)."""
    person = current_person()
    if person is not None:
        token = person.token.strip() if isinstance(person.token, str) else ""
        email = person.email.strip().lower()
        return email if token and email else None
    token = (os.environ.get(ACCESS_TOKEN_ENV) or "").strip()
    email = (os.environ.get(ACCESS_EMAIL_ENV) or "").strip().lower()
    return email if token and email else None


def _is_permission_or_auth_error(exc: BaseException) -> bool:
    """True when `exc` signals revoked/missing auth or permission (never stale-fill)."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, GcpHttpError) and current.status_code in (401, 403):
            return True
        if isinstance(current, CommandError) and current.code in (
            ErrorCode.NOT_SIGNED_IN,
            ErrorCode.FORBIDDEN,
        ):
            return True
        if isinstance(current, NotSignedInError):
            return True
        current = current.__cause__
    return False


def _dir_recency_ns(directory: Path) -> int:
    """Newest mtime_ns among `directory` and its direct children (Windows-safe)."""
    try:
        newest = directory.stat().st_mtime_ns
    except OSError:
        return 0
    try:
        for child in directory.iterdir():
            try:
                child_mtime = child.stat().st_mtime_ns
            except OSError:
                continue
            if child_mtime > newest:
                newest = child_mtime
    except OSError:
        pass
    return newest


def _format_age(seconds: int) -> str:
    """Compact human age for stale-fill notes (e.g. `45s`, `4m`, `1h`)."""
    sec = max(1, int(seconds))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    return f"{sec // 3600}h"


def _turn_to_dict(t: TurnReading) -> dict[str, Any]:
    return {
        "source": t.source,
        "complete": t.complete,
        "turns": t.turns,
        "errors": t.errors,
        "latency": t.latency.to_dict() if t.latency is not None else None,
        "tokens": t.tokens,
        "previous_turns": t.previous_turns,
        "previous_errors": t.previous_errors,
        "previous_latency": (
            t.previous_latency.to_dict() if t.previous_latency is not None else None
        ),
        "previous_tokens": t.previous_tokens,
        "series": [
            {
                "start_epoch": b.start_epoch,
                "turns": b.turns,
                "errors": b.errors,
                "latency": b.latency.to_dict() if b.latency is not None else None,
                "tokens": b.tokens,
                "p95_ms": b.p95_ms,
                "cost_usd": b.cost_usd,
                "input_tokens": b.input_tokens,
                "output_tokens": b.output_tokens,
                "cached_tokens": b.cached_tokens,
            }
            for b in t.series
        ],
        "p95_ms": t.p95_ms,
        "previous_p95_ms": t.previous_p95_ms,
        "cost_usd": t.cost_usd,
        "previous_cost_usd": t.previous_cost_usd,
        "cost_source": t.cost_source,
        "cost_fallback": t.cost_fallback,
        "priced_turns": t.priced_turns,
        "unpriced_turns": t.unpriced_turns,
        "cost_by_model": [[m, v] for m, v in t.cost_by_model],
        "unpriced_models": list(t.unpriced_models),
        "input_tokens": t.input_tokens,
        "output_tokens": t.output_tokens,
        "cached_tokens": t.cached_tokens,
        "tokens_by_model": [[m, v] for m, v in t.tokens_by_model],
    }


def _turn_from_dict(raw: Any) -> TurnReading | None:
    if not isinstance(raw, Mapping) or not isinstance(raw.get("source"), str):
        return None
    try:
        series_raw = raw.get("series")
        series: list[TurnBucket] = []
        if isinstance(series_raw, list):
            for b in series_raw:
                if not isinstance(b, Mapping):
                    continue
                series.append(
                    TurnBucket(
                        start_epoch=int(b["start_epoch"]),
                        turns=int(b["turns"]),
                        errors=int(b["errors"]),
                        latency=histogram_from_dict(b.get("latency")),
                        tokens=(
                            int(b["tokens"]) if b.get("tokens") is not None else None
                        ),
                        p95_ms=(
                            float(b["p95_ms"]) if b.get("p95_ms") is not None else None
                        ),
                        cost_usd=(
                            float(b["cost_usd"])
                            if b.get("cost_usd") is not None
                            else None
                        ),
                        input_tokens=(
                            int(b["input_tokens"])
                            if b.get("input_tokens") is not None
                            else None
                        ),
                        output_tokens=(
                            int(b["output_tokens"])
                            if b.get("output_tokens") is not None
                            else None
                        ),
                        cached_tokens=(
                            int(b["cached_tokens"])
                            if b.get("cached_tokens") is not None
                            else None
                        ),
                    )
                )
        models_raw = raw.get("cost_by_model")
        models: list[tuple[str, float]] = []
        if isinstance(models_raw, list):
            for entry in models_raw:
                if (
                    isinstance(entry, (list, tuple))
                    and len(entry) == 2
                    and isinstance(entry[0], str)
                    and isinstance(entry[1], (int, float))
                ):
                    models.append((entry[0], float(entry[1])))
        token_models_raw = raw.get("tokens_by_model")
        token_models: list[tuple[str, int]] = []
        if isinstance(token_models_raw, list):
            for entry in token_models_raw:
                if (
                    isinstance(entry, (list, tuple))
                    and len(entry) == 2
                    and isinstance(entry[0], str)
                    and isinstance(entry[1], int)
                    and not isinstance(entry[1], bool)
                ):
                    token_models.append((entry[0], int(entry[1])))
        return TurnReading(
            source=raw["source"],
            complete=bool(raw.get("complete", True)),
            turns=int(raw["turns"]),
            errors=int(raw["errors"]),
            latency=histogram_from_dict(raw.get("latency")),
            tokens=int(raw["tokens"]) if raw.get("tokens") is not None else None,
            previous_turns=(
                int(raw["previous_turns"])
                if raw.get("previous_turns") is not None
                else None
            ),
            previous_errors=(
                int(raw["previous_errors"])
                if raw.get("previous_errors") is not None
                else None
            ),
            previous_latency=histogram_from_dict(raw.get("previous_latency")),
            previous_tokens=(
                int(raw["previous_tokens"])
                if raw.get("previous_tokens") is not None
                else None
            ),
            series=tuple(series),
            p95_ms=float(raw["p95_ms"]) if raw.get("p95_ms") is not None else None,
            previous_p95_ms=(
                float(raw["previous_p95_ms"])
                if raw.get("previous_p95_ms") is not None
                else None
            ),
            cost_usd=(
                float(raw["cost_usd"]) if raw.get("cost_usd") is not None else None
            ),
            previous_cost_usd=(
                float(raw["previous_cost_usd"])
                if raw.get("previous_cost_usd") is not None
                else None
            ),
            cost_source=(
                raw["cost_source"] if isinstance(raw.get("cost_source"), str) else None
            ),
            cost_fallback=bool(raw.get("cost_fallback", False)),
            priced_turns=int(raw.get("priced_turns", 0)),
            unpriced_turns=int(raw.get("unpriced_turns", 0)),
            cost_by_model=tuple(models),
            unpriced_models=_clean_unpriced_models(raw.get("unpriced_models")),
            input_tokens=(
                int(raw["input_tokens"]) if raw.get("input_tokens") is not None else None
            ),
            output_tokens=(
                int(raw["output_tokens"])
                if raw.get("output_tokens") is not None
                else None
            ),
            cached_tokens=(
                int(raw["cached_tokens"])
                if raw.get("cached_tokens") is not None
                else None
            ),
            tokens_by_model=tuple(token_models),
        )
    except (KeyError, TypeError, ValueError):
        return None


class TurnReadingCache:
    """Last-good per-deployment `TurnReading` cache for MTD reuse and stale-fill on transient failures.

    Local hubs and standalone CLI share one private per-user folder under
    `user_cache_root()` (or `AGENTS_CLI_FLEET_TURNS_CACHE_DIR`). On the team
    instance (`HOST_ENV == "remote"`), `default_turn_cache()` isolates each
    signed-in person in a bounded hashed subdirectory under `team/` (with no
    plaintext email on disk) and returns None when no signed-in person is bound.
    Keys include the person, resolved resource, and catalog project so a failed
    read in project B or for another person can never cross-pollinate.
    """

    def __init__(
        self,
        *,
        directory: Path | None = None,
        catalog_project: str | None = None,
        max_age_seconds: float = STALE_TURN_MAX_AGE_SECONDS,
        clock: Callable[[], float] = time.time,
        person: str = "",
        max_entries: int | None = None,
        persons_root: Path | None = None,
        max_persons: int | None = None,
    ) -> None:
        self._store = (
            DiskJsonStore(
                directory,
                prefix="",
                digest_len=20,
                clock=clock,
                label="turn reading cache",
            )
            if directory is not None
            else None
        )
        self._catalog_project = catalog_project or ""
        self._max_age = max_age_seconds
        self._person = person.strip().lower()
        self._max_entries = max_entries
        self._persons_root = persons_root
        self._max_persons = max_persons
        self._evicted_siblings = False

    def _key(self, dep: Deployment, resource: str, range_id: str) -> str | None:
        if self._store is None or not resource:
            return None
        base = (
            f"{dep.agent}\0{dep.env}\0{dep.target}\0{resource}"
            f"\0{self._catalog_project}\0{range_id}"
        )
        return f"{self._person}\0{base}" if self._person else base

    def put(
        self, dep: Deployment, resource: str, range_id: str, reading: TurnReading
    ) -> None:
        key = self._key(dep, resource, range_id)
        if key is None or self._store is None:
            return
        if self._persons_root is not None:
            try:
                self._persons_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            except OSError:
                pass
        clean = replace(reading, stale_age_seconds=None, stale_reason=None)
        self._store.write(key, {"reading": _turn_to_dict(clean)}, allow_nan=False)
        if self._persons_root is not None:
            try:
                os.utime(self._store.folder, None)
            except OSError:
                pass
        self._prune_entries(self._store.path_for(key))
        if not self._evicted_siblings:
            self._evicted_siblings = True
            self._evict_old_persons()

    def _prune_entries(self, written: Path) -> None:
        if self._store is None or self._max_entries is None or self._max_entries < 0:
            return
        try:
            paths = list(self._store.folder.glob(f"{self._store.prefix}*.json"))
        except OSError:
            return
        cutoff = time.time() - self._max_age
        live: list[tuple[bool, int, str, Path]] = []
        for path in paths:
            try:
                st = path.stat()
            except OSError:
                continue
            if path != written and st.st_mtime < cutoff:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            live.append((path == written, st.st_mtime_ns, path.name, path))
        excess = len(live) - self._max_entries
        if excess <= 0:
            return
        live.sort()
        for _, _, _, path in live[:excess]:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _evict_old_persons(self) -> None:
        if (
            self._store is None
            or self._persons_root is None
            or self._max_persons is None
            or self._max_persons < 1
        ):
            return
        try:
            active_dir = self._store.folder.resolve()
        except OSError:
            active_dir = self._store.folder
        try:
            entries = list(self._persons_root.iterdir())
        except OSError:
            return
        total_dirs = 0
        siblings: list[tuple[int, str, Path]] = []
        for entry in entries:
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                resolved = entry.resolve()
            except OSError:
                continue
            total_dirs += 1
            if resolved == active_dir:
                continue
            siblings.append((_dir_recency_ns(entry), entry.name, entry))
        excess = total_dirs - self._max_persons
        if excess <= 0:
            return
        siblings.sort()
        for _, _, sibling in siblings[:excess]:
            shutil.rmtree(sibling, ignore_errors=True)

    def get(
        self,
        dep: Deployment,
        resource: str,
        range_id: str,
        *,
        max_age_seconds: float | None = None,
    ) -> tuple[TurnReading, int] | None:
        key = self._key(dep, resource, range_id)
        if key is None or self._store is None:
            return None
        limit = self._max_age if max_age_seconds is None else max_age_seconds
        loaded = self._store.read(key, max_age=limit, inclusive=True)
        if loaded is None:
            return None
        raw, age = loaded
        reading = _turn_from_dict(raw.get("reading"))
        if reading is None:
            return None
        return reading, max(1, int(age))

    def clear(self) -> None:
        """Drop all cached turn readings in this directory."""
        if self._store is not None:
            self._store.clear()


def default_turn_cache(*, catalog_project: str | None = None) -> TurnReadingCache | None:
    """Per-deployment turn/MTD cache for local CLI, local hub, and per-person team instance."""
    override = os.environ.get(FLEET_TURNS_CACHE_DIR_ENV)
    if override == "":
        return None
    base_dir = (
        Path(override)
        if override
        else _ext_paths.user_cache_root() / "fleet_metrics_turns"
    )
    if os.environ.get(HOST_ENV) == "remote":
        person = _remote_person_key()
        if person is None:
            return None
        persons_root = base_dir / "team"
        person_dir = (
            persons_root / hashlib.sha256(f"person:{person}".encode()).hexdigest()[:24]
        )
        return TurnReadingCache(
            directory=person_dir,
            catalog_project=catalog_project,
            person=person,
            max_entries=REMOTE_TURN_CACHE_MAX_ENTRIES_PER_PERSON,
            persons_root=persons_root,
            max_persons=REMOTE_TURN_CACHE_MAX_PERSONS,
        )
    return TurnReadingCache(directory=base_dir, catalog_project=catalog_project)


@dataclass(frozen=True)
class Readers:
    """The reads a fleet read makes, injectable for tests."""

    resolve: Callable[[Deployment], ResolvedDeployment | ExtensionDeployment]
    requests: Callable[[ResolvedDeployment, MetricsWindow], RequestRollup | None]
    turns: Callable[[Deployment, MetricsWindow], Mapping[str, Any]] | None
    mtd_turns: Callable[[Deployment, str, str, str], Mapping[str, Any]] | None = None
    batch_requests: (
        Callable[
            [Sequence[ResolvedDeployment], MetricsWindow],
            Mapping[str, RequestRollup | None],
        ]
        | None
    ) = None
    phase1_mtd_spend: Callable[[Deployment, str], Any | None] | None = None
    eval_coverage: (
        Callable[[FleetScope, datetime.datetime], EvalCoverageReading | None] | None
    ) = None


def _read_eval_coverage(
    scope: FleetScope,
    rows: Sequence[Mapping[str, Any]],
    *,
    now: datetime.datetime,
    client: GcpClient,
    project: str | None,
    catalog_project: str | None,
    cwd: Path | None,
    user_config_dir: Path | None,
    summarize_evals: Callable[[Sequence[str]], Mapping[str, Any]] | None,
) -> EvalCoverageReading:
    from google.agents.cli.eval._bundles import summarize_eval_runs
    from google.agents.cli.eval._verdict import DEFAULT_COVERAGE_DAYS
    from google.agents.cli.hub.eval_coverage import evaluate_eval_coverage
    from google.agents.cli.hub.lifecycle import read_lifecycle_policy

    if not scope.listed_agents:
        return EvalCoverageReading(
            per_agent={}, per_deployment={}, window_days=DEFAULT_COVERAGE_DAYS
        )
    policy_notes: list[str] = []
    policy = read_lifecycle_policy(
        user_config_dir or _ext_paths.user_config_root(), policy_notes
    )
    try:
        summary = (
            summarize_evals(scope.listed_agents)
            if summarize_evals is not None
            else summarize_eval_runs(
                scope.listed_agents,
                project=project,
                catalog_project=catalog_project,
                cwd=cwd,
                user_config_dir=user_config_dir,
                client=client,
            )
        )
    except (click.ClickException, GcpHttpError, OSError) as exc:
        reason = (
            _reason(exc)
            if isinstance(exc, (click.ClickException, GcpHttpError))
            else str(exc)
        )
        return EvalCoverageReading(
            per_agent=dict.fromkeys(scope.listed_agents),
            per_deployment={},
            window_days=policy.coverage_days,
            unread=(Unread(EVAL_SOURCE, "evals", reason),),
        )
    evals_by_agent: dict[str, Mapping[str, Any]] = {}
    for doc in summary.get("agents") or ():
        if (
            isinstance(doc, Mapping)
            and isinstance(doc.get("agent"), str)
            and doc["agent"]
        ):
            evals_by_agent[doc["agent"]] = doc
    eval_errors: set[str] = set()
    unread_entries: list[Unread] = []
    for err in summary.get("errors") or ():
        if (
            isinstance(err, Mapping)
            and isinstance(err.get("agent"), str)
            and err["agent"]
        ):
            agent_name = err["agent"]
            eval_errors.add(agent_name)
            msg = str(err.get("message") or "Could not read eval runs.")
            unread_entries.append(Unread(EVAL_SOURCE, agent_name, msg))
    for item in summary.get("unread") or ():
        if isinstance(item, Mapping):
            src = str(item.get("source") or EVAL_SOURCE)
            lbl = str(item.get("label") or item.get("source") or "evals")
            rsn = str(item.get("reason") or "Eval source unread.")
            unread_entries.append(Unread(src, lbl, rsn))
    cov = evaluate_eval_coverage(
        rows,
        evals_by_agent,
        eval_errors=eval_errors,
        agents=scope.listed_agents,
        coverage_days=policy.coverage_days,
        now=now,
    )
    return EvalCoverageReading(
        per_agent=cov.per_agent,
        per_deployment=cov.per_deployment,
        window_days=cov.window_days,
        unread=tuple(unread_entries),
    )


def default_readers(
    client: GcpClient,
    *,
    catalog_project: str | None,
    include_turns: bool,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    snapshot: FleetSnapshot | None = None,
    listing_rows: Sequence[Mapping[str, Any]] | None = None,
    project: str | None = None,
    summarize_evals: Callable[[Sequence[str]], Mapping[str, Any]] | None = None,
    include_evals: bool = False,
) -> Readers:
    """`Readers` that resolve from the catalog, read Cloud Monitoring and the trace source.

    When `snapshot` is supplied, deployment resolutions are cached on it so
    concurrent and repeated fleet reads resolve each deployment once; without
    one, a per-run `FleetSnapshot` still prevents `turns` from re-resolving what
    `resolve` already looked up.
    """
    active_snapshot = (
        snapshot
        if snapshot is not None
        else FleetSnapshot({"rows": [], "notes": []}, include_extensions=False)
    )

    def resolve(dep: Deployment) -> ResolvedDeployment | ExtensionDeployment:
        return active_snapshot.resolve_deployment(
            dep.agent,
            dep.env,
            catalog_project=catalog_project,
            resource=dep.resource,
            loader=lambda: resolve_deployment(
                client,
                agent=dep.agent,
                env=dep.env,
                project=None,
                region=None,
                target=None,
                resource=dep.resource,
                catalog_project=catalog_project,
                cwd=cwd,
                user_config_dir=user_config_dir,
            ),
        )

    def requests(
        resolved: ResolvedDeployment, window: MetricsWindow
    ) -> RequestRollup | None:
        return read_request_rollup(client, resolved, window)

    mtd_from_phase1_lock = threading.Lock()
    mtd_from_phase1: dict[tuple[Deployment, str], Any] = {}

    def _series(
        dep: Deployment,
        since_iso: str,
        until_iso: str,
        bucket: str,
        *,
        cost_only: bool = False,
        mtd_since_day: str | None = None,
    ) -> tuple[Mapping[str, Any], Any | None]:
        # Imported here: the trace-series module pulls in every trace reader.
        from google.agents.cli.deployments import cmd_trace_series as _cts

        resolved_dep = active_snapshot.peek_deployment(
            dep.agent,
            dep.env,
            catalog_project=catalog_project,
            resource=dep.resource,
        )
        # Respect test monkeypatches of `deployment_trace_series`; use typed `read_deployment_series` otherwise.
        if _cts.deployment_trace_series is _cts._DEFAULT_DEPLOYMENT_TRACE_SERIES:
            res = _cts.read_deployment_series(
                client,
                agent=dep.agent,
                env=dep.env,
                resource=dep.resource,
                catalog_project=catalog_project,
                since=since_iso,
                until=until_iso,
                bucket=bucket,
                align=_cts.ALIGN_SINCE,
                cwd=cwd,
                user_config_dir=user_config_dir,
                resolved=resolved_dep,
                cost_only=cost_only,
                mtd_since_day=mtd_since_day,
            )
            return res.doc, res.mtd_spend
        doc = _cts.deployment_trace_series(
            client,
            agent=dep.agent,
            env=dep.env,
            resource=dep.resource,
            catalog_project=catalog_project,
            since=since_iso,
            until=until_iso,
            bucket=bucket,
            align=_cts.ALIGN_SINCE,
            cwd=cwd,
            user_config_dir=user_config_dir,
            resolved=resolved_dep,
            cost_only=cost_only,
        )
        return doc, None

    def turns(dep: Deployment, window: MetricsWindow) -> Mapping[str, Any]:
        # The prior window, then this one, in steps of `agent_series_seconds`:
        # the windows' totals merge the steps, and each step is a series point.
        # When Phase 1 already spans [month_start, end), capture the typed UTC-day
        # MTD SpendSlice directly so Phase 2 skips extra BigQuery queries.
        month_start = _month_start_epoch(window.end_epoch)
        mtd_day = (
            _iso(month_start)[:10]
            if window.prev_start_epoch <= month_start < window.end_epoch
            else None
        )
        doc, spend_slice = _series(
            dep,
            window.prev_start_iso,
            window.end_iso,
            f"{agent_series_seconds(window)}s",
            mtd_since_day=mtd_day,
        )
        if mtd_day is not None and spend_slice is not None:
            with mtd_from_phase1_lock:
                mtd_from_phase1[dep, _iso(month_start)] = spend_slice
        return doc

    def mtd_turns(
        dep: Deployment, since_iso: str, until_iso: str, bucket: str
    ) -> Mapping[str, Any]:
        doc, _ = _series(dep, since_iso, until_iso, bucket, cost_only=True)
        return doc

    def phase1_mtd_spend(dep: Deployment, since_iso: str) -> Any | None:
        with mtd_from_phase1_lock:
            return mtd_from_phase1.get((dep, since_iso))

    def batch_requests(
        deps: Sequence[ResolvedDeployment], window: MetricsWindow
    ) -> Mapping[str, RequestRollup | None]:
        return read_fleet_request_rollups(client, deps, window, single_reader=requests)

    eval_rows = (
        list(listing_rows)
        if listing_rows is not None
        else list(active_snapshot.core_listing().get("rows") or ())
    )

    def eval_coverage_reader(
        scope: FleetScope, now: datetime.datetime
    ) -> EvalCoverageReading | None:
        return _read_eval_coverage(
            scope,
            eval_rows,
            now=now,
            client=client,
            project=project,
            catalog_project=catalog_project,
            cwd=cwd,
            user_config_dir=user_config_dir,
            summarize_evals=summarize_evals,
        )

    return Readers(
        resolve,
        requests,
        turns if include_turns else None,
        mtd_turns if include_turns else None,
        batch_requests=batch_requests,
        phase1_mtd_spend=phase1_mtd_spend if include_turns else None,
        eval_coverage=eval_coverage_reader if include_evals else None,
    )


def agent_series_seconds(window: MetricsWindow) -> int:
    """The step of a deployment's turn series: a day over a week or more, else 1/12 of the window.

    It divides the window evenly, so the prior window and this one split on a step.
    """
    span = window.spec.span_seconds
    return _DAY_SECONDS if span >= 7 * _DAY_SECONDS else span // 12


def _is_extension_summary_row(row: Mapping[str, Any]) -> bool:
    """Matches UI `isExtensionSummaryRow`: legacy extension fleet summary row without `kind: "group"`."""
    if row.get("extension") is None:
        return False
    if not row.get("fleet") and row.get("kind") in ("agent", "actor"):
        return False
    where = str(row.get("where") or "")
    parts = [p.strip() for p in where.split("/") if p.strip()]
    fleet_name = parts[-1] if parts else where.strip()
    return bool(fleet_name) and row.get("agent") == fleet_name


def _row_resource(row: Mapping[str, Any]) -> str | None:
    raw = row.get("resource")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    where = row.get("where")
    if isinstance(where, str):
        stripped = where.strip()
        if stripped.startswith("projects/") or "://" in stripped:
            return stripped
    return None


def scope_from_rows(
    rows: Iterable[Any], agents: Sequence[str] = ()
) -> tuple[FleetScope, list[str]]:
    """The listed agents and their serving core deployments, optionally narrowed to `agents`.

    Serving follows the UI's Active deployments rule: an endpoint row (not
    local or no-endpoint) in an environment, listed, deployed and not failing,
    of an agent that is not extension-only.
    """
    notes: list[str] = []
    listed = [
        r
        for r in rows
        if isinstance(r, Mapping)
        and isinstance(r.get("agent"), str)
        and r.get("agent")
        and not is_unlisted_row(r)
        and not r.get("other_service")
        and r.get("kind") not in ("group", "fleet")
        and not _is_extension_summary_row(r)
    ]
    if agents:
        wanted = set(agents)
        listed = [r for r in listed if r["agent"] in wanted]
        missing = sorted(wanted - {r["agent"] for r in listed})
        if missing:
            notes.append(f"Not in your agent list: {', '.join(missing)}.")
    core_agents = {r["agent"] for r in listed if r.get("extension") is None}
    serving_rows = [
        r
        for r in listed
        if r["agent"] in core_agents and r.get("extension") is None and _serves(r)
    ]
    env_counts: dict[tuple[str, str], int] = {}
    for r in serving_rows:
        env_key = (r["agent"], str(r["env"]))
        env_counts[env_key] = env_counts.get(env_key, 0) + 1
    by_key: dict[tuple[str, str, str, str | None], Deployment] = {}
    for r in serving_rows:
        env_str = str(r["env"])
        multi_in_env = env_counts.get((r["agent"], env_str), 0) > 1
        has_dep_id = isinstance(r.get("deployment_id"), str) and bool(
            str(r.get("deployment_id")).strip()
        )
        row_res = _row_resource(r) if (multi_in_env or has_dep_id) else None
        dep_key = (r["agent"], env_str, str(r["target"]), row_res)
        raw_tier = r.get("tier")
        has_tier = "tier" in r
        tier = (
            raw_tier
            if isinstance(raw_tier, str) and raw_tier in ENV_TIERS
            else (None if has_tier else default_tier(env_str))
        )
        order = parse_order(r.get("order"))
        prev = by_key.get(dep_key)
        if (
            prev is None
            or (prev.tier is None and tier is not None)
            or (prev.order is None and order is not None)
        ):
            by_key[dep_key] = Deployment(
                dep_key[0],
                dep_key[1],
                dep_key[2],
                resource=dep_key[3],
                tier=tier if tier is not None else (prev.tier if prev else None),
                has_tier=has_tier
                or (tier is not None)
                or (prev.has_tier if prev else False),
                order=order if order is not None else (prev.order if prev else None),
            )
    serving = sorted(
        by_key.values(), key=lambda d: (d.agent, d.env, d.target, d.resource or "")
    )
    deployed_agents = {
        r["agent"]
        for r in listed
        if r["agent"] in core_agents and r.get("extension") is None and _deployed(r)
    }
    local_only = sorted(
        {
            Deployment(r["agent"], "local", "local")
            for r in listed
            if r["agent"] in core_agents
            and r.get("extension") is None
            and r.get("target") == "local"
            and r["agent"] not in deployed_agents
        }
    )
    return (
        FleetScope(
            listed_agents=tuple(sorted({r["agent"] for r in listed})),
            serving=tuple(serving),
            local_only=tuple(local_only),
        ),
        notes,
    )


def _deployed(row: Mapping[str, Any]) -> bool:
    """Matches UI `isDeployedRow`: an endpoint row that is deployed (excludes `missing`, `local`, `unlisted`)."""
    return is_deployed_row(row)


def _serves(row: Mapping[str, Any]) -> bool:
    return (
        isinstance(row.get("env"), str) and bool(row.get("env")) and is_serving_row(row)
    )


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _local_metrics_window(
    range_id: str,
    now: datetime.datetime | None,
) -> MetricsWindow:
    """Local turns window ending at ceiled `now` so turns from the last 0-59 s are never dropped."""
    raw = _utcnow() if now is None else now.astimezone(datetime.UTC)
    anchor = (
        raw.replace(microsecond=0) + datetime.timedelta(seconds=1)
        if now is None or raw.microsecond > 0
        else raw
    )
    return resolve_metrics_window(range_id, now=anchor)


def read_fleet_metrics(
    scope: FleetScope,
    *,
    range_id: str,
    readers: Readers,
    notes: Sequence[str] = (),
    now: datetime.datetime | None = None,
    turn_cache: TurnReadingCache | None = None,
    read_serving: Callable[
        [Deployment, MetricsWindow, Readers, TurnReadingCache | None],
        DeploymentReading,
    ]
    | None = None,
) -> dict[str, Any]:
    """Read every serving deployment and local-only agent in `scope` and build `fleet-metrics/v1`."""
    serving_reader = read_serving or read_deployment
    window = resolve_metrics_window(range_id, now=now)
    local_window = _local_metrics_window(range_id, now)
    deployments = list(scope.serving)
    locals_list = (
        list(scope.local_only[:MAX_LOCAL_AGENTS])
        if scope.local_only and readers.turns is not None
        else []
    )

    def _submit_local(
        pool: ThreadPoolExecutor, dep: Deployment
    ) -> Future[DeploymentReading | None]:
        ctx = contextvars.copy_context()
        return pool.submit(lambda: ctx.run(read_local_turns, dep, local_window, readers))

    serving_futures: list[Future[DeploymentReading]] = []
    local_futures: list[Future[DeploymentReading | None]] = []
    eval_coverage_future: Future[EvalCoverageReading | None] | None = None
    # Phase 1 runs every serving deployment's request and range turn reads before Phase 2
    # starts any month-to-date read, so MTD never starves range reads on Cloud Trace quota.
    # When batch_requests is available, pre-resolve deployments and start batched Cloud
    # Monitoring rollups by (project, target) in parallel with per-deployment turn reads.
    with ExitStack() as stack:
        effective_readers = readers
        if deployments and readers.batch_requests is not None:
            pre_resolved: dict[Deployment, ResolvedDeployment | ExtensionDeployment] = {}
            pre_resolve_exc: dict[Deployment, Exception] = {}
            with ThreadPoolExecutor(
                max_workers=min(_MAX_PARALLEL, len(deployments))
            ) as res_pool:
                res_futs = [
                    (
                        dep,
                        res_pool.submit(
                            lambda ctx, d: ctx.run(readers.resolve, d),
                            contextvars.copy_context(),
                            dep,
                        ),
                    )
                    for dep in deployments
                ]
                for dep, rf in res_futs:
                    try:
                        pre_resolved[dep] = rf.result()
                    except (click.ClickException, GcpHttpError) as exc:
                        pre_resolve_exc[dep] = exc
            core_resolved = [
                r
                for r in pre_resolved.values()
                if isinstance(r, ResolvedDeployment) and not r.from_local_record
            ]
            batch_rollups_future: Future[Mapping[str, RequestRollup | None]] | None = None
            if core_resolved:
                batch_fn = readers.batch_requests

                def _run_batch(
                    fn: Callable[
                        [Sequence[ResolvedDeployment], MetricsWindow],
                        Mapping[str, RequestRollup | None],
                    ] = batch_fn,
                    deps_arg: list[ResolvedDeployment] = core_resolved,
                ) -> Mapping[str, RequestRollup | None]:
                    return fn(deps_arg, window)

                mon_pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
                batch_rollups_future = mon_pool.submit(
                    lambda ctx: ctx.run(_run_batch), contextvars.copy_context()
                )

            def _cached_resolve(
                dep: Deployment,
            ) -> ResolvedDeployment | ExtensionDeployment:
                if dep in pre_resolve_exc:
                    raise pre_resolve_exc[dep]
                if dep in pre_resolved:
                    return pre_resolved[dep]
                return readers.resolve(dep)

            def _batched_requests(
                resolved: ResolvedDeployment, win: MetricsWindow
            ) -> RequestRollup | None:
                if batch_rollups_future is not None:
                    dkey = (
                        f"{resolved.project}:{resolved.target}:"
                        f"{resolved.region}:{resolved.service_name}"
                    )
                    rollups = batch_rollups_future.result()
                    if dkey in rollups:
                        return rollups[dkey]
                return readers.requests(resolved, win)

            effective_readers = replace(
                readers, resolve=_cached_resolve, requests=_batched_requests
            )

        def _submit_serving(
            pool: ThreadPoolExecutor, dep: Deployment
        ) -> Future[DeploymentReading]:
            ctx = contextvars.copy_context()
            return pool.submit(
                lambda: ctx.run(
                    serving_reader, dep, window, effective_readers, turn_cache
                )
            )

        if deployments:
            serving_pool = stack.enter_context(
                ThreadPoolExecutor(max_workers=min(_MAX_PARALLEL, len(deployments)))
            )
            serving_futures = [_submit_serving(serving_pool, dep) for dep in deployments]
        if locals_list:
            local_pool = stack.enter_context(
                ThreadPoolExecutor(max_workers=min(_MAX_LOCAL_PARALLEL, len(locals_list)))
            )
            local_futures = [_submit_local(local_pool, dep) for dep in locals_list]
        if readers.eval_coverage is not None:
            eval_reader = readers.eval_coverage
            eval_end = datetime.datetime.fromtimestamp(window.end_epoch, datetime.UTC)
            eval_pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            eval_ctx = contextvars.copy_context()
            eval_coverage_future = eval_pool.submit(
                lambda: eval_ctx.run(eval_reader, scope, eval_end)
            )
        serving_readings: list[DeploymentReading] = [f.result() for f in serving_futures]
        local_readings = [r for f in local_futures if (r := f.result()) is not None]
        eval_coverage_reading = (
            eval_coverage_future.result() if eval_coverage_future is not None else None
        )
    # Phase 2: attach MTD spend from cache or remaining trace budget after range reads finish.
    readings = _attach_mtd_readings(serving_readings, window, readers, turn_cache)
    readings.extend(local_readings)
    return build_fleet_metrics(
        window if scope.serving else local_window,
        scope,
        readings,
        notes,
        eval_coverage=eval_coverage_reading,
    )


def read_local_turns(
    dep: Deployment, window: MetricsWindow, readers: Readers
) -> DeploymentReading | None:
    """One local-only agent's turn reading from `env=local`; None when no turns were recorded."""
    if readers.turns is None:
        return None
    try:
        doc = readers.turns(dep, window)
    except (click.ClickException, GcpHttpError):
        return None
    turns = turn_reading(doc, window)
    if turns is None or (turns.turns <= 0 and (turns.previous_turns or 0) <= 0):
        return None
    base = DeploymentReading(
        deployment=dep,
        turns=turns,
        turns_source="local",
    )
    resolved = _try_resolve_mtd_cheap(
        base, window, readers, turn_cache=None, require_cache=False
    )
    return (
        resolved
        if resolved is not None
        else _run_live_mtd_read(base, window, readers, turn_cache=None)
    )


def read_deployment(
    dep: Deployment,
    window: MetricsWindow,
    readers: Readers,
    turn_cache: TurnReadingCache | None = None,
) -> DeploymentReading:
    """One deployment's request and turn readings; failures become `unread`, never errors."""
    label = f"{dep.agent} ({dep.env})"
    unread: list[Unread] = []
    service: str | None = None
    requests: RequestRollup | None = None
    requests_note: str | None = None
    resolved: ResolvedDeployment | ExtensionDeployment | None = None
    resolve_error: str | None = None
    try:
        resolved = readers.resolve(dep)
    except (click.ClickException, GcpHttpError) as exc:
        resolve_error = _reason(exc)
        unread.append(Unread(CLOUD_MONITORING_SOURCE, label, resolve_error))
        requests_note = resolve_error

    cache_resource: str | None = None
    if isinstance(resolved, ResolvedDeployment):
        # Include resolved.project because resource_key() omits the project segment.
        cache_resource = (
            f"{resolved.project}:{resource_key(resolved.target, resolved.resource)}"
        )
    elif isinstance(resolved, ExtensionDeployment):
        cache_resource = (
            f"ext:{resolved.target}:{resolved.home_project or ''}:{resolved.fleet or ''}"
        )

    need_requests = (
        resolve_error is None
        and isinstance(resolved, ResolvedDeployment)
        and not resolved.from_local_record
    )
    if resolve_error is None and not need_requests:
        requests_note = "Cloud Monitoring does not measure this deployment."
    elif need_requests and isinstance(resolved, ResolvedDeployment):
        service = resource_key(resolved.target, resolved.resource)

    def _run_requests() -> tuple[RequestRollup | None, str | None]:
        assert isinstance(resolved, ResolvedDeployment)
        try:
            return readers.requests(resolved, window), None
        except (click.ClickException, GcpHttpError) as exc:
            return None, _reason(exc)

    def _run_turns() -> tuple[
        Mapping[str, Any] | None, click.ClickException | GcpHttpError | None
    ]:
        assert readers.turns is not None
        try:
            return readers.turns(dep, window), None
        except (click.ClickException, GcpHttpError) as exc:
            return None, exc

    req_err: str | None = None
    turns_doc: Mapping[str, Any] | None = None
    turns_exc: click.ClickException | GcpHttpError | None = None
    if need_requests and readers.turns is not None:
        # Overlap Cloud Monitoring with turn reads (BigQuery / Cloud Trace / GCS).
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_req = pool.submit(
                lambda ctx: ctx.run(_run_requests), contextvars.copy_context()
            )
            f_turns = pool.submit(
                lambda ctx: ctx.run(_run_turns), contextvars.copy_context()
            )
            requests, req_err = f_req.result()
            turns_doc, turns_exc = f_turns.result()
    else:
        if need_requests:
            requests, req_err = _run_requests()
        if readers.turns is not None:
            turns_doc, turns_exc = _run_turns()

    if need_requests:
        if req_err is not None:
            unread.append(Unread(CLOUD_MONITORING_SOURCE, label, req_err))
            requests_note = req_err
        elif requests is None and isinstance(resolved, ResolvedDeployment):
            requests_note = (
                "Cloud Monitoring has no request metrics for "
                f"{resolved.target} deployments."
            )
        elif requests is not None:
            unread.extend(
                Unread(CLOUD_MONITORING_SOURCE, label, e) for e in requests.errors
            )

    turns: TurnReading | None = None
    turns_note: str | None = None
    turns_transient_failure = False
    turns_auth_error = False
    if readers.turns is None:
        turns_note = "Turns were not read (--no-turns)."
    else:
        turn_error_source: str | None = None
        turn_error_reason: str | None = None
        if turns_exc is not None:
            turn_error_source = _turns_source(resolved)
            turn_error_reason = _reason(turns_exc)
            turns_transient_failure = True
            turns_auth_error = _is_permission_or_auth_error(turns_exc)
        elif turns_doc is not None:
            turns = turn_reading(turns_doc, window)
            if turns is not None:
                if turn_cache is not None and cache_resource:
                    turn_cache.put(dep, cache_resource, window.spec.range_id, turns)
            else:
                reason = _first_note(turns_doc) or "No turns were read."
                # Only a capped/budget-reached read that counted zero turns is a transient failure;
                # a complete doc with no buckets (e.g. not deployed) stays unmeasured without unread/stale-fill.
                if turns_doc.get("complete") is False:
                    doc_source = turns_doc.get("source")
                    turn_error_source = (
                        str(doc_source)
                        if isinstance(doc_source, str) and doc_source
                        else _turns_source(resolved)
                    )
                    turn_error_reason = reason
                    turns_transient_failure = True
                else:
                    turns_note = reason

        if turns is None and turns_transient_failure and turn_error_reason is not None:
            cached = (
                turn_cache.get(dep, cache_resource, window.spec.range_id)
                if not turns_auth_error and turn_cache is not None and cache_resource
                else None
            )
            if cached is not None:
                cached_turns, age_seconds = cached
                turns = replace(
                    cached_turns,
                    stale_age_seconds=age_seconds,
                    stale_reason=turn_error_reason,
                )
                turns_transient_failure = False
            else:
                turns_note = turn_error_reason
                unread.append(
                    Unread(
                        turn_error_source or _turns_source(resolved),
                        label,
                        turn_error_reason,
                    )
                )
    return DeploymentReading(
        deployment=dep,
        service=service,
        requests=requests,
        requests_note=requests_note,
        turns=turns,
        turns_note=turns_note,
        turns_transient_failure=turns_transient_failure,
        turns_auth_error=turns_auth_error,
        unread=tuple(unread),
        cache_resource=cache_resource,
        turns_source=_turns_source(resolved),
    )


def _month_start_epoch(end_epoch: int) -> int:
    end_dt = datetime.datetime.fromtimestamp(end_epoch, datetime.UTC)
    return int(
        end_dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    )


def _mtd_bucket(elapsed_seconds: int) -> str:
    if elapsed_seconds < 3600:
        return "1m"
    if elapsed_seconds < _DAY_SECONDS:
        return "1h"
    return "1d"


def _mtd_cache_get(
    turn_cache: TurnReadingCache | None,
    dep: Deployment,
    cache_resource: str | None,
    cache_key: str,
    *,
    max_age_seconds: float | None = None,
) -> tuple[TurnReading, int] | None:
    if turn_cache is None or not cache_resource:
        return None
    return turn_cache.get(dep, cache_resource, cache_key, max_age_seconds=max_age_seconds)


def _stale_or_unread_mtd(
    reading: DeploymentReading,
    *,
    cache_key: str,
    turn_cache: TurnReadingCache | None,
    source: str,
    reason: str,
    add_unread: bool = True,
    allow_stale_fill: bool = True,
) -> DeploymentReading:
    cached = (
        _mtd_cache_get(turn_cache, reading.deployment, reading.cache_resource, cache_key)
        if allow_stale_fill
        else None
    )
    if cached is not None:
        cached_mtd, age_seconds = cached
        return replace(
            reading,
            mtd_turns=replace(
                cached_mtd,
                stale_age_seconds=age_seconds,
                stale_reason=reason,
            ),
            mtd_turns_note=None,
        )
    unread = reading.unread
    if add_unread:
        label = f"{reading.deployment.agent} ({reading.deployment.env})"
        unread = (*unread, Unread(source, label, reason))
    return replace(
        reading,
        mtd_turns=None,
        mtd_turns_note=reason,
        unread=unread,
    )


def _try_resolve_mtd_cheap(
    reading: DeploymentReading,
    window: MetricsWindow,
    readers: Readers,
    turn_cache: TurnReadingCache | None,
    *,
    require_cache: bool = True,
) -> DeploymentReading | None:
    """Resolve MTD without a live trace read when reuse, 10m cache, or a skip rule applies."""
    if readers.turns is None:
        return replace(
            reading,
            mtd_turns=None,
            mtd_turns_note="Turns were not read (--no-turns).",
        )
    # Skip range reuse too: idle agents' $0 would otherwise stand in for the fleet total.
    if require_cache and turn_cache is None:
        return replace(
            reading,
            mtd_turns=None,
            mtd_turns_note="Month-to-date spend requires the turn cache.",
        )
    month_start = _month_start_epoch(window.end_epoch)
    # Keyed by month so a failed read after rollover never stale-fills last month's total.
    cache_key = f"mtd:{_iso(month_start)}"
    turns = reading.turns
    if window.end_epoch <= month_start:
        if turns is None:
            return replace(
                reading,
                mtd_turns=None,
                mtd_turns_note=reading.turns_note,
            )
        zero = TurnReading(
            source=turns.source,
            complete=True,
            turns=0,
            errors=0,
            latency=None,
            tokens=0 if turns.tokens is not None else None,
            previous_turns=None,
            previous_errors=None,
            previous_latency=None,
            previous_tokens=None,
            cost_usd=0.0 if turns.cost_usd is not None else None,
            cost_source=turns.cost_source,
        )
        return replace(reading, mtd_turns=zero, mtd_turns_note=None)
    if window.start_epoch == month_start and turns is not None:
        return replace(reading, mtd_turns=turns, mtd_turns_note=None)
    if (
        turns is not None
        and turns.complete
        and window.prev_start_epoch <= month_start
        and turns.turns == 0
        and (turns.previous_turns or 0) == 0
        and turns.cost_usd is not None
    ):
        return replace(reading, mtd_turns=turns, mtd_turns_note=None)
    if readers.phase1_mtd_spend is not None:
        spend_slice = readers.phase1_mtd_spend(reading.deployment, _iso(month_start))
        if spend_slice is not None:
            mtd_from_slice = TurnReading(
                source=spend_slice.source,
                complete=True,
                turns=spend_slice.priced_calls + spend_slice.unpriced_calls,
                errors=0,
                latency=None,
                tokens=None,
                previous_turns=None,
                previous_errors=None,
                previous_latency=None,
                previous_tokens=None,
                cost_usd=spend_slice.cost_usd,
                cost_source=spend_slice.cost_source,
                cost_fallback=spend_slice.cost_fallback,
                priced_turns=spend_slice.priced_calls,
                unpriced_turns=spend_slice.unpriced_calls,
                cost_by_model=spend_slice.cost_by_model,
                unpriced_models=spend_slice.unpriced_models,
            )
            if turn_cache is not None and reading.cache_resource:
                turn_cache.put(
                    reading.deployment, reading.cache_resource, cache_key, mtd_from_slice
                )
            return replace(reading, mtd_turns=mtd_from_slice, mtd_turns_note=None)
    if readers.mtd_turns is None:
        return replace(
            reading,
            mtd_turns=None,
            mtd_turns_note=reading.turns_note,
        )
    if reading.turns_auth_error:
        return replace(
            reading,
            mtd_turns=None,
            mtd_turns_note=reading.turns_note,
        )
    # Reuse a recent same-month MTD reading within its 10-minute TTL without spending trace quota.
    fresh = _mtd_cache_get(
        turn_cache,
        reading.deployment,
        reading.cache_resource,
        cache_key,
        max_age_seconds=MTD_FRESH_MAX_AGE_SECONDS,
    )
    if fresh is not None:
        return replace(reading, mtd_turns=fresh[0], mtd_turns_note=None)
    if reading.turns_transient_failure:
        return _stale_or_unread_mtd(
            reading,
            cache_key=cache_key,
            turn_cache=turn_cache,
            source=reading.turns_source,
            reason=reading.turns_note or "Turn read failed; month-to-date spend skipped.",
            # Phase 1 already recorded an unread entry for this deployment's range failure.
            add_unread=False,
        )
    if turns is None:
        return replace(
            reading,
            mtd_turns=None,
            mtd_turns_note=reading.turns_note,
        )
    if turns.stale_age_seconds is not None:
        return _stale_or_unread_mtd(
            reading,
            cache_key=cache_key,
            turn_cache=turn_cache,
            source=reading.turns_source,
            reason=turns.stale_reason
            or "Turn reads are degraded; month-to-date spend skipped.",
            add_unread=False,
        )
    if not turns.complete:
        return _stale_or_unread_mtd(
            reading,
            cache_key=cache_key,
            turn_cache=turn_cache,
            source=reading.turns_source,
            reason="Range trace read reached its cap; month-to-date spend skipped.",
            add_unread=False,
        )
    return None


def _run_live_mtd_read(
    reading: DeploymentReading,
    window: MetricsWindow,
    readers: Readers,
    turn_cache: TurnReadingCache | None,
) -> DeploymentReading:
    month_start = _month_start_epoch(window.end_epoch)
    cache_key = f"mtd:{_iso(month_start)}"
    mtd_window = replace(window, prev_start_epoch=month_start, start_epoch=month_start)
    bucket = _mtd_bucket(window.end_epoch - month_start)
    assert readers.mtd_turns is not None
    try:
        doc = readers.mtd_turns(
            reading.deployment, _iso(month_start), window.end_iso, bucket
        )
    except (click.ClickException, GcpHttpError) as exc:
        return _stale_or_unread_mtd(
            reading,
            cache_key=cache_key,
            turn_cache=turn_cache,
            source=reading.turns_source,
            reason=_reason(exc),
            add_unread=True,
            allow_stale_fill=not _is_permission_or_auth_error(exc),
        )
    mtd = turn_reading(doc, mtd_window)
    if mtd is not None:
        if turn_cache is not None and reading.cache_resource:
            turn_cache.put(reading.deployment, reading.cache_resource, cache_key, mtd)
        return replace(reading, mtd_turns=mtd, mtd_turns_note=None)
    reason = _first_note(doc) or "No turns were read."
    if doc.get("complete") is False:
        # Budget exhaustion or page cap without a raised error is a skip, not an `unread` failure.
        doc_source = doc.get("source")
        source = (
            str(doc_source)
            if isinstance(doc_source, str) and doc_source
            else reading.turns_source
        )
        return _stale_or_unread_mtd(
            reading,
            cache_key=cache_key,
            turn_cache=turn_cache,
            source=source,
            reason=reason,
            add_unread=False,
        )
    return replace(reading, mtd_turns=None, mtd_turns_note=reason)


def _attach_mtd_readings(
    readings: Sequence[DeploymentReading],
    window: MetricsWindow,
    readers: Readers,
    turn_cache: TurnReadingCache | None,
) -> list[DeploymentReading]:
    """Phase 2: attach MTD spend after all Phase 1 range reads finish."""
    results: list[DeploymentReading | None] = [None] * len(readings)
    pending: list[tuple[int, DeploymentReading]] = []

    for idx, reading in enumerate(readings):
        resolved = _try_resolve_mtd_cheap(reading, window, readers, turn_cache)
        if resolved is not None:
            results[idx] = resolved
            continue
        pending.append((idx, reading))

    if pending:

        def _submit_mtd(
            pool: ThreadPoolExecutor, r: DeploymentReading
        ) -> Future[DeploymentReading]:
            ctx = contextvars.copy_context()
            return pool.submit(
                lambda: ctx.run(_run_live_mtd_read, r, window, readers, turn_cache)
            )

        with ThreadPoolExecutor(max_workers=min(_MAX_PARALLEL, len(pending))) as pool:
            futures: list[tuple[int, Future[DeploymentReading]]] = [
                (idx, _submit_mtd(pool, r)) for idx, r in pending
            ]
            for idx, fut in futures:
                results[idx] = fut.result()

    return [r for r in results if r is not None]


_TRAJECTORY_KIND_SOURCES = {"bq": "bigquery", "gs": "gcs", "file": "file"}


def _turns_source(resolved: ResolvedDeployment | ExtensionDeployment | None) -> str:
    """Source label for an unread turns failure, matching the deployment's configured reader."""
    if isinstance(resolved, ExtensionDeployment):
        return resolved.target
    if isinstance(resolved, ResolvedDeployment) and resolved.trajectories:
        try:
            parsed = parse_trajectory_source(resolved.trajectories)
        except InvalidTrajectorySourceError:
            return CLOUD_TRACE_SOURCE
        return _TRAJECTORY_KIND_SOURCES[parsed.kind]
    return CLOUD_TRACE_SOURCE


def turn_reading(doc: Mapping[str, Any], window: MetricsWindow) -> TurnReading | None:
    """The prior and current window from a `trace-series/v1` document aligned at the prior start.

    Its buckets step through the prior window, then this one; each window's
    totals merge its steps, and the current window's steps become the series.
    None when the document holds no step in the current window (nothing
    deployed or readable), or when a capped read counted no turn at all, which
    is not a measured zero.
    """
    raw = doc.get("buckets")
    buckets = [b for b in raw if isinstance(b, Mapping)] if isinstance(raw, list) else []
    stepped = sorted(
        ((start, b) for b in buckets if (start := _epoch(b.get("start"))) is not None),
        key=lambda item: item[0],
    )
    now = [(s, b) for s, b in stepped if window.start_epoch <= s < window.end_epoch]
    if not now:
        return None
    prev = [b for s, b in stepped if window.prev_start_epoch <= s < window.start_epoch]
    complete = doc.get("complete") is not False
    turns = sum(_int(b.get("turns")) for _, b in now)
    if not complete and turns == 0:
        return None
    has_tokens = doc.get("tokens") is True
    keep_prev = complete and bool(prev)
    now_buckets = [b for _, b in now]
    now_samples = [sample_from_bucket(b) for b in now_buckets]
    prev_samples = [sample_from_bucket(b) for b in prev] if keep_prev else []
    now_costs = [c for b in now_buckets if (c := _cost_usd(b)) is not None]
    now_active_costs = [
        c
        for b in now_buckets
        if _int(b.get("turns")) > 0 and (c := _cost_usd(b)) is not None
    ]
    # Unpriced active turns must never collapse to $0 from empty days' 0.0 buckets.
    has_now_cost = bool(now_active_costs) if turns > 0 else bool(now_costs)
    prev_turns = sum(_int(b.get("turns")) for b in prev) if keep_prev else None
    prev_costs = [c for b in prev if (c := _cost_usd(b)) is not None] if keep_prev else []
    prev_active_costs = (
        [c for b in prev if _int(b.get("turns")) > 0 and (c := _cost_usd(b)) is not None]
        if keep_prev
        else []
    )
    has_prev_cost = bool(prev_active_costs) if (prev_turns or 0) > 0 else bool(prev_costs)
    now_by_model: dict[str, float] = {}
    if has_now_cost:
        for b in now_buckets:
            raw_models = b.get("cost_by_model")
            if not isinstance(raw_models, Mapping):
                continue
            for m, raw_v in raw_models.items():
                if (
                    isinstance(m, str)
                    and m.strip()
                    and isinstance(raw_v, (int, float))
                    and not isinstance(raw_v, bool)
                    and math.isfinite(raw_v)
                    and raw_v > 0
                ):
                    key = normalize_model_name(m) or m.strip()
                    now_by_model[key] = now_by_model.get(key, 0.0) + float(raw_v)
    now_tokens_by_model: dict[str, int] = {}
    for b in now_buckets:
        raw_token_models = b.get("tokens_by_model")
        if not isinstance(raw_token_models, Mapping):
            continue
        for m, raw_t in raw_token_models.items():
            if (
                isinstance(m, str)
                and m.strip()
                and isinstance(raw_t, int)
                and not isinstance(raw_t, bool)
                and raw_t > 0
            ):
                key = normalize_model_name(m) or m.strip()
                now_tokens_by_model[key] = now_tokens_by_model.get(key, 0) + int(raw_t)
    cost_meta = doc.get("cost")
    cost_map = cost_meta if isinstance(cost_meta, Mapping) else {}
    now_cached = [c for b in now_buckets if (c := _cached_tokens(b)) is not None]
    has_cached = has_tokens and bool(now_cached)
    return TurnReading(
        source=str(doc.get("source") or CLOUD_TRACE_SOURCE),
        complete=complete,
        turns=turns,
        errors=sum(_int(b.get("errors")) for b in now_buckets),
        latency=merge_histograms(s.histogram for s in now_samples),
        tokens=sum(_tokens(b) for b in now_buckets) if has_tokens else None,
        previous_turns=prev_turns,
        previous_errors=sum(_int(b.get("errors")) for b in prev) if keep_prev else None,
        previous_latency=merge_histograms(s.histogram for s in prev_samples)
        if keep_prev
        else None,
        previous_tokens=sum(_tokens(b) for b in prev)
        if keep_prev and has_tokens
        else None,
        series=tuple(
            TurnBucket(
                start_epoch=s,
                turns=sample.turns,
                errors=_int(b.get("errors")),
                latency=sample.histogram,
                tokens=_tokens(b) if has_tokens else None,
                p95_ms=sample.p95_ms,
                cost_usd=_cost_usd(b),
                input_tokens=_int(b.get("input_tokens")) if has_tokens else None,
                output_tokens=_int(b.get("output_tokens")) if has_tokens else None,
                cached_tokens=_cached_tokens(b) if has_cached else None,
            )
            for (s, b), sample in zip(now, now_samples, strict=True)
        ),
        p95_ms=rollup_p95(now_samples),
        previous_p95_ms=rollup_p95(prev_samples) if keep_prev else None,
        cost_usd=sum(now_costs) if has_now_cost else None,
        previous_cost_usd=sum(prev_costs) if keep_prev and has_prev_cost else None,
        cost_source=str(cost_map["source"])
        if isinstance(cost_map.get("source"), str) and cost_map.get("source")
        else None,
        cost_fallback=cost_map.get("fallback") is True,
        priced_turns=_int(cost_map.get("priced_turns")),
        unpriced_turns=_int(cost_map.get("unpriced_turns")),
        cost_by_model=tuple(sorted(now_by_model.items())),
        unpriced_models=_clean_unpriced_models(cost_map.get("unpriced_models")),
        input_tokens=(
            sum(_int(b.get("input_tokens")) for b in now_buckets) if has_tokens else None
        ),
        output_tokens=(
            sum(_int(b.get("output_tokens")) for b in now_buckets) if has_tokens else None
        ),
        cached_tokens=sum(now_cached) if has_cached else None,
        tokens_by_model=tuple(sorted(now_tokens_by_model.items())),
    )


def build_fleet_metrics(
    window: MetricsWindow,
    scope: FleetScope,
    readings: Sequence[DeploymentReading],
    notes: Sequence[str] = (),
    eval_coverage: EvalCoverageReading | None = None,
) -> dict[str, Any]:
    """The `fleet-metrics/v1` document: fleet rollups by kind, then per-deployment values.

    When serving deployments exist, local-only readings are included in `agents[]`
    (labeled `local`) for per-agent surfaces but excluded from deployed fleet rollups.
    """
    serving_readings = [r for r in readings if r.deployment.target != "local"]
    local_readings = [r for r in readings if r.deployment.target == "local"]
    serving_in_scope = len({d.agent for d in scope.serving})
    rollup_readings = serving_readings if scope.serving else local_readings
    turns_in_scope = (
        serving_in_scope
        if scope.serving
        else (len({d.agent for d in scope.local_only}) if local_readings else 0)
    )
    shared = _shared_services(serving_readings)
    req_latency = _latency_p95(rollup_readings, serving_in_scope)
    turn_latency = _turn_latency_p95(rollup_readings, turns_in_scope)
    metrics = [
        _active_deployments(scope),
        _requests(rollup_readings, serving_in_scope),
        _error_rate(rollup_readings, serving_in_scope),
        req_latency,
        _turns(rollup_readings, turns_in_scope),
        _turn_error_rate(rollup_readings, turns_in_scope),
        turn_latency,
        _tokens_metric(rollup_readings, turns_in_scope),
        _spend_metric(rollup_readings, turns_in_scope),
        _spend_mtd_metric(rollup_readings, turns_in_scope),
    ]
    if eval_coverage is not None:
        metrics.append(_eval_coverage_metric(eval_coverage, scope))
    agents = [
        _agent_entry(r, shared, eval_coverage=eval_coverage)
        for r in sorted(readings, key=lambda r: r.deployment)
    ]
    unread = [u.to_dict() for r in readings for u in r.unread]
    if eval_coverage is not None:
        unread.extend(u.to_dict() for u in eval_coverage.unread)
    transient_turn_failures = len(
        {
            r.deployment.agent
            for r in rollup_readings
            if r.turns is None and r.turns_transient_failure
        }
    )
    all_notes = [*notes, *_turn_degradation_notes(rollup_readings)]
    doc: dict[str, Any] = {
        "schema": FLEET_METRICS_SCHEMA,
        "range": window.spec.range_id,
        "start": window.start_iso,
        "end": window.end_iso,
        "display_latency_id": _select_fleet_latency_id(
            turn_latency,
            req_latency,
            transient_turn_failures=transient_turn_failures,
        ),
        "metrics": metrics,
        "agents": agents,
        "notes": all_notes,
    }
    if unread:
        doc["unread"] = unread
    if any(
        (r.turns is not None and r.turns.stale_age_seconds is not None)
        or (r.mtd_turns is not None and r.mtd_turns.stale_age_seconds is not None)
        for r in rollup_readings
    ):
        doc["stale"] = True
    return doc


def _turn_degradation_notes(readings: Sequence[DeploymentReading]) -> list[str]:
    """Top-level notes for agents whose turn reads were stale-filled or unreadable."""
    out: list[str] = []
    stale_by_reason: dict[str, tuple[set[str], int]] = {}
    failed_by_reason: dict[str, set[str]] = {}
    for r in readings:
        if r.turns is not None and r.turns.stale_age_seconds is not None:
            reason = r.turns.stale_reason or "turn read unavailable"
            names, max_age = stale_by_reason.get(reason, (set(), 0))
            names.add(r.deployment.agent)
            stale_by_reason[reason] = (names, max(max_age, r.turns.stale_age_seconds))
        elif r.turns is None and r.turns_transient_failure and r.turns_note:
            failed_by_reason.setdefault(r.turns_note, set()).add(r.deployment.agent)
    for reason, (names, max_age) in stale_by_reason.items():
        count = len(names)
        noun = "agent" if count == 1 else "agents"
        out.append(
            f"{count} {noun} showing cached turn metrics from up to {_format_age(max_age)} ago ({reason})."
        )
    for reason, names in failed_by_reason.items():
        count = len(names)
        noun = "agent" if count == 1 else "agents"
        out.append(f"Could not read turns for {count} {noun}: {reason}")
    return out


def _select_fleet_latency_id(
    turn_metric: Mapping[str, Any],
    request_metric: Mapping[str, Any],
    *,
    transient_turn_failures: int = 0,
) -> Literal["turn_latency_p95", "latency_p95"]:
    """Hub rule for which latency metric represents the fleet honestly.

    Prefer turn latency when it covers at least as many agents as Cloud Monitoring
    request latency (ignoring transient partial turn-read failures so a quota dip
    never flips the card); fall back to Cloud Monitoring request latency when turn
    latency is unmeasured or structurally covers fewer agents.
    """
    turn_val = turn_metric.get("value")
    req_val = request_metric.get("value")
    turn_cov = (turn_metric.get("coverage") or {}).get("measured", 0)
    req_cov = (request_metric.get("coverage") or {}).get("measured", 0)
    if turn_val is not None and (
        req_val is None or turn_cov + transient_turn_failures >= req_cov
    ):
        return "turn_latency_p95"
    if req_val is not None:
        return "latency_p95"
    return "turn_latency_p95"


def _select_agent_latency_id(
    values: Mapping[str, Mapping[str, Any]],
) -> Literal["turn_latency_p95", "latency_p95"]:
    """Hub rule for one deployment's displayed latency: turn p95 if measured, else Cloud Monitoring request p95."""
    turn_val = (values.get(TURN_LATENCY_P95.id) or {}).get("value")
    req_val = (values.get(LATENCY_P95.id) or {}).get("value")
    if turn_val is not None:
        return "turn_latency_p95"
    if req_val is not None:
        return "latency_p95"
    return "turn_latency_p95"


# --- Fleet rollups, one per dictionary entry ---------------------------------


def _active_deployments(scope: FleetScope) -> dict[str, Any]:
    by_env: dict[str, set[str]] = {}
    for dep in scope.serving:
        by_env.setdefault(dep.env, set()).add(dep.agent)
    active = len({d.agent for d in scope.serving})
    breakdown = [
        {
            "key": env,
            "label": env,
            "value": len(names),
            "share": round(len(names) / active, 6) if active else None,
        }
        for env, names in sorted(by_env.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    listed = len(scope.listed_agents)
    metric = _metric(
        ACTIVE_DEPLOYMENTS,
        value=active,
        previous=None,
        basis=_basis("measured", CATALOG_SOURCE, "Deployments · Catalog"),
        measured=listed,
        in_scope=listed,
    )
    metric["breakdown"] = breakdown
    return metric


def _request_readings(
    readings: Sequence[DeploymentReading],
) -> tuple[list[DeploymentReading], list[RequestRollup]]:
    """Readings with request facts, and one rollup per distinct service."""
    with_requests = [r for r in readings if r.requests is not None]
    per_service: dict[str, RequestRollup] = {}
    for r in with_requests:
        if r.requests is not None:
            per_service.setdefault(r.service or repr(r.deployment), r.requests)
    return with_requests, list(per_service.values())


def _fleet_request_series(
    services: Sequence[RequestRollup], metric: MetricDef
) -> list[dict[str, Any]]:
    req_totals: dict[int, int] = {}
    err_totals: dict[int, int] = {}
    for svc in services:
        if not svc.series:
            continue
        for step in svc.series:
            req_totals[step.start_epoch] = (
                req_totals.get(step.start_epoch, 0) + step.requests
            )
            err_totals[step.start_epoch] = (
                err_totals.get(step.start_epoch, 0) + step.server_errors
            )
    if metric is ERROR_RATE:
        return [
            {
                "start": _iso(ep),
                "value": _round(metric, _ratio(err_totals[ep], req_totals[ep])),
            }
            for ep in sorted(req_totals)
        ]
    return [
        {"start": _iso(ep), "value": _round(metric, req_totals[ep])}
        for ep in sorted(req_totals)
    ]


def _requests(readings: Sequence[DeploymentReading], in_scope: int) -> dict[str, Any]:
    with_requests, services = _request_readings(readings)
    measured = [
        r for r in with_requests if r.requests and r.requests.requests is not None
    ]
    counted = [s for s in services if s.requests is not None]
    value = sum(s.requests or 0 for s in counted) if counted else None
    previous = (
        sum(s.previous_requests or 0 for s in counted)
        if counted and all(s.previous_requests is not None for s in counted)
        else None
    )
    metric = _metric(
        REQUESTS,
        value=value,
        previous=previous,
        basis=_request_basis(REQUESTS, bool(measured)),
        measured=_agents(measured),
        in_scope=in_scope,
    )
    series = _fleet_request_series(counted, REQUESTS)
    if series:
        metric["series"] = series
    return metric


def _error_rate(readings: Sequence[DeploymentReading], in_scope: int) -> dict[str, Any]:
    with_requests, services = _request_readings(readings)
    measured = [
        r
        for r in with_requests
        if r.requests
        and r.requests.requests is not None
        and r.requests.server_errors is not None
    ]
    counted = [
        s for s in services if s.requests is not None and s.server_errors is not None
    ]
    value = _ratio(
        sum(s.server_errors or 0 for s in counted), sum(s.requests or 0 for s in counted)
    )
    prev_counted = [
        s
        for s in counted
        if s.previous_requests is not None and s.previous_server_errors is not None
    ]
    previous = (
        _ratio(
            sum(s.previous_server_errors or 0 for s in prev_counted),
            sum(s.previous_requests or 0 for s in prev_counted),
        )
        if counted and len(prev_counted) == len(counted)
        else None
    )
    metric = _metric(
        ERROR_RATE,
        value=value,
        previous=previous,
        basis=_request_basis(ERROR_RATE, bool(measured)),
        measured=_agents(measured),
        in_scope=in_scope,
    )
    series = _fleet_request_series(counted, ERROR_RATE)
    if series:
        metric["series"] = series
    return metric


def _latency_p95(readings: Sequence[DeploymentReading], in_scope: int) -> dict[str, Any]:
    with_requests, services = _request_readings(readings)
    measured = [r for r in with_requests if r.requests and r.requests.latency_read]
    read = [s for s in services if s.latency_read]
    value = percentile(merge_histograms(s.latency for s in read), 95)
    previous = percentile(merge_histograms(s.previous_latency for s in read), 95)
    return _metric(
        LATENCY_P95,
        value=value,
        previous=previous,
        basis=_request_basis(LATENCY_P95, bool(measured)),
        measured=_agents(measured),
        in_scope=in_scope,
    )


def _turns(readings: Sequence[DeploymentReading], in_scope: int) -> dict[str, Any]:
    with_turns = _turn_readings(readings)
    value = sum(t.turns for _, t in with_turns) if with_turns else None
    previous = (
        sum(t.previous_turns or 0 for _, t in with_turns)
        if with_turns and all(t.previous_turns is not None for _, t in with_turns)
        else None
    )
    metric = _metric(
        TURNS,
        value=value,
        previous=previous,
        basis=_turn_basis(TURNS, [t for _, t in with_turns]),
        measured=_agents(r for r, _ in with_turns),
        in_scope=in_scope,
    )
    series = _fleet_turn_series(readings, TURNS)
    if series:
        metric["series"] = series
    return metric


def _turn_error_rate(
    readings: Sequence[DeploymentReading], in_scope: int
) -> dict[str, Any]:
    with_turns = _turn_readings(readings)
    value = _ratio(
        sum(t.errors for _, t in with_turns), sum(t.turns for _, t in with_turns)
    )
    previous = (
        _ratio(
            sum(t.previous_errors or 0 for _, t in with_turns),
            sum(t.previous_turns or 0 for _, t in with_turns),
        )
        if with_turns
        and all(
            t.previous_turns is not None and t.previous_errors is not None
            for _, t in with_turns
        )
        else None
    )
    metric = _metric(
        TURN_ERROR_RATE,
        value=value,
        previous=previous,
        basis=_turn_basis(TURN_ERROR_RATE, [t for _, t in with_turns]),
        measured=_agents(r for r, _ in with_turns),
        in_scope=in_scope,
    )
    series = _fleet_turn_series(readings, TURN_ERROR_RATE)
    if series:
        metric["series"] = series
    return metric


def _turn_latency_p95(
    readings: Sequence[DeploymentReading], in_scope: int
) -> dict[str, Any]:
    with_latency = [(r, t) for r, t in _turn_readings(readings) if t.has_latency]
    value = rollup_p95(
        LatencySample(t.turns, t.p95_ms, t.latency) for _, t in with_latency
    )
    previous = (
        rollup_p95(
            LatencySample(t.previous_turns or 0, t.previous_p95_ms, t.previous_latency)
            for _, t in with_latency
        )
        if with_latency and all(t.previous_turns is not None for _, t in with_latency)
        else None
    )
    return _metric(
        TURN_LATENCY_P95,
        value=value,
        previous=previous,
        basis=_turn_basis(TURN_LATENCY_P95, [t for _, t in with_latency]),
        measured=_agents(r for r, _ in with_latency),
        in_scope=in_scope,
    )


def _fleet_turn_series(
    readings: Sequence[DeploymentReading], metric: MetricDef
) -> list[dict[str, Any]]:
    if metric is TURN_ERROR_RATE:
        turn_totals: dict[int, int] = {}
        err_totals: dict[int, int] = {}
        for r in readings:
            t = r.turns
            if t is None or not t.series:
                continue
            for step in t.series:
                turn_totals[step.start_epoch] = (
                    turn_totals.get(step.start_epoch, 0) + step.turns
                )
                err_totals[step.start_epoch] = (
                    err_totals.get(step.start_epoch, 0) + step.errors
                )
        return [
            {
                "start": _iso(ep),
                "value": _round(metric, _ratio(err_totals[ep], turn_totals[ep])),
            }
            for ep in sorted(turn_totals)
        ]
    totals: dict[int, float] = {}
    for r in readings:
        t = r.turns
        if t is None or not t.series:
            continue
        for step in t.series:
            val: float | None = (
                step.cost_usd
                if metric is SPEND
                else (step.turns if metric is TURNS else step.tokens)
            )
            if val is None:
                continue
            totals[step.start_epoch] = totals.get(step.start_epoch, 0.0) + float(val)
    return [
        {"start": _iso(ep), "value": _round(metric, val)}
        for ep, val in sorted(totals.items())
    ]


def _token_breakdown(
    input_tokens: int | None,
    output_tokens: int | None,
    cached_tokens: int | None,
) -> list[dict[str, Any]]:
    if input_tokens is None or output_tokens is None:
        return []
    grand = input_tokens + output_tokens
    if grand <= 0:
        return []
    if cached_tokens is not None:
        cached = max(0, min(cached_tokens, input_tokens))
        uncached = input_tokens - cached
        rows = (
            ("uncached_input", "Uncached input", uncached),
            ("cached_input", "Cached input", cached),
            ("output", "Output", output_tokens),
        )
    else:
        rows = (
            ("input", "Input", input_tokens),
            ("output", "Output", output_tokens),
        )
    return [
        {
            "key": key,
            "label": label,
            "value": val,
            "share": round(val / grand, 6),
        }
        for key, label, val in rows
    ]


def _tokens_metric(
    readings: Sequence[DeploymentReading], in_scope: int
) -> dict[str, Any]:
    with_tokens = [(r, t) for r, t in _turn_readings(readings) if t.tokens is not None]
    value = sum(t.tokens or 0 for _, t in with_tokens) if with_tokens else None
    previous = (
        sum(t.previous_tokens or 0 for _, t in with_tokens)
        if with_tokens and all(t.previous_tokens is not None for _, t in with_tokens)
        else None
    )
    metric = _metric(
        TOKENS,
        value=value,
        previous=previous,
        basis=_turn_basis(TOKENS, [t for _, t in with_tokens], noun="Tokens"),
        measured=_agents(r for r, _ in with_tokens),
        in_scope=in_scope,
    )
    series = _fleet_turn_series(readings, TOKENS)
    if series:
        metric["series"] = series
    with_io = [
        t
        for _, t in with_tokens
        if t.input_tokens is not None and t.output_tokens is not None
    ]
    if with_io:
        in_sum = sum(t.input_tokens or 0 for t in with_io)
        out_sum = sum(t.output_tokens or 0 for t in with_io)
        active_io = [
            t for t in with_io if (t.input_tokens or 0) + (t.output_tokens or 0) > 0
        ]
        cached_arg = (
            sum(t.cached_tokens or 0 for t in active_io)
            if active_io and all(t.cached_tokens is not None for t in active_io)
            else None
        )
        breakdown = _token_breakdown(in_sum, out_sum, cached_arg)
        if breakdown:
            metric["breakdown"] = breakdown
    by_model_totals: dict[str, int] = {}
    for _, t in with_tokens:
        for model, tok in t.tokens_by_model:
            by_model_totals[model] = by_model_totals.get(model, 0) + tok
    if by_model_totals:
        metric["by_model"] = _token_model_breakdown(by_model_totals)
    return metric


def _token_model_breakdown(totals: Mapping[str, int]) -> list[dict[str, Any]]:
    items = sorted(
        ((m, v) for m, v in totals.items() if v > 0),
        key=lambda kv: (-kv[1], kv[0]),
    )
    grand = sum(v for _, v in items)
    return [
        {
            "key": model,
            "label": model,
            "value": int(val),
            "share": round(val / grand, 6) if grand > 0 else None,
        }
        for model, val in items
    ]


def _round_usd(value: float) -> float:
    """Round USD to 4 decimals without zeroing positive sub-cent model/agent spend."""
    rounded = round(value, 4)
    if rounded > 0 or value <= 0:
        return rounded
    rounded6 = round(value, 6)
    return rounded6 if rounded6 > 0 else float(f"{value:.4g}")


def _model_breakdown(totals: Mapping[str, float]) -> list[dict[str, Any]]:
    items = sorted(
        ((m, v) for m, v in totals.items() if v > 0),
        key=lambda kv: (-kv[1], kv[0]),
    )
    grand = sum(v for _, v in items)
    return [
        {
            "key": model,
            "label": model,
            "value": _round_usd(val),
            "share": round(val / grand, 6) if grand > 0 else None,
        }
        for model, val in items
    ]


def _clean_unpriced_models(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return ()
    return tuple(sorted({m.strip() for m in raw if isinstance(m, str) and m.strip()}))


def _unpriced_caveats(turns: Sequence[TurnReading]) -> list[str]:
    models = sorted({m for t in turns for m in t.unpriced_models if m})
    return [format_unpriced_models_caveat(models)] if models else []


def _spend_metric(readings: Sequence[DeploymentReading], in_scope: int) -> dict[str, Any]:
    with_spend = [(r, t) for r, t in _turn_readings(readings) if t.cost_usd is not None]
    value = sum(t.cost_usd or 0.0 for _, t in with_spend) if with_spend else None
    # Omit prior comparison when any turn went unpriced: partial coverage across windows skews the delta.
    previous = (
        sum(t.previous_cost_usd or 0.0 for _, t in with_spend)
        if with_spend
        and all(
            t.previous_cost_usd is not None and t.unpriced_turns == 0
            for _, t in with_spend
        )
        else None
    )
    if with_spend:
        basis = _spend_basis([t for _, t in with_spend])
    else:
        unpriced_notes = _unpriced_caveats([t for _, t in _turn_readings(readings)])
        basis = (
            _basis(
                "unmeasured", CLOUD_TRACE_SOURCE, "Spend · Cloud Trace", unpriced_notes
            )
            if unpriced_notes
            else _spend_basis([])
        )
    metric = _metric(
        SPEND,
        value=value,
        previous=previous,
        basis=basis,
        measured=_agents(r for r, _ in with_spend),
        in_scope=in_scope,
    )
    by_model_totals: dict[str, float] = {}
    for _, t in with_spend:
        for model, amt in t.cost_by_model:
            by_model_totals[model] = by_model_totals.get(model, 0.0) + amt
    if by_model_totals:
        metric["by_model"] = _model_breakdown(by_model_totals)
    series = _fleet_turn_series(readings, SPEND)
    if series:
        metric["series"] = series
    return metric


def _spend_mtd_metric(
    readings: Sequence[DeploymentReading], in_scope: int
) -> dict[str, Any]:
    with_mtd = [
        (r, r.mtd_turns)
        for r in readings
        if r.mtd_turns is not None and r.mtd_turns.cost_usd is not None
    ]
    value = sum(t.cost_usd or 0.0 for _, t in with_mtd) if with_mtd else None
    basis = _spend_basis([t for _, t in with_mtd], mtd=True)
    if not with_mtd:
        notes = list(
            dict.fromkeys(r.mtd_turns_note for r in readings if r.mtd_turns_note)
        )
        notes.extend(
            _unpriced_caveats([r.mtd_turns for r in readings if r.mtd_turns is not None])
        )
        if notes:
            basis = _basis(
                "unmeasured",
                CLOUD_TRACE_SOURCE,
                "Month to date · Cloud Trace",
                notes,
            )
    return _metric(
        SPEND_MTD,
        value=value,
        previous=None,
        basis=basis,
        measured=_agents(r for r, _ in with_mtd),
        in_scope=in_scope,
    )


def _eval_coverage_basis(
    window_days: int, *, measured: bool, caveats: Sequence[str] = ()
) -> dict[str, Any]:
    return _basis(
        "measured" if measured else "unmeasured",
        EVAL_SOURCE,
        f"Eval runs ({window_days}d passing)",
        caveats,
    )


def _eval_coverage_metric(
    reading: EvalCoverageReading, scope: FleetScope
) -> dict[str, Any]:
    in_scope = len(scope.listed_agents)
    measured_agents = [
        a for a in scope.listed_agents if reading.per_agent.get(a) is not None
    ]
    covered_agents = sum(1 for a in measured_agents if reading.per_agent.get(a) is True)
    value = covered_agents / len(measured_agents) if measured_agents else None
    caveats = (
        ()
        if measured_agents
        else (
            ("No listed agents in scope for eval coverage.",)
            if in_scope == 0
            else ("Could not read eval runs for listed agents.",)
        )
    )
    out = _metric(
        EVAL_COVERAGE,
        value=value,
        previous=None,
        basis=_eval_coverage_basis(
            reading.window_days, measured=bool(measured_agents), caveats=caveats
        ),
        measured=len(measured_agents),
        in_scope=in_scope,
    )
    # Emit compact passing-agent rows so every client surface shares the exact
    # Hub numerator without duplicating `per_agent` onto `doc["agents"]`.
    out["breakdown"] = [
        {"key": agent, "label": agent, "value": 1}
        for agent in sorted(measured_agents)
        if reading.per_agent.get(agent) is True
    ]
    # Point-in-time coverage has no prior-window trend.
    out.pop("previous_value", None)
    out.pop("delta", None)
    return out


def _eval_coverage_agent_value(
    reading: EvalCoverageReading, agent: str, env: str
) -> dict[str, Any]:
    if (agent, env) in reading.per_deployment:
        covered = reading.per_deployment[agent, env]
    else:
        covered = reading.per_agent.get(agent)
    if covered is None:
        return _agent_value(
            None,
            None,
            _eval_coverage_basis(reading.window_days, measured=False),
        )
    return _agent_value(
        1.0 if covered else 0.0,
        None,
        _eval_coverage_basis(reading.window_days, measured=True),
    )


def _spend_basis(turns: Sequence[TurnReading], *, mtd: bool = False) -> dict[str, Any]:
    if not turns:
        label = "Month to date · Cloud Trace" if mtd else "Spend · Cloud Trace"
        return _basis("unmeasured", CLOUD_TRACE_SOURCE, label)
    reported = all(t.cost_source == "reported" for t in turns)
    sources = sorted({t.source for t in turns})
    all_local = sources == ["local"]
    caveats: list[str] = []
    if any(t.cost_fallback for t in turns):
        caveats.append(SNAPSHOT_FALLBACK_CAVEAT)
    priced = sum(t.priced_turns for t in turns)
    unpriced = sum(t.unpriced_turns for t in turns)
    if unpriced > 0:
        caveats.append(f"{priced} of {priced + unpriced} turns priced.")
    caveats.extend(_unpriced_caveats(turns))
    if any(not t.complete for t in turns):
        caveats.append(TRACE_CAP_CAVEAT)
    caveats.extend(_stale_caveats(turns))
    if reported:
        src = sources[0] if len(sources) == 1 else "traces"
        label = "Reported · month to date" if mtd else "Reported · traces"
        return _basis("reported", src, label, caveats)
    src = "local" if all_local else "cloudbilling_catalog"
    label = "Estimated · month to date" if mtd else "Estimated · list price"
    return _basis("estimated", src, label, caveats)


def _stale_caveats(turns: Sequence[TurnReading]) -> list[str]:
    stale = [t for t in turns if t.stale_age_seconds is not None]
    if not stale:
        return []
    if len(turns) == 1:
        age = _format_age(stale[0].stale_age_seconds or 1)
        reason = stale[0].stale_reason
        return [
            f"Showing cached reading from {age} ago ({reason})."
            if reason
            else f"Showing cached reading from {age} ago."
        ]
    max_age = _format_age(max(t.stale_age_seconds or 1 for t in stale))
    noun = "agent" if len(stale) == 1 else "agents"
    return [f"{len(stale)} {noun} showing cached readings from up to {max_age} ago."]


def _turn_readings(
    readings: Sequence[DeploymentReading],
) -> list[tuple[DeploymentReading, TurnReading]]:
    return [(r, r.turns) for r in readings if r.turns is not None]


def _request_basis(metric: MetricDef, any_measured: bool) -> dict[str, Any]:
    return _basis(
        "measured" if any_measured else "unmeasured",
        CLOUD_MONITORING_SOURCE,
        "Requests · Cloud Monitoring",
        metric.caveats,
    )


def _turn_basis(
    metric: MetricDef, turns: Sequence[TurnReading], noun: str = "Turns"
) -> dict[str, Any]:
    sources = sorted({t.source for t in turns})
    source = sources[0] if len(sources) == 1 else "traces"
    where = _TRACE_SOURCE_LABELS.get(source, source) if len(sources) == 1 else "traces"
    if not turns:
        return _basis("unmeasured", CLOUD_TRACE_SOURCE, f"{noun} · Cloud Trace")
    capped = any(not t.complete for t in turns)
    stale_caveats = _stale_caveats(turns)
    return _basis(
        "estimated" if (capped or stale_caveats) else "measured",
        source,
        f"{noun} · {where}",
        (*metric.caveats, *((TRACE_CAP_CAVEAT,) if capped else ()), *stale_caveats),
    )


# --- Per-deployment values ----------------------------------------------------


def _agent_entry(
    reading: DeploymentReading,
    shared: Mapping[str, int],
    *,
    eval_coverage: EvalCoverageReading | None = None,
) -> dict[str, Any]:
    dep = reading.deployment
    values: dict[str, Any] = {}
    sharing = shared.get(reading.service or "", 1)
    share_note = (
        (f"Shares its service with {sharing - 1} other deployment(s) in scope.",)
        if sharing > 1
        else ()
    )
    req = reading.requests
    for metric in _REQUEST_METRICS:
        if req is None or not _request_measured(metric, req):
            values[metric.id] = _agent_value(
                None,
                None,
                _basis(
                    "unmeasured",
                    CLOUD_MONITORING_SOURCE,
                    "Requests · Cloud Monitoring",
                    _notes(reading.requests_note),
                ),
            )
            continue
        now, prev = _request_values(metric, req)
        values[metric.id] = _agent_value(
            _round(metric, now),
            _round(metric, prev),
            _basis(
                "measured",
                CLOUD_MONITORING_SOURCE,
                "Requests · Cloud Monitoring",
                (*metric.caveats, *share_note),
            ),
        )
    turns = reading.turns
    for metric in _TURN_METRICS:
        if turns is None or not _turn_measured(metric, turns):
            note = reading.turns_note
            if turns is not None and metric is TURN_LATENCY_P95:
                note = "Its trace source records no turn durations."
            elif turns is not None and metric is TOKENS:
                note = "Its trace source reports no token counts."
            elif turns is not None and metric is SPEND:
                note = "Its trace source has no priced turns."
            unmeasured_noun = (
                "Tokens"
                if metric is TOKENS
                else ("Spend" if metric is SPEND else "Turns")
            )
            caveats = (
                (*_notes(note), *_unpriced_caveats([turns]))
                if turns is not None and metric is SPEND
                else _notes(note)
            )
            values[metric.id] = _agent_value(
                None,
                None,
                _basis(
                    "unmeasured",
                    CLOUD_TRACE_SOURCE,
                    f"{unmeasured_noun} · Cloud Trace",
                    caveats,
                ),
            )
            continue
        now, prev = _turn_values(metric, turns)
        basis = (
            _spend_basis([turns])
            if metric is SPEND
            else _turn_basis(
                metric, [turns], noun="Tokens" if metric is TOKENS else "Turns"
            )
        )
        values[metric.id] = _agent_value(
            _round(metric, now),
            _round(metric, prev),
            basis,
        )
        if metric is SPEND and turns.cost_by_model:
            values[metric.id]["by_model"] = _model_breakdown(dict(turns.cost_by_model))
        if metric is TOKENS:
            token_bd = _token_breakdown(
                turns.input_tokens, turns.output_tokens, turns.cached_tokens
            )
            if token_bd:
                values[metric.id]["breakdown"] = token_bd
            if turns.tokens_by_model:
                values[metric.id]["by_model"] = _token_model_breakdown(
                    dict(turns.tokens_by_model)
                )
        if turns.series:
            values[metric.id]["series"] = [
                {
                    "start": _iso(step.start_epoch),
                    "value": _round(metric, _turn_step_value(metric, step)),
                }
                for step in turns.series
            ]
    mtd = reading.mtd_turns
    if mtd is None or mtd.cost_usd is None:
        mtd_note = (
            "Its trace source has no priced turns."
            if mtd is not None
            else reading.mtd_turns_note
        )
        mtd_caveats = (
            (*_notes(mtd_note), *_unpriced_caveats([mtd]))
            if mtd is not None
            else _notes(mtd_note)
        )
        values[SPEND_MTD.id] = _agent_value(
            None,
            None,
            _basis(
                "unmeasured",
                CLOUD_TRACE_SOURCE,
                "Month to date · Cloud Trace",
                mtd_caveats,
            ),
        )
    else:
        values[SPEND_MTD.id] = _agent_value(
            _round(SPEND_MTD, mtd.cost_usd),
            None,
            _spend_basis([mtd], mtd=True),
        )
    if eval_coverage is not None:
        values[EVAL_COVERAGE.id] = _eval_coverage_agent_value(
            eval_coverage, dep.agent, dep.env
        )
    entry: dict[str, Any] = {
        "agent": dep.agent,
        "env": dep.env,
        "target": dep.target,
        "display_latency_id": _select_agent_latency_id(values),
        "values": values,
    }
    if dep.has_tier:
        entry["tier"] = dep.tier
    if dep.order is not None:
        entry["order"] = dep.order
    return entry


def _request_measured(metric: MetricDef, req: RequestRollup) -> bool:
    if metric is LATENCY_P95:
        return req.latency_read
    if metric is ERROR_RATE:
        return req.requests is not None and req.server_errors is not None
    return req.requests is not None


def _request_values(
    metric: MetricDef, req: RequestRollup
) -> tuple[float | None, float | None]:
    if metric is REQUESTS:
        return req.requests, req.previous_requests
    if metric is ERROR_RATE:
        prev = (
            _ratio(req.previous_server_errors, req.previous_requests)
            if req.previous_server_errors is not None
            and req.previous_requests is not None
            else None
        )
        return _ratio(req.server_errors or 0, req.requests or 0), prev
    return percentile(req.latency, 95), percentile(req.previous_latency, 95)


def _turn_measured(metric: MetricDef, turns: TurnReading) -> bool:
    if metric is TURN_LATENCY_P95:
        return turns.has_latency
    if metric is TOKENS:
        return turns.tokens is not None
    if metric is SPEND:
        return turns.cost_usd is not None
    return True


def _turn_values(
    metric: MetricDef, turns: TurnReading
) -> tuple[float | None, float | None]:
    if metric is TURNS:
        return turns.turns, turns.previous_turns
    if metric is TURN_ERROR_RATE:
        prev = (
            _ratio(turns.previous_errors, turns.previous_turns)
            if turns.previous_errors is not None and turns.previous_turns is not None
            else None
        )
        return _ratio(turns.errors, turns.turns), prev
    if metric is TOKENS:
        return turns.tokens, turns.previous_tokens
    if metric is SPEND:
        prev = turns.previous_cost_usd if turns.unpriced_turns == 0 else None
        return turns.cost_usd, prev
    now_p95 = rollup_p95((LatencySample(turns.turns, turns.p95_ms, turns.latency),))
    prev_p95 = (
        rollup_p95(
            (
                LatencySample(
                    turns.previous_turns,
                    turns.previous_p95_ms,
                    turns.previous_latency,
                ),
            )
        )
        if turns.previous_turns is not None
        else None
    )
    return now_p95, prev_p95


def _turn_step_value(metric: MetricDef, step: TurnBucket) -> float | None:
    """One series point: the step's own count, ratio, total or exact/merged percentile."""
    if metric is TURNS:
        return step.turns
    if metric is TURN_ERROR_RATE:
        return _ratio(step.errors, step.turns)
    if metric is TOKENS:
        return step.tokens
    if metric is SPEND:
        return step.cost_usd
    return rollup_p95((LatencySample(step.turns, step.p95_ms, step.latency),))


# --- Shapes -------------------------------------------------------------------


def _metric(
    metric: MetricDef,
    *,
    value: float | None,
    previous: float | None,
    basis: dict[str, Any],
    measured: int,
    in_scope: int,
) -> dict[str, Any]:
    now = _round(metric, value)
    prev = _round(metric, previous)
    out: dict[str, Any] = {
        "id": metric.id,
        "label": metric.label,
        "unit": metric.unit,
        "kind": metric.kind,
        "value": now,
    }
    # A stock is as of now: it has no prior window to trend against.
    if metric.kind != "stock":
        out["previous_value"] = prev
        out["delta"] = (
            _round(metric, now - prev) if now is not None and prev is not None else None
        )
    out["basis"] = basis
    out["coverage"] = {"measured": measured, "in_scope": in_scope}
    if metric.source_id is not None and basis.get("source") != "local":
        out["source_id"] = metric.source_id
    return out


def _agent_value(
    value: float | None, previous: float | None, basis: dict[str, Any]
) -> dict[str, Any]:
    return {"value": value, "previous_value": previous, "basis": basis}


def _basis(
    kind: BasisKind, source: str, label: str, caveats: Sequence[str] = ()
) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": kind, "source": source, "label": label}
    if caveats:
        out["caveats"] = list(dict.fromkeys(caveats))
    return out


def _round(metric: MetricDef, value: float | None) -> float | None:
    if value is None:
        return None
    if metric.kind == "ratio":
        return round(value, 6)
    if metric.kind == "percentile":
        return round(value, 1)
    if metric.unit == "usd":
        return _round_usd(value)
    return round(value)


def _ratio(numerator: int | None, denominator: int | None) -> float | None:
    if numerator is None or not denominator:
        return None
    return numerator / denominator


def _agents(readings: Iterable[DeploymentReading]) -> int:
    return len({r.deployment.agent for r in readings})


def _shared_services(readings: Sequence[DeploymentReading]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in readings:
        if r.service:
            counts[r.service] = counts.get(r.service, 0) + 1
    return counts


def _notes(note: str | None) -> tuple[str, ...]:
    return (note,) if note else ()


def _reason(exc: click.ClickException | GcpHttpError) -> str:
    if isinstance(exc, click.ClickException):
        return exc.format_message()
    return exc.message


def _first_note(doc: Mapping[str, Any]) -> str | None:
    raw = doc.get("notes")
    if isinstance(raw, list):
        for note in raw:
            if isinstance(note, str) and note:
                return note
    return None


def _int(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return max(0, value)
    return 0


def _tokens(bucket: Mapping[str, Any]) -> int:
    return _int(bucket.get("input_tokens")) + _int(bucket.get("output_tokens"))


def _cached_tokens(bucket: Mapping[str, Any]) -> int | None:
    for key in ("cached_tokens", "cache_read_tokens"):
        val = bucket.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return max(0, val)
    return None


def _cost_usd(bucket: Mapping[str, Any]) -> float | None:
    value = bucket.get("cost_usd")
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    ):
        return float(value)
    return None


def _iso(epoch: int) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _epoch(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return int(parsed.timestamp())
