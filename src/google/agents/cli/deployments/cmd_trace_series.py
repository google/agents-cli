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

"""`agents-cli deployments trace-series`: a deployed agent's turns in time buckets (#155)."""

from __future__ import annotations

import contextvars
import datetime
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click

from google.agents.cli._json_output import CommandError, ErrorCode, json_error_boundary
from google.agents.cli._output import Console, emit
from google.agents.cli.deployments._atif import TurnSummary
from google.agents.cli.deployments._bq_trajectories import (
    Telemetry,
    bq_auth_error_code,
    ensure_location,
    series_buckets,
    series_cost_buckets,
    series_latency_buckets,
)
from google.agents.cli.deployments._cloud_trace import read_agent_traces
from google.agents.cli.deployments._cloud_trace_atif import (
    cloud_trace_cached_tokens,
    cloud_trace_to_summary_row,
    cloud_trace_token_usage,
    cloud_trace_turn_cost,
)
from google.agents.cli.deployments._file_trajectories import (
    MAX_FILE_OBJECTS,
    read_file_turns,
)
from google.agents.cli.deployments._gcp import (
    ExtensionDeployment,
    GcpClient,
    NotDeployedError,
    ResolvedDeployment,
    resolve_bigquery_billing_project,
    resolve_deployment,
)
from google.agents.cli.deployments._gcs_trajectories import (
    MAX_GCS_OBJECTS,
    read_gcs_turns,
)
from google.agents.cli.deployments._latency_histogram import (
    histogram_of,
    rollup_p95,
    sample_from_bucket,
)
from google.agents.cli.deployments._local_traces import (
    EVENTS_SUBDIR,
    LOCAL_ENV,
    CallUsage,
    recent_summaries,
    require_local_hub,
)
from google.agents.cli.deployments._served_traces import (
    owner_trace_list,
    served_trace_list,
)
from google.agents.cli.deployments._trajectory_store import (
    local_repo_root,
    resolve_telemetry,
    resolve_trajectory_source,
)
from google.agents.cli.deployments.cmd_traces import shared_trace_options
from google.agents.cli.deployments.pricing import (
    PRICING_METADATA_SOURCE,
    Price,
    normalize_model_name,
    price_of,
    price_usage,
    summarize_pricing,
)
from google.agents.cli.hub.record_check import TARGETS, is_extension_target

TRACE_SERIES_SCHEMA = "trace-series/v1"
DEFAULT_WINDOW = datetime.timedelta(hours=24)
DEFAULT_BUCKET = "1h"
ALIGN_EPOCH = "epoch"
ALIGN_SINCE = "since"
MIN_BUCKET_SECONDS = 60
MAX_BUCKETS = 1440
# Cloud Trace has no aggregation API: the series pages the trace list up to this many.
MAX_CLOUD_TRACES = 1000
# One ListTraces call costs 25 of the project's 300 read units a minute, so a chart
# reads one page; 250 runs is plenty for a chart, and the note says earlier buckets undercount.
CLOUD_TRACE_PAGES = 1
# Each local session file is read in full.
MAX_LOCAL_FILES = 200
# Extension traces hooks accept `--limit` up to 200.
MAX_EXTENSION_TRACES = 200
_BUCKET_RE = re.compile(r"^(\d+)([smhd])$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_ERROR_STATUSES = ("error", "agent_error", "failed")
_PLAIN_REFUSAL_RE = re.compile(r"[^\x00-\x1f\x7f/\\]{1,200}")
_DEFAULT_REFUSAL_NOTE = "This agent's traces are not shown to you."


@dataclass
class _Window:
    since: datetime.datetime
    until: datetime.datetime
    bucket_seconds: int
    # Seconds past the epoch grid the buckets start on: 0, or `since`'s own offset with `--align since`.
    offset: int = 0
    starts: list[datetime.datetime] = field(default_factory=list)


def parse_bucket(value: str) -> int:
    """Seconds in a bucket spelled `30s`, `5m`, `1h` or `1d`."""
    match = _BUCKET_RE.match(value.strip())
    if not match:
        raise click.BadParameter(
            f"'{value}' is not a duration like 5m, 1h or 1d.", param_hint="--bucket"
        )
    seconds = int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
    if seconds < MIN_BUCKET_SECONDS:
        raise click.BadParameter(
            f"Buckets are at least {MIN_BUCKET_SECONDS} seconds.", param_hint="--bucket"
        )
    return seconds


def series_window(
    since: str | None,
    until: str | None,
    bucket_seconds: int,
    now: datetime.datetime | None = None,
    align: str = ALIGN_EPOCH,
) -> _Window:
    """The bucket starts covering `[since, until)`: on whole buckets since the epoch, or from `since` itself."""
    end = _parse_time(until, "--until") if until else (now or _utcnow())
    start = _parse_time(since, "--since") if since else end - DEFAULT_WINDOW
    if start >= end:
        raise click.BadParameter("--since must be before --until.")
    offset = int(start.timestamp()) % bucket_seconds if align == ALIGN_SINCE else 0
    first = _floor(start, bucket_seconds, offset)
    count = math.ceil((end - first).total_seconds() / bucket_seconds)
    if count > MAX_BUCKETS:
        raise click.BadParameter(
            f"The window holds {count} buckets; the limit is {MAX_BUCKETS}. "
            "Use a larger --bucket or a shorter window.",
            param_hint="--bucket",
        )
    step = datetime.timedelta(seconds=bucket_seconds)
    return _Window(
        since=start,
        until=end,
        bucket_seconds=bucket_seconds,
        offset=offset,
        starts=[first + step * i for i in range(count)],
    )


@dataclass(frozen=True)
class SpendSlice:
    """Typed spend totals for a UTC-day range (such as MTD) from a series read."""

    source: str
    cost_usd: float | None
    cost_source: str | None
    cost_fallback: bool
    priced_calls: int
    unpriced_calls: int
    cost_by_model: tuple[tuple[str, float], ...]
    unpriced_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeploymentSeriesResult:
    """Typed result of `read_deployment_series`: wire document plus optional MTD spend slice."""

    doc: dict[str, Any]
    mtd_spend: SpendSlice | None = None


def read_deployment_series(
    client: GcpClient,
    *,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    fleet: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    billing_project: str | None = None,
    trajectories_override: str | None = None,
    since: str | None = None,
    until: str | None = None,
    bucket: str = DEFAULT_BUCKET,
    align: str = ALIGN_EPOCH,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    resolved: ResolvedDeployment | ExtensionDeployment | None = None,
    include_latency: bool = True,
    cost_only: bool = False,
    mtd_since_day: str | None = None,
) -> DeploymentSeriesResult:
    """Read a deployment's turns per bucket plus an optional UTC-day MTD `SpendSlice`."""
    window = series_window(since, until, parse_bucket(bucket), align=align)
    notes: list[str] = []
    if env == LOCAL_ENV:
        require_local_hub()
        return DeploymentSeriesResult(
            _local_series(agent, window, cwd, user_config_dir, notes)
        )
    if target and is_extension_target(target):
        if not agent:
            raise click.UsageError("--agent is required with an extension --target.")
        return DeploymentSeriesResult(
            _extension_owner_series(
                agent=agent,
                env=env,
                target=target,
                fleet=fleet,
                window=window,
                notes=notes,
            )
        )
    if resolved is None:
        from google.agents.cli.hub.fleet_snapshot import current_fleet_snapshot

        active = current_fleet_snapshot()
        can_use_snapshot = (
            active is not None
            and agent is not None
            and env is not None
            and project is None
            and region is None
            and target is None
        )

        def _resolve() -> ResolvedDeployment | ExtensionDeployment:
            return resolve_deployment(
                client,
                agent=agent,
                env=env,
                project=project,
                region=region,
                target=target,
                resource=resource,
                catalog_project=catalog_project,
                cwd=cwd,
                user_config_dir=user_config_dir,
                notes=notes,
            )

        try:
            if (
                can_use_snapshot
                and active is not None
                and agent is not None
                and env is not None
            ):
                resolved = active.resolve_deployment(
                    agent,
                    env,
                    catalog_project=catalog_project,
                    resource=resource,
                    loader=_resolve,
                )
            else:
                resolved = _resolve()
        except NotDeployedError as exc:
            doc = _series_doc(exc.agent, exc.env, "local", window, [], has_tokens=False)
            doc["buckets"] = []
            doc["notes"] = [*notes, f"{exc.note}."]
            return DeploymentSeriesResult(doc)
    if isinstance(resolved, ExtensionDeployment):
        return DeploymentSeriesResult(
            _extension_deployment_series(
                client,
                resolved,
                catalog_project=catalog_project,
                project=project,
                window=window,
                notes=notes,
            )
        )
    source = resolve_trajectory_source(resolved, trajectories_override)
    if source is not None:
        if source.kind == "gs":
            return DeploymentSeriesResult(
                _gcs_series(client, resolved, source.uri, window, notes)
            )
        if source.kind == "file":
            return DeploymentSeriesResult(
                _file_series(resolved, source.uri, window, notes)
            )
        eff_billing = resolve_bigquery_billing_project(
            explicit_billing_project=billing_project,
            env_project=resolved.project,
            user_config_dir=user_config_dir,
        )
        tel = resolve_telemetry(resolved, source, billing_project=eff_billing)
        return _bigquery_series(
            client,
            resolved=resolved,
            tel=tel,
            window=window,
            notes=notes,
            include_latency=include_latency,
            cost_only=cost_only,
            mtd_since_day=mtd_since_day,
        )
    return DeploymentSeriesResult(_cloud_trace_series(client, resolved, window, notes))


def deployment_trace_series(
    client: GcpClient,
    *,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    fleet: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    billing_project: str | None = None,
    trajectories_override: str | None = None,
    since: str | None = None,
    until: str | None = None,
    bucket: str = DEFAULT_BUCKET,
    align: str = ALIGN_EPOCH,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    resolved: ResolvedDeployment | ExtensionDeployment | None = None,
    include_latency: bool = True,
    cost_only: bool = False,
) -> dict[str, Any]:
    """Count a deployment's turns per bucket from the same source `deployments traces` reads."""
    return read_deployment_series(
        client,
        agent=agent,
        env=env,
        project=project,
        region=region,
        target=target,
        fleet=fleet,
        resource=resource,
        catalog_project=catalog_project,
        billing_project=billing_project,
        trajectories_override=trajectories_override,
        since=since,
        until=until,
        bucket=bucket,
        align=align,
        cwd=cwd,
        user_config_dir=user_config_dir,
        resolved=resolved,
        include_latency=include_latency,
        cost_only=cost_only,
    ).doc


_DEFAULT_DEPLOYMENT_TRACE_SERIES = deployment_trace_series


def _local_series(
    agent: str | None,
    window: _Window,
    cwd: Path | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> dict[str, Any]:
    root = local_repo_root(agent, cwd, user_config_dir, notes)
    turns: list[TurnSummary] = []
    used_prices: list[Price] = []
    unpriced_models: set[str] = set()
    complete = True
    if root is None:
        notes.append(f"No local repo found for {agent or 'this directory'}.")
    else:
        # A file is written to until its last turn ends, so its mtime bounds every turn in it.
        found, complete = recent_summaries(root, window.starts[0], MAX_LOCAL_FILES, notes)
        for s in found:
            for t in s.turns:
                turn_by_model: dict[str, float] = {}
                turn_tokens_by_model: dict[str, int] = {}
                if window.starts[0] <= t.start < window.until:
                    turn_cost, priced = _price_local_calls(
                        t.calls,
                        used_prices,
                        by_model=turn_by_model,
                        unpriced_models=unpriced_models,
                        tokens_by_model=turn_tokens_by_model,
                    )
                else:
                    turn_cost, priced = None, False
                turns.append(
                    TurnSummary(
                        start=t.start,
                        error=t.error,
                        duration_ms=int((t.end - t.start).total_seconds() * 1000),
                        input_tokens=t.input_tokens,
                        output_tokens=t.output_tokens,
                        cached_tokens=t.cached_tokens,
                        cost_usd=turn_cost,
                        priced=priced,
                        cost_by_model=turn_by_model or None,
                        tokens_by_model=turn_tokens_by_model or None,
                    )
                )
        if not complete:
            notes.append(
                f"Read the newest {MAX_LOCAL_FILES} session files; earlier buckets undercount."
            )
    in_window = _turns_in_window(turns, window)
    priced_turns = sum(1 for t in in_window if t.priced)
    unpriced_turns = len(in_window) - priced_turns
    doc = _series_doc(
        agent or (root.name if root else "unknown"),
        LOCAL_ENV,
        "local",
        window,
        _bucketize(turns, window, has_tokens=True, has_cost=root is not None),
        has_tokens=True,
        cost=_catalog_cost_meta(
            priced_turns,
            unpriced_turns,
            used_prices,
            unpriced_models=unpriced_models,
        ),
    )
    doc["complete"] = complete
    if root is not None:
        doc["location"] = {
            "kind": "local",
            "uri": "/".join(EVENTS_SUBDIR),
        }
    if notes:
        doc["notes"] = notes
    return doc


def _raise_bq_series_error(err_notes: Sequence[str], fallback: str) -> None:
    """Raise a typed CommandError on BigQuery 401/403 so callers never stale-fill."""
    reason = " ".join(err_notes) if err_notes else fallback
    auth_code = bq_auth_error_code(err_notes)
    if auth_code == "not_signed_in":
        raise CommandError(ErrorCode.NOT_SIGNED_IN, reason)
    if auth_code == "forbidden":
        raise CommandError(ErrorCode.FORBIDDEN, reason)
    raise click.ClickException(reason)


def _bigquery_series(
    client: GcpClient,
    *,
    resolved: ResolvedDeployment,
    tel: Telemetry,
    window: _Window,
    notes: list[str],
    include_latency: bool = True,
    cost_only: bool = False,
    mtd_since_day: str | None = None,
) -> DeploymentSeriesResult:
    bq_notes: list[str] = []
    if not ensure_location(client, tel, bq_notes):
        _raise_bq_series_error(
            bq_notes,
            f"Could not read trajectories for '{resolved.agent}' from {tel.uri}.",
        )

    if cost_only:
        cost_notes: list[str] = []
        series_cost = series_cost_buckets(
            client,
            tel,
            start=window.starts[0],
            until=window.until,
            bucket_seconds=window.bucket_seconds,
            offset=window.offset,
            notes=cost_notes,
        )
        if series_cost is None and bq_auth_error_code(cost_notes) is not None:
            _raise_bq_series_error(
                [*bq_notes, *cost_notes],
                f"Could not read trajectories for '{resolved.agent}' from {tel.uri}.",
            )
        notes.extend(bq_notes)
        notes.extend(cost_notes)
        sums: Mapping[int, Mapping[str, int]] = (
            {
                epoch: {
                    "turns": cb.priced_calls + cb.unpriced_calls,
                    "errors": 0,
                }
                for epoch, cb in series_cost.buckets.items()
            }
            if series_cost is not None
            else {}
        )
        series_latency = None
    else:
        sum_notes: list[str] = []
        sums_result = series_buckets(
            client,
            tel,
            start=window.starts[0],
            until=window.until,
            bucket_seconds=window.bucket_seconds,
            offset=window.offset,
            notes=sum_notes,
        )
        if sums_result is None:
            _raise_bq_series_error(
                [*bq_notes, *sum_notes],
                f"Could not read trajectories for '{resolved.agent}' from {tel.uri}.",
            )
            raise AssertionError("unreachable")  # pragma: no cover
        sums = sums_result
        notes.extend(bq_notes)
        notes.extend(sum_notes)
        has_turns = any(s.get("turns", 0) > 0 for s in sums.values())
        if tel.table_name:
            # Explicit 3-part ATIF-E / 0004-D tables query cost directly; latency histograms need `agent_events`.
            series_cost = series_cost_buckets(
                client,
                tel,
                start=window.starts[0],
                until=window.until,
                bucket_seconds=window.bucket_seconds,
                offset=window.offset,
                notes=notes,
            )
            series_latency = None
        elif include_latency and has_turns:
            cost_notes = []
            lat_notes: list[str] = []
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_cost = pool.submit(
                    lambda ctx: ctx.run(
                        series_cost_buckets,
                        client,
                        tel,
                        start=window.starts[0],
                        until=window.until,
                        bucket_seconds=window.bucket_seconds,
                        offset=window.offset,
                        notes=cost_notes,
                    ),
                    contextvars.copy_context(),
                )
                f_lat = pool.submit(
                    lambda ctx: ctx.run(
                        series_latency_buckets,
                        client,
                        tel,
                        start=window.starts[0],
                        until=window.until,
                        bucket_seconds=window.bucket_seconds,
                        offset=window.offset,
                        notes=lat_notes,
                    ),
                    contextvars.copy_context(),
                )
                series_cost = f_cost.result()
                raw_latency = f_lat.result()
            notes.extend(cost_notes)
            if series_cost is not None:
                notes.extend(lat_notes)
                series_latency = raw_latency
            else:
                series_latency = None
        else:
            series_cost = series_cost_buckets(
                client,
                tel,
                start=window.starts[0],
                until=window.until,
                bucket_seconds=window.bucket_seconds,
                offset=window.offset,
                notes=notes,
            )
            series_latency = None
    priced_turns = 0
    unpriced_turns = 0
    buckets: list[dict[str, Any]] = []
    for start in window.starts:
        epoch = int(start.timestamp())
        summary = sums.get(epoch, {})
        turns = summary.get("turns", 0)
        if series_cost is None:
            cost_usd: float | None = None
            unpriced_turns += turns
        else:
            cb = series_cost.buckets.get(epoch)
            priced_calls = cb.priced_calls if cb else 0
            unpriced_calls = cb.unpriced_calls if cb else 0
            if cb is not None and priced_calls > 0:
                cost_usd = round(cb.cost_usd, 6)
            elif turns > 0 or unpriced_calls > 0:
                cost_usd = None
            else:
                cost_usd = 0.0
            if turns > 0:
                if priced_calls > 0 and unpriced_calls == 0:
                    priced_turns += turns
                elif priced_calls == 0:
                    unpriced_turns += turns
                else:
                    total_calls = priced_calls + unpriced_calls
                    unpriced = max(
                        1, min(turns, round(turns * unpriced_calls / total_calls))
                    )
                    unpriced_turns += unpriced
                    priced_turns += turns - unpriced
        lb = series_latency.get(epoch) if series_latency is not None else None
        bucket_doc: dict[str, Any] = {
            "start": _iso(start),
            "turns": 0,
            "errors": 0,
            "p50_ms": lb.p50_ms if lb is not None else None,
            "p95_ms": lb.p95_ms if lb is not None else None,
            "input_tokens": 0,
            "output_tokens": 0,
            "sessions": 0,
            **summary,
            "cost_usd": cost_usd,
        }
        if lb is not None and lb.histogram is not None:
            bucket_doc["latency_histogram"] = lb.histogram.to_dict()
        if series_cost is not None:
            cb_bucket = series_cost.buckets.get(epoch)
            bucket_doc["cached_tokens"] = (
                cb_bucket.cached_tokens if cb_bucket is not None else 0
            )
            if cb_bucket is not None:
                if cb_bucket.by_model:
                    bucket_doc["cost_by_model"] = {
                        m: _round_usd(v)
                        for m, v in sorted(cb_bucket.by_model.items())
                        if v > 0
                    }
                if cb_bucket.tokens_by_model:
                    bucket_doc["tokens_by_model"] = {
                        m: v
                        for m, v in sorted(cb_bucket.tokens_by_model.items())
                        if v > 0
                    }
        buckets.append(bucket_doc)
    mtd_spend: SpendSlice | None = None
    if mtd_since_day is not None and series_cost is not None:
        mtd_cost = 0.0
        mtd_priced = 0
        mtd_unpriced = 0
        mtd_models: dict[str, float] = {}
        for day_key, cb in series_cost.by_utc_day.items():
            if day_key >= mtd_since_day:
                mtd_cost += cb.cost_usd
                mtd_priced += cb.priced_calls
                mtd_unpriced += cb.unpriced_calls
                for m, v in cb.by_model.items():
                    if v > 0:
                        mtd_models[m] = mtd_models.get(m, 0.0) + v
        mtd_cost_usd: float | None = (
            round(mtd_cost, 6) if mtd_priced > 0 else (None if mtd_unpriced > 0 else 0.0)
        )
        cost_meta = _catalog_cost_meta(
            mtd_priced,
            mtd_unpriced,
            series_cost.prices,
            unpriced_models=series_cost.unpriced_models,
            reported_calls=series_cost.reported_calls,
        )
        mtd_spend = SpendSlice(
            source="bigquery",
            cost_usd=mtd_cost_usd,
            cost_source=str(cost_meta["source"])
            if cost_meta and isinstance(cost_meta.get("source"), str)
            else None,
            cost_fallback=bool(cost_meta.get("fallback")) if cost_meta else False,
            priced_calls=mtd_priced,
            unpriced_calls=mtd_unpriced,
            cost_by_model=tuple(
                (m, _round_usd(v)) for m, v in sorted(mtd_models.items()) if v > 0
            ),
            unpriced_models=series_cost.unpriced_models,
        )
    doc = _series_doc(
        resolved.agent,
        resolved.env,
        "bigquery",
        window,
        buckets,
        has_tokens=True,
        cost=_catalog_cost_meta(
            priced_turns,
            unpriced_turns,
            series_cost.prices if series_cost is not None else (),
            unpriced_models=series_cost.unpriced_models
            if series_cost is not None
            else (),
            reported_calls=series_cost.reported_calls if series_cost is not None else 0,
        ),
    )
    doc["location"] = {"kind": "bigquery", "uri": tel.uri}
    if notes:
        doc["notes"] = notes
    return DeploymentSeriesResult(doc, mtd_spend)


def _cloud_trace_series(
    client: GcpClient,
    resolved: ResolvedDeployment,
    window: _Window,
    notes: list[str],
) -> dict[str, Any]:
    found = read_agent_traces(
        client,
        resolved,
        since=_iso(window.starts[0]),
        until=_iso(window.until),
        limit=MAX_CLOUD_TRACES,
        background=True,
        max_pages=CLOUD_TRACE_PAGES,
    )
    turns: list[TurnSummary] = []
    used_prices: list[Price] = []
    unpriced_models: set[str] = set()
    for trace in found.traces:
        row = cloud_trace_to_summary_row(trace)
        start = _parse_optional_time(row.get("start"))
        if start is None:
            continue
        input_tokens, output_tokens = cloud_trace_token_usage(trace)
        cached_tokens = cloud_trace_cached_tokens(trace)
        turn_by_model: dict[str, float] = {}
        turn_tokens_by_model: dict[str, int] = {}
        if window.starts[0] <= start < window.until:
            turn_cost, priced, rates = cloud_trace_turn_cost(
                trace,
                fallback_start=start,
                by_model=turn_by_model,
                unpriced_models=unpriced_models,
                tokens_by_model=turn_tokens_by_model,
            )
            used_prices.extend(rates)
        else:
            turn_cost, priced = None, False
        turns.append(
            TurnSummary(
                start=start,
                error=row["status"] == "error",
                duration_ms=row.get("duration_ms"),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                cost_usd=turn_cost,
                priced=priced,
                cost_by_model=turn_by_model or None,
                tokens_by_model=turn_tokens_by_model or None,
            )
        )
    complete = found.next_page_token is None and not found.budget_reached
    if found.budget_reached:
        notes.append(
            f"Cloud Trace read budget reached; counted the newest {len(turns)} runs."
            if turns
            else "Cloud Trace read budget reached; no runs read yet, try again in a minute."
        )
    elif not complete:
        notes.append(
            f"Read the newest {len(turns)} agent runs from Cloud Trace (one page of "
            f"up to 250 traces, at most {MAX_CLOUD_TRACES} runs); earlier buckets undercount. "
            "Run `agents-cli infra` for BigQuery "
            "trajectories, which aggregate the whole window."
        )

    has_tokens = any(
        t.input_tokens is not None or t.output_tokens is not None for t in turns
    )
    if turns and not has_tokens:
        notes.append(
            "No span in the window reports gen_ai.usage token counts; token sums are null."
        )
    in_window = _turns_in_window(turns, window)
    has_cost = any(t.cost_usd is not None for t in in_window)
    priced_turns = sum(1 for t in in_window if t.priced)
    unpriced_turns = len(in_window) - priced_turns
    doc = _series_doc(
        resolved.agent,
        resolved.env,
        "cloud_trace",
        window,
        _bucketize(turns, window, has_tokens=has_tokens, has_cost=has_cost),
        has_tokens=has_tokens,
        cost=_catalog_cost_meta(
            priced_turns,
            unpriced_turns,
            used_prices,
            unpriced_models=unpriced_models,
        ),
    )
    doc["complete"] = complete
    doc["location"] = {
        "kind": "cloud_trace",
        "uri": f"https://console.cloud.google.com/traces/list?project={resolved.project}",
    }
    if notes:
        doc["notes"] = notes
    return doc


def _gcs_series(
    client: GcpClient,
    resolved: ResolvedDeployment,
    gs_uri: str,
    window: _Window,
    notes: list[str],
) -> dict[str, Any]:
    read = read_gcs_turns(
        client,
        billing_project=resolved.project,
        gs_uri=gs_uri,
        start=window.starts[0],
        until=window.until,
        max_objects=MAX_GCS_OBJECTS,
    )
    all_notes = [*notes, *read.notes]
    turns = read.turns
    has_tokens = any(
        t.input_tokens is not None or t.output_tokens is not None for t in turns
    )
    in_window_turns = _turns_in_window(turns, window)
    has_cost = any(t.cost_usd is not None for t in in_window_turns)
    out = _series_doc(
        resolved.agent,
        resolved.env,
        "gcs",
        window,
        _bucketize(turns, window, has_tokens=has_tokens, has_cost=has_cost),
        has_tokens=has_tokens,
        cost=_gcs_cost_meta(in_window_turns),
    )
    out["complete"] = read.complete
    out["location"] = {"kind": "gcs", "uri": gs_uri}
    if all_notes:
        out["notes"] = all_notes
    return out


def _file_series(
    resolved: ResolvedDeployment,
    file_uri: str,
    window: _Window,
    notes: list[str],
) -> dict[str, Any]:
    read = read_file_turns(
        file_uri=file_uri,
        start=window.starts[0],
        until=window.until,
        max_files=MAX_FILE_OBJECTS,
    )
    all_notes = [*notes, *read.notes]
    turns = read.turns
    has_tokens = any(
        t.input_tokens is not None or t.output_tokens is not None for t in turns
    )
    in_window_turns = _turns_in_window(turns, window)
    has_cost = any(t.cost_usd is not None for t in in_window_turns)
    out = _series_doc(
        resolved.agent,
        resolved.env,
        "file",
        window,
        _bucketize(turns, window, has_tokens=has_tokens, has_cost=has_cost),
        has_tokens=has_tokens,
        cost=_gcs_cost_meta(in_window_turns, default_source="file"),
    )
    out["complete"] = read.complete
    out["location"] = {"kind": "local", "uri": file_uri}
    if all_notes:
        out["notes"] = all_notes
    return out


def _extension_owner_series(
    *,
    agent: str,
    env: str | None,
    target: str,
    fleet: str | None,
    window: _Window,
    notes: Sequence[str],
) -> dict[str, Any]:
    answer = owner_trace_list(
        agent,
        target,
        fleet,
        since=_iso(window.starts[0]),
        until=_iso(window.until),
        limit=MAX_EXTENSION_TRACES,
    )
    source = answer.extension or target
    if answer.doc is not None:
        return _extension_series_from_list(
            agent=agent,
            env=env,
            source=source,
            listed=answer.doc,
            window=window,
            notes=notes,
        )
    if answer.refused is not None:
        reason = _plain_refusal(answer.refused)
    elif answer.failed:
        reason = f"Extension {source} could not read traces for {agent}."
    else:
        reason = f"No traces available from extension {source} for {agent}."
    return _empty_extension_series(agent, env, source, window, [*notes, reason])


def _extension_deployment_series(
    client: GcpClient,
    resolved: ExtensionDeployment,
    *,
    catalog_project: str | None,
    project: str | None,
    window: _Window,
    notes: Sequence[str],
) -> dict[str, Any]:
    served = served_trace_list(
        client,
        resolved.agent,
        catalog_project=catalog_project,
        project=project,
        since=_iso(window.starts[0]),
        until=_iso(window.until),
        limit=MAX_EXTENSION_TRACES,
        extension_deployment=resolved,
    )
    source = served.extension or resolved.target
    all_notes = [*notes, *served.notes]
    if served.doc is not None:
        return _extension_series_from_list(
            agent=resolved.agent,
            env=resolved.env,
            source=source,
            listed=served.doc,
            window=window,
            notes=all_notes,
        )
    if not served.notes:
        all_notes.append(
            f"No traces available from extension {source} for {resolved.agent}."
        )
    return _empty_extension_series(
        resolved.agent, resolved.env, source, window, all_notes
    )


def _extension_series_from_list(
    *,
    agent: str,
    env: str | None,
    source: str,
    listed: Mapping[str, Any],
    window: _Window,
    notes: Sequence[str],
) -> dict[str, Any]:
    raw_traces = listed.get("traces")
    rows = raw_traces if isinstance(raw_traces, list) else []
    turns: list[TurnSummary] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        start = _parse_optional_time(row.get("start"))
        if start is None:
            continue
        raw_dur = row.get("duration_ms")
        duration_ms = (
            raw_dur
            if isinstance(raw_dur, int) and not isinstance(raw_dur, bool) and raw_dur >= 0
            else None
        )
        status = str(row.get("status") or "").lower()
        turns.append(
            TurnSummary(
                start=start,
                error=status in _ERROR_STATUSES,
                duration_ms=duration_ms,
            )
        )
    complete = len(rows) < MAX_EXTENSION_TRACES
    all_notes = list(notes)
    for note in listed.get("notes") or []:
        if isinstance(note, str) and note:
            all_notes.append(note)
    if not complete:
        all_notes.append(
            f"Read the newest {MAX_EXTENSION_TRACES} traces from extension {source}; "
            "earlier buckets undercount."
        )
    doc = _series_doc(
        agent,
        env,
        source,
        window,
        _bucketize(turns, window, has_tokens=False, has_cost=False),
        has_tokens=False,
    )
    doc["complete"] = complete
    if all_notes:
        doc["notes"] = all_notes
    return doc


def _empty_extension_series(
    agent: str,
    env: str | None,
    source: str,
    window: _Window,
    notes: Sequence[str],
) -> dict[str, Any]:
    doc = _series_doc(agent, env, source, window, [], has_tokens=False)
    if notes:
        doc["notes"] = list(notes)
    return doc


def _plain_refusal(message: str) -> str:
    ok = (
        _PLAIN_REFUSAL_RE.fullmatch(message)
        and "agents-cli" not in message
        and "://" not in message
    )
    return message if ok else _DEFAULT_REFUSAL_NOTE


def _round_usd(value: float) -> float:
    """Round USD to 6 decimals without collapsing tiny positive amounts to 0.0."""
    rounded = round(value, 6)
    return rounded if rounded > 0 or value <= 0 else float(f"{value:.4g}")


def _price_local_calls(
    calls: Sequence[CallUsage],
    used_prices: list[Price],
    *,
    by_model: dict[str, float] | None = None,
    unpriced_models: set[str] | None = None,
    tokens_by_model: dict[str, int] | None = None,
) -> tuple[float | None, bool]:
    if not calls:
        return None, False
    total = 0.0
    priced_any = False
    all_priced = True
    for call in calls:
        model_key = (
            (normalize_model_name(call.model) or call.model.strip()) if call.model else ""
        )
        if tokens_by_model is not None and model_key:
            call_tokens = call.prompt + call.output
            if call_tokens > 0:
                tokens_by_model[model_key] = (
                    tokens_by_model.get(model_key, 0) + call_tokens
                )
        rate = price_of(call.model, call.utc_day) if call.model else None
        if rate is None:
            all_priced = False
            if unpriced_models is not None and call.model:
                model_key = normalize_model_name(call.model) or call.model
                if model_key:
                    unpriced_models.add(model_key)
            continue
        call_cost = price_usage(call.to_token_usage(), rate).total_usd
        total += call_cost
        if by_model is not None and model_key and call_cost > 0:
            by_model[model_key] = by_model.get(model_key, 0.0) + call_cost
        priced_any = True
        used_prices.append(rate)
    return (total if priced_any else None), (priced_any and all_priced)


def _turns_in_window(turns: Iterable[TurnSummary], window: _Window) -> list[TurnSummary]:
    return [t for t in turns if window.starts[0] <= t.start < window.until]


def _catalog_cost_meta(
    priced_turns: int,
    unpriced_turns: int,
    prices: Iterable[Price],
    *,
    unpriced_models: Iterable[str] = (),
    reported_calls: int = 0,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "priced_turns": priced_turns,
        "unpriced_turns": unpriced_turns,
    }
    clean_unpriced = sorted(
        {m.strip() for m in unpriced_models if isinstance(m, str) and m.strip()}
    )
    if clean_unpriced:
        out["unpriced_models"] = clean_unpriced
    price_list = list(prices)
    if not priced_turns and not price_list and not reported_calls:
        return out
    summary = summarize_pricing(price_list) if price_list else None
    if reported_calls > 0:
        if summary is None:
            out["source"] = "reported"
            return out
        out["source"] = "mixed"
    elif summary is None:
        out["source"] = PRICING_METADATA_SOURCE
        return out
    else:
        out["source"] = summary["source"]
    if summary.get("snapshot_date"):
        out["snapshot"] = summary["snapshot_date"]
    if summary.get("assumptions"):
        out["assumptions"] = summary["assumptions"]
    if summary.get("fallback"):
        out["fallback"] = True
    return out


def _gcs_cost_meta(
    turns: Sequence[TurnSummary], *, default_source: str = "gcs"
) -> dict[str, Any]:
    priced = [t for t in turns if t.priced]
    out: dict[str, Any] = {
        "priced_turns": len(priced),
        "unpriced_turns": len(turns) - len(priced),
    }
    clean_unpriced = sorted(
        {
            m.strip()
            for t in turns
            for m in t.unpriced_models
            if isinstance(m, str) and m.strip()
        }
    )
    if clean_unpriced:
        out["unpriced_models"] = clean_unpriced
    if not priced:
        return out
    sources: list[str] = []
    pricings: list[Mapping[str, Any]] = []
    for t in priced:
        if t.cost_source == "reported":
            sources.append("reported")
        elif (
            t.pricing and isinstance(t.pricing.get("source"), str) and t.pricing["source"]
        ):
            sources.append(str(t.pricing["source"]))
            pricings.append(t.pricing)
        else:
            sources.append(t.cost_source or default_source)
    distinct = set(sources)
    out["source"] = "mixed" if len(distinct) > 1 else sources[0]
    if len(distinct) == 1 and len(pricings) == len(priced):
        dates = [str(p["snapshot_date"]) for p in pricings if p.get("snapshot_date")]
        assumptions = [str(p["assumptions"]) for p in pricings if p.get("assumptions")]
        if dates:
            out["snapshot"] = max(dates)
        if assumptions:
            out["assumptions"] = "; ".join(dict.fromkeys(assumptions))
        if any(p.get("fallback") is True for p in pricings):
            out["fallback"] = True
    return out


def _bucketize(
    turns: Iterable[TurnSummary],
    window: _Window,
    *,
    has_tokens: bool,
    has_cost: bool,
) -> list[dict[str, Any]]:
    grouped: dict[int, list[TurnSummary]] = {
        int(s.timestamp()): [] for s in window.starts
    }
    for turn in turns:
        if not window.starts[0] <= turn.start < window.until:
            continue
        key = int(_floor(turn.start, window.bucket_seconds, window.offset).timestamp())
        if key in grouped:
            grouped[key].append(turn)
    has_cached = has_tokens and any(t.cached_tokens is not None for t in turns)
    buckets = []
    for start in window.starts:
        group = grouped[int(start.timestamp())]
        durations = sorted(t.duration_ms for t in group if t.duration_ms is not None)
        if not has_cost:
            cost_usd: float | None = None
        else:
            priced_costs = [t.cost_usd for t in group if t.cost_usd is not None]
            if priced_costs:
                cost_usd = round(sum(priced_costs), 6)
            elif group:
                cost_usd = None
            else:
                cost_usd = 0.0
        bucket: dict[str, Any] = {
            "start": _iso(start),
            "turns": len(group),
            "errors": sum(1 for t in group if t.error),
            "p50_ms": _percentile(durations, 50),
            "p95_ms": _percentile(durations, 95),
            "input_tokens": sum(t.input_tokens or 0 for t in group)
            if has_tokens
            else None,
            "output_tokens": sum(t.output_tokens or 0 for t in group)
            if has_tokens
            else None,
            "cost_usd": cost_usd,
        }
        if has_cached:
            bucket["cached_tokens"] = sum(t.cached_tokens or 0 for t in group)
        # Percentiles don't add up across buckets or agents; fixed buckets do.
        if durations:
            bucket["latency_histogram"] = histogram_of(durations).to_dict()
        if has_cost:
            bucket_models: dict[str, float] = {}
            for t in group:
                if not t.cost_by_model:
                    continue
                for m, v in t.cost_by_model.items():
                    if v > 0:
                        bucket_models[m] = bucket_models.get(m, 0.0) + v
            if bucket_models:
                bucket["cost_by_model"] = {
                    m: _round_usd(v) for m, v in sorted(bucket_models.items())
                }
        if has_tokens:
            bucket_token_models: dict[str, int] = {}
            for t in group:
                if not t.tokens_by_model:
                    continue
                for m, v in t.tokens_by_model.items():
                    if v > 0:
                        bucket_token_models[m] = bucket_token_models.get(m, 0) + v
            if bucket_token_models:
                bucket["tokens_by_model"] = dict(sorted(bucket_token_models.items()))
        buckets.append(bucket)
    return buckets


def _percentile(sorted_values: list[int], pct: int) -> int | None:
    """Nearest-rank percentile, or None for an empty bucket."""
    if not sorted_values:
        return None
    rank = math.ceil(pct / 100 * len(sorted_values))
    return sorted_values[max(0, rank - 1)]


def _series_doc(
    agent: str,
    env: str | None,
    source: str,
    window: _Window,
    buckets: list[dict[str, Any]],
    *,
    has_tokens: bool,
    cost: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    samples = [sample_from_bucket(b) for b in buckets]
    p95 = rollup_p95(samples)
    totals: dict[str, Any] = {
        "p95_ms": round(p95, 1) if p95 is not None else None,
    }
    # Even-length series (for example a 14-day two-week compare read) carry each half's hub-rolled-up p95.
    if len(samples) >= 2 and len(samples) % 2 == 0:
        mid = len(samples) // 2
        prev_p95 = rollup_p95(samples[:mid])
        curr_p95 = rollup_p95(samples[mid:])
        totals["previous_p95_ms"] = round(prev_p95, 1) if prev_p95 is not None else None
        totals["current_p95_ms"] = round(curr_p95, 1) if curr_p95 is not None else None
    doc: dict[str, Any] = {
        "schema": TRACE_SERIES_SCHEMA,
        "agent": agent,
        "source": source,
        "since": _iso(window.since),
        "until": _iso(window.until),
        "bucket_seconds": window.bucket_seconds,
        "tokens": has_tokens,
        "complete": True,
        "buckets": buckets,
        "totals": totals,
    }
    if env:
        doc["env"] = env
    if cost is not None:
        doc["cost"] = dict(cost)
    return doc


def _floor(
    moment: datetime.datetime, bucket_seconds: int, offset: int = 0
) -> datetime.datetime:
    epoch = (int(moment.timestamp()) - offset) // bucket_seconds * bucket_seconds + offset
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.UTC)


def _parse_time(value: str, flag: str) -> datetime.datetime:
    parsed = _parse_optional_time(value)
    if parsed is None:
        raise click.BadParameter(
            f"'{value}' is not an ISO-8601 timestamp.", param_hint=flag
        )
    return parsed


def _parse_optional_time(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC)


def _iso(moment: datetime.datetime) -> str:
    return (
        moment.astimezone(datetime.UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.UTC)


def _validate_target(
    ctx: click.Context, param: click.Parameter, value: str | None
) -> str | None:
    if value is None or value in TARGETS or is_extension_target(value):
        return value
    raise click.BadParameter(
        f"'{value}' is not a valid target: use {', '.join(TARGETS)} "
        "or a lowercase extension target name.",
        ctx=ctx,
        param=param,
    )


@click.command("trace-series")
@shared_trace_options
@click.option(
    "--target",
    default=None,
    callback=_validate_target,
    help="Deployment target (core target or extension target name).",
)
@click.option(
    "--fleet",
    default=None,
    help="Fleet address for an extension-owned target.",
)
@click.option("--since", default=None, help="ISO-8601 window start (default: 24h ago).")
@click.option("--until", default=None, help="ISO-8601 window end (default: now).")
@click.option(
    "--bucket",
    default=DEFAULT_BUCKET,
    show_default=True,
    help="Bucket width: 5m, 1h, 1d (at least 1m, at most 1440 buckets).",
)
@click.option(
    "--align",
    type=click.Choice([ALIGN_EPOCH, ALIGN_SINCE]),
    default=ALIGN_EPOCH,
    show_default=True,
    help="Where buckets start: on whole buckets since the epoch, or at --since "
    "(so a 14-day window in 1d buckets splits into two whole weeks).",
)
def cmd_trace_series(
    *,
    directory: Path | None,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    fleet: str | None,
    resource: str | None,
    catalog_project: str | None,
    billing_project: str | None,
    trajectories_override: str | None,
    since: str | None,
    until: str | None,
    bucket: str,
    align: str,
    as_json: bool,
) -> None:
    """Count a deployed agent's turns, errors, latency and tokens per time bucket."""
    doc = json_error_boundary(
        as_json,
        lambda: deployment_trace_series(
            GcpClient(),
            agent=agent,
            env=env,
            project=project,
            region=region,
            target=target,
            fleet=fleet,
            resource=resource,
            catalog_project=catalog_project,
            billing_project=billing_project,
            trajectories_override=trajectories_override,
            since=since,
            until=until,
            bucket=bucket,
            align=align,
            cwd=directory.resolve() if directory is not None else None,
        ),
    )
    if as_json:
        emit(doc)
        return

    console = Console()
    console.print(
        f"Turns for {doc['agent']} (source={doc['source']}, "
        f"bucket={doc['bucket_seconds']}s)",
        markup=False,
    )
    for row in doc["buckets"]:
        p95 = f"  p95={row['p95_ms']}ms" if row["p95_ms"] is not None else ""
        console.print(
            f"  {row['start']}  turns={row['turns']}  errors={row['errors']}{p95}",
            markup=False,
        )
    for note in doc.get("notes") or []:
        console.print(f"Note: {note}", markup=False)
