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

"""Open data source measure catalogs, registries, and pure query projectors."""

from __future__ import annotations

import datetime
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeGuard, cast, runtime_checkable

from google.agents.cli.hub.contracts.sources import (
    DataSourceProvider,
    MeasureDef,
    MetricKind,
    MetricUnit,
    SourceKind,
    SourceQueryRequest,
    SourceScope,
)

if TYPE_CHECKING:
    from google.agents.cli.extension._spec import ExtensionSpec

SOURCE_CATALOG_SCHEMA = "source-catalog/v1"
SOURCE_QUERY_SCHEMA = "source-query/v1"
VALID_RANGES = ("1h", "6h", "1d", "7d", "30d")

_SOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_MEASURE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DIMENSION_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")

_RANGE_SECONDS = {
    "1h": 3600,
    "6h": 21_600,
    "1d": 86_400,
    "7d": 7 * 86_400,
    "30d": 30 * 86_400,
}

_UNIT_MAP: dict[str, MetricUnit] = {
    "count": "count",
    "ratio": "ratio",
    "ms": "ms",
    "seconds": "seconds",
    "tokens": "tokens",
    "usd": "usd",
    "agents": "agents",
    "bytes": "bytes",
    "custom": "custom",
}

_DEPLOYED_STATE_KINDS = frozenset({"serving", "updating", "failed", "inactive"})


class SourceNotFoundError(LookupError):
    """Raised when a requested data source ID is not registered."""


class MeasureNotFoundError(ValueError):
    """Raised when a requested measure ID or dimension is invalid for a source."""


def _measure_from_fleet_def(metric: Any, *, dimensions: tuple[str, ...]) -> MeasureDef:
    unit = _UNIT_MAP.get(str(metric.unit), "count")
    kind = cast(MetricKind, metric.kind)
    return MeasureDef(
        id=metric.id,
        label=metric.label,
        unit=unit,
        kind=kind,
        dimensions=dimensions,
        caveats=tuple(metric.caveats),
    )


def billing_export_measures() -> tuple[MeasureDef, ...]:
    """Return Cloud Billing BigQuery export measure definitions."""
    return (
        MeasureDef(
            id="project_vertex_spend",
            label="Project Vertex spend",
            unit="usd",
            kind="flow",
            dimensions=("project",),
            caveats=("Includes all Vertex AI net billed spend in scoped projects.",),
        ),
        MeasureDef(
            id="agent_billed_spend",
            label="Agent billed spend",
            unit="usd",
            kind="flow",
            dimensions=("project", "agent", "env"),
            caveats=(
                "Requires `adk_agent` / `adk_env` request labels on Vertex AI calls.",
            ),
        ),
    )


def cloud_monitoring_measures() -> tuple[MeasureDef, ...]:
    """Return Cloud Monitoring measure definitions derived from `fleet_metrics`."""
    from google.agents.cli.hub import fleet_metrics

    dims = ("agent", "env")
    return (
        _measure_from_fleet_def(fleet_metrics.REQUESTS, dimensions=dims),
        _measure_from_fleet_def(fleet_metrics.ERROR_RATE, dimensions=dims),
        _measure_from_fleet_def(fleet_metrics.LATENCY_P95, dimensions=dims),
    )


def cloud_trace_measures() -> tuple[MeasureDef, ...]:
    """Return Cloud Trace / BigQuery measure definitions derived from `fleet_metrics`."""
    from google.agents.cli.hub import fleet_metrics

    base_dims = ("agent", "env")
    model_dims = ("agent", "env", "model")
    return (
        _measure_from_fleet_def(fleet_metrics.TURNS, dimensions=base_dims),
        _measure_from_fleet_def(fleet_metrics.TURN_ERROR_RATE, dimensions=base_dims),
        _measure_from_fleet_def(fleet_metrics.TURN_LATENCY_P95, dimensions=base_dims),
        _measure_from_fleet_def(fleet_metrics.TOKENS, dimensions=base_dims),
        _measure_from_fleet_def(fleet_metrics.SPEND, dimensions=model_dims),
        _measure_from_fleet_def(fleet_metrics.SPEND_MTD, dimensions=base_dims),
    )


def fleet_metric_measures() -> tuple[MeasureDef, ...]:
    """Return combined Cloud Monitoring, Cloud Trace, and derived fleet measures."""
    from google.agents.cli.hub import fleet_metrics

    dims = ("agent", "env")
    return (
        *cloud_monitoring_measures(),
        *cloud_trace_measures(),
        _measure_from_fleet_def(fleet_metrics.ACTIVE_DEPLOYMENTS, dimensions=dims),
        MeasureDef(
            id="failed_requests",
            label="Failed requests",
            unit="count",
            kind="count",
            dimensions=dims,
        ),
    )


def core_signal_measures() -> tuple[MeasureDef, ...]:
    """Return measures computed over the unified `signals/v1` feed."""
    dims = ("agent", "category", "env")
    return (
        MeasureDef(
            id="active_issues",
            label="Active issues",
            unit="count",
            kind="stock",
            dimensions=dims,
        ),
        MeasureDef(
            id="firing_alerts",
            label="Firing alerts",
            unit="count",
            kind="stock",
            dimensions=dims,
        ),
        MeasureDef(
            id="security_incidents",
            label="Security incidents",
            unit="count",
            kind="stock",
            dimensions=dims,
        ),
        MeasureDef(
            id="critical_signals",
            label="Critical signals",
            unit="count",
            kind="stock",
            dimensions=dims,
        ),
    )


def core_agent_measures() -> tuple[MeasureDef, ...]:
    """Return measures computed over the `agents-list/v1` inventory."""
    dims = ("agent", "env", "stage")
    return (
        MeasureDef(
            id="agent_count",
            label="Registered agents",
            unit="agents",
            kind="stock",
            dimensions=dims,
        ),
        MeasureDef(
            id="deployed_agents",
            label="Deployed agents",
            unit="agents",
            kind="stock",
            dimensions=dims,
        ),
        MeasureDef(
            id="eval_coverage",
            label="Eval coverage",
            unit="ratio",
            kind="ratio",
            dimensions=dims,
        ),
    )


def core_eval_measures() -> tuple[MeasureDef, ...]:
    """Return measures computed over `eval-runs-summary/v1` and `agents-list/v1`."""
    return (
        MeasureDef(
            id="pass_rate",
            label="Eval pass rate",
            unit="ratio",
            kind="ratio",
            dimensions=("agent", "env"),
        ),
        MeasureDef(
            id="eval_coverage",
            label="Eval coverage",
            unit="ratio",
            kind="ratio",
            dimensions=("agent", "env", "stage"),
        ),
    )


def validate_query_request(request: SourceQueryRequest) -> None:
    """Validate identifier formats and range on a `SourceQueryRequest`."""
    if not _SOURCE_ID_RE.fullmatch(request.source):
        raise ValueError(f"Invalid source id {request.source!r}.")
    if request.range_id not in VALID_RANGES:
        raise ValueError(
            f"range must be one of {', '.join(VALID_RANGES)}; got {request.range_id!r}."
        )
    if request.group_by is not None and not _DIMENSION_RE.fullmatch(request.group_by):
        raise MeasureNotFoundError(f"Invalid dimension {request.group_by!r}.")
    for measure_id in request.measures:
        if not _MEASURE_ID_RE.fullmatch(measure_id):
            raise MeasureNotFoundError(f"Invalid measure id {measure_id!r}.")


def _resolve_requested_measures(
    catalog: Sequence[MeasureDef],
    requested: Sequence[str],
    *,
    source_id: str,
    group_by: str | None = None,
) -> list[MeasureDef]:
    by_id = {m.id: m for m in catalog}
    if not requested:
        selected = list(catalog)
    else:
        selected = []
        seen: set[str] = set()
        for mid in requested:
            if mid in seen:
                continue
            seen.add(mid)
            measure = by_id.get(mid)
            if measure is None:
                raise MeasureNotFoundError(
                    f"Unknown measure {mid!r} for source {source_id!r}."
                )
            selected.append(measure)

    if group_by is not None:
        for measure in selected:
            if group_by not in measure.dimensions:
                supported = ", ".join(measure.dimensions) or "(none)"
                raise MeasureNotFoundError(
                    f"Measure {measure.id!r} on {source_id!r} does not support "
                    f"group_by={group_by!r} (supported: {supported})."
                )
    return selected


def window_bounds(
    range_id: str, *, now: datetime.datetime | None = None
) -> tuple[str, str]:
    end_dt = (now or datetime.datetime.now(datetime.UTC)).astimezone(datetime.UTC)
    start_dt = end_dt - datetime.timedelta(
        seconds=_RANGE_SECONDS.get(range_id, 7 * 86_400)
    )
    return _iso_utc(start_dt), _iso_utc(end_dt)


_window_bounds = window_bounds


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_TRACE_SUBSTITUTE: Mapping[str, str] = {
    "requests": "turns",
    "error_rate": "turn_error_rate",
    "latency_p95": "turn_latency_p95",
}
_RATIO_DENOMINATOR: Mapping[str, str] = {
    "error_rate": "requests",
    "turn_error_rate": "turns",
}


def _is_finite_number(val: Any) -> TypeGuard[int | float]:
    return isinstance(val, int | float) and not isinstance(val, bool)


def _select_fleet_agent_rows(
    doc: Mapping[str, Any], request: SourceQueryRequest
) -> list[Mapping[str, Any]]:
    raw = [
        row
        for row in doc.get("agents", ())
        if isinstance(row, Mapping)
        and (not request.agents or row.get("agent") in request.agents)
        and (request.env is None or row.get("env") == request.env)
    ]
    if request.env is not None or request.agents:
        return raw
    # Mirror `fleet_metrics.py`: exclude local-only rows from fleet rollups when serving rows exist.
    serving = [row for row in raw if row.get("target") != "local"]
    return serving if serving else raw


def _row_has_number(rows: Sequence[Mapping[str, Any]], measure_id: str) -> bool:
    for row in rows:
        entry = (row.get("values") or {}).get(measure_id)
        if isinstance(entry, Mapping) and _is_finite_number(entry.get("value")):
            return True
    return False


def _resolve_fleet_effective_id(
    measure: MeasureDef,
    doc: Mapping[str, Any],
    metrics_by_id: Mapping[str, Mapping[str, Any]],
    agent_rows: Sequence[Mapping[str, Any]],
    *,
    canonical_source: str,
    request: SourceQueryRequest,
) -> str:
    if canonical_source != "fleet_metrics":
        return measure.id
    sub_id = _TRACE_SUBSTITUTE.get(measure.id)
    if sub_id is None:
        return measure.id
    if (
        measure.id == "latency_p95"
        and doc.get("display_latency_id") == "turn_latency_p95"
    ):
        if request.env is None:
            if _is_finite_number(metrics_by_id.get(sub_id, {}).get("value")):
                return sub_id
        elif _row_has_number(agent_rows, sub_id):
            return sub_id
    if request.env is None:
        primary_val = metrics_by_id.get(measure.id, {}).get("value")
        sub_val = metrics_by_id.get(sub_id, {}).get("value")
        if not _is_finite_number(primary_val) and _is_finite_number(sub_val):
            return sub_id
    else:
        if not _row_has_number(agent_rows, measure.id) and _row_has_number(
            agent_rows, sub_id
        ):
            return sub_id
    return measure.id


def _aggregate_fleet_series(
    measure: MeasureDef,
    effective_id: str,
    agent_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]] | None:
    """Aggregate per-agent `values[id].series` across scoped rows without averaging p95."""
    per_row: list[tuple[Mapping[str, Any], list[Mapping[str, Any]]]] = []
    for row in agent_rows:
        raw_val = (row.get("values") or {}).get(effective_id)
        if not isinstance(raw_val, Mapping):
            continue
        pts = raw_val.get("series")
        if isinstance(pts, list) and pts:
            valid = [
                p
                for p in pts
                if isinstance(p, Mapping) and isinstance(p.get("start"), str)
            ]
            if valid:
                per_row.append((row, valid))
    if not per_row:
        return None

    if len(per_row) == 1:
        return [
            {"start": str(p["start"]), "value": p.get("value")} for p in per_row[0][1]
        ]

    if measure.kind in ("count", "flow") or measure.id == "spend_mtd":
        by_ts: dict[str, list[float]] = {}
        order: list[str] = []
        for _, pts in per_row:
            for p in pts:
                ts = str(p["start"])
                if ts not in by_ts:
                    by_ts[ts] = []
                    order.append(ts)
                val = p.get("value")
                if _is_finite_number(val):
                    by_ts[ts].append(float(val))
        return [
            {"start": ts, "value": sum(by_ts[ts]) if by_ts[ts] else None}
            for ts in sorted(order)
        ]

    if measure.kind == "ratio":
        denom_id = _RATIO_DENOMINATOR.get(effective_id)
        if denom_id is None:
            return None
        num_by_ts: dict[str, float] = {}
        den_by_ts: dict[str, float] = {}
        order_set: set[str] = set()
        for row, pts in per_row:
            denom_val = (row.get("values") or {}).get(denom_id)
            denom_pts = (
                denom_val.get("series") if isinstance(denom_val, Mapping) else None
            )
            if not isinstance(denom_pts, list):
                continue
            denom_map = {
                str(dp["start"]): float(dp["value"])
                for dp in denom_pts
                if isinstance(dp, Mapping)
                and isinstance(dp.get("start"), str)
                and _is_finite_number(dp.get("value"))
            }
            for p in pts:
                ts = str(p["start"])
                order_set.add(ts)
                val = p.get("value")
                den = denom_map.get(ts)
                if _is_finite_number(val) and den is not None and den > 0:
                    num_by_ts[ts] = num_by_ts.get(ts, 0.0) + float(val) * den
                    den_by_ts[ts] = den_by_ts.get(ts, 0.0) + den
        if not order_set:
            return None
        return [
            {
                "start": ts,
                "value": (num_by_ts[ts] / den_by_ts[ts])
                if den_by_ts.get(ts, 0.0) > 0
                else None,
            }
            for ts in sorted(order_set)
        ]

    # Never average percentiles across multiple deployments.
    return None


def _row_failed_requests(
    row: Mapping[str, Any], *, allow_trace_fallback: bool
) -> tuple[float | None, dict[str, Any] | None, list[dict[str, Any]] | None]:
    vals = row.get("values")
    if not isinstance(vals, Mapping):
        return None, None, None
    pairs: tuple[tuple[str, str], ...] = (
        (("requests", "error_rate"), ("turns", "turn_error_rate"))
        if allow_trace_fallback
        else (("requests", "error_rate"),)
    )
    for count_id, rate_id in pairs:
        c_entry = vals.get(count_id)
        r_entry = vals.get(rate_id)
        if not isinstance(c_entry, Mapping) or not isinstance(r_entry, Mapping):
            continue
        c_val = c_entry.get("value")
        r_val = r_entry.get("value")
        if _is_finite_number(c_val) and _is_finite_number(r_val):
            basis_raw = r_entry.get("basis") or c_entry.get("basis")
            basis = dict(basis_raw) if isinstance(basis_raw, Mapping) else None
            series: list[dict[str, Any]] | None = None
            c_pts = c_entry.get("series")
            r_pts = r_entry.get("series")
            if isinstance(c_pts, list) and isinstance(r_pts, list):
                r_map = {
                    str(p["start"]): float(p["value"])
                    for p in r_pts
                    if isinstance(p, Mapping)
                    and isinstance(p.get("start"), str)
                    and _is_finite_number(p.get("value"))
                }
                pts: list[dict[str, Any]] = []
                for p in c_pts:
                    if not isinstance(p, Mapping) or not isinstance(p.get("start"), str):
                        continue
                    ts = str(p["start"])
                    cv = p.get("value")
                    rv = r_map.get(ts)
                    pts.append(
                        {
                            "start": ts,
                            "value": float(round(float(cv) * rv))
                            if _is_finite_number(cv) and rv is not None
                            else None,
                        }
                    )
                if pts:
                    series = pts
            return float(round(float(c_val) * float(r_val))), basis, series
    return None, None, None


def _project_failed_requests_measure(
    measure: MeasureDef,
    metrics_by_id: Mapping[str, Mapping[str, Any]],
    agent_rows: Sequence[Mapping[str, Any]],
    *,
    canonical_source: str,
    request: SourceQueryRequest,
) -> dict[str, Any]:
    allow_trace = canonical_source == "fleet_metrics"
    row_results: list[
        tuple[
            Mapping[str, Any],
            float | None,
            dict[str, Any] | None,
            list[dict[str, Any]] | None,
        ]
    ] = []
    for row in agent_rows:
        val, basis, ser = _row_failed_requests(row, allow_trace_fallback=allow_trace)
        row_results.append((row, val, basis, ser))

    measured_vals = [(v, b) for _, v, b, _ in row_results if v is not None]
    default_basis: dict[str, Any] = {"kind": "unmeasured", "source": "cloud_monitoring"}

    value: float | None = None
    basis: dict[str, Any] = default_basis
    coverage: dict[str, int] = {
        "measured": len(measured_vals),
        "in_scope": len(agent_rows),
    }

    if request.env is None:
        pairs: tuple[tuple[str, str], ...] = (
            (("requests", "error_rate"), ("turns", "turn_error_rate"))
            if allow_trace
            else (("requests", "error_rate"),)
        )
        for count_id, rate_id in pairs:
            cm = metrics_by_id.get(count_id, {})
            rm = metrics_by_id.get(rate_id, {})
            cv, rv = cm.get("value"), rm.get("value")
            if _is_finite_number(cv) and _is_finite_number(rv):
                value = float(round(float(cv) * float(rv)))
                mb = rm.get("basis") or cm.get("basis")
                basis = dict(mb) if isinstance(mb, Mapping) else default_basis
                cov = rm.get("coverage") or cm.get("coverage")
                if isinstance(cov, Mapping):
                    coverage = {
                        "measured": int(cov.get("measured", len(measured_vals))),
                        "in_scope": int(cov.get("in_scope", len(agent_rows))),
                    }
                break
    if value is None and measured_vals:
        value = sum(v for v, _ in measured_vals)
        first_b = measured_vals[0][1]
        basis = (
            dict(first_b) if first_b else {"kind": "measured", "source": "cloud_trace"}
        )

    by_ts: dict[str, list[float]] = {}
    for _, _, _, ser in row_results:
        if not ser:
            continue
        for pt in ser:
            ts = str(pt["start"])
            by_ts.setdefault(ts, [])
            if _is_finite_number(pt.get("value")):
                by_ts[ts].append(float(pt["value"]))
    series = (
        [
            {"start": ts, "value": sum(vals) if vals else None}
            for ts, vals in sorted(by_ts.items())
        ]
        if by_ts
        else None
    )

    entry: dict[str, Any] = {
        "id": measure.id,
        "label": measure.label,
        "unit": measure.unit,
        "kind": measure.kind,
        "value": value,
        "basis": basis,
        "coverage": coverage,
    }
    if series:
        entry["series"] = series

    if request.group_by is not None:
        total_num = (
            float(value) if _is_finite_number(value) and float(value) > 0 else None
        )
        if request.group_by == "agent":
            buckets: list[dict[str, Any]] = []
            for row, val, row_basis, _ in row_results:
                agent = str(row.get("agent") or "")
                if not agent:
                    continue
                env_str = (
                    str(row["env"])
                    if isinstance(row.get("env"), str) and row.get("env")
                    else None
                )
                b: dict[str, Any] = {
                    "key": f"{agent}@{env_str}" if env_str else agent,
                    "label": f"{agent} ({env_str})" if env_str else agent,
                    "value": val,
                    "agent": agent,
                }
                if env_str is not None:
                    b["env"] = env_str
                if total_num is not None and val is not None:
                    b["share"] = max(0.0, min(1.0, val / total_num))
                if row_basis is not None:
                    b["basis"] = row_basis
                buckets.append(b)
            entry["buckets"] = buckets
        else:
            grouped: dict[str, list[float]] = {}
            for row, val, _, _ in row_results:
                env_key = str(row.get("env") or "local")
                grp = grouped.setdefault(env_key, [])
                if val is not None:
                    grp.append(val)
            env_buckets: list[dict[str, Any]] = []
            for env_key, vals in grouped.items():
                agg_val = sum(vals) if vals else None
                eb: dict[str, Any] = {"key": env_key, "label": env_key, "value": agg_val}
                if total_num is not None and agg_val is not None:
                    eb["share"] = max(0.0, min(1.0, agg_val / total_num))
                env_buckets.append(eb)
            entry["buckets"] = env_buckets
    return entry


def project_fleet_metrics_query(
    doc: Mapping[str, Any],
    request: SourceQueryRequest,
    *,
    canonical_source: str,
    allowed_measure_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Project a warmed `fleet-metrics/v1` document into `source-query/v1`."""
    full_catalog = fleet_metric_measures()
    allowed_set = set(allowed_measure_ids) if allowed_measure_ids is not None else None
    catalog = (
        tuple(m for m in full_catalog if m.id in allowed_set)
        if allowed_set is not None
        else full_catalog
    )
    selected = _resolve_requested_measures(
        catalog,
        request.measures,
        source_id=canonical_source,
        group_by=request.group_by,
    )

    metrics_by_id = {
        str(entry["id"]): entry
        for entry in doc.get("metrics", ())
        if isinstance(entry, Mapping) and "id" in entry
    }
    agent_rows = _select_fleet_agent_rows(doc, request)

    results: list[dict[str, Any]] = []
    for measure in selected:
        if measure.id == "failed_requests" and measure.id not in metrics_by_id:
            results.append(
                _project_failed_requests_measure(
                    measure,
                    metrics_by_id,
                    agent_rows,
                    canonical_source=canonical_source,
                    request=request,
                )
            )
            continue
        effective_id = _resolve_fleet_effective_id(
            measure,
            doc,
            metrics_by_id,
            agent_rows,
            canonical_source=canonical_source,
            request=request,
        )
        raw_metric = metrics_by_id.get(effective_id, {})
        results.append(
            _project_single_fleet_measure(
                measure,
                effective_id,
                raw_metric,
                agent_rows,
                canonical_source=canonical_source,
                request=request,
            )
        )

    out: dict[str, Any] = {
        "schema": SOURCE_QUERY_SCHEMA,
        "source": canonical_source,
        "range": str(doc.get("range") or request.range_id),
        "start": str(doc.get("start") or _window_bounds(request.range_id)[0]),
        "end": str(doc.get("end") or _window_bounds(request.range_id)[1]),
        "measures": results,
        "notes": [str(n) for n in doc.get("notes", ())],
    }
    if request.group_by is not None:
        out["group_by"] = request.group_by
    unread = doc.get("unread")
    if isinstance(unread, list) and unread:
        out["unread"] = [dict(u) for u in unread if isinstance(u, Mapping)]
    if isinstance(doc.get("stale"), bool):
        out["stale"] = doc["stale"]
    return out


def _project_single_fleet_measure(
    measure: MeasureDef,
    effective_id: str,
    raw_metric: Mapping[str, Any],
    agent_rows: Sequence[Mapping[str, Any]],
    *,
    canonical_source: str,
    request: SourceQueryRequest,
) -> dict[str, Any]:
    default_source = (
        "cloud_monitoring"
        if canonical_source in ("gcp.cloud_monitoring", "cloud_monitoring")
        else "cloud_trace"
    )
    fallback_basis: dict[str, Any] = {
        "kind": "unmeasured",
        "source": default_source,
    }
    metric_basis = raw_metric.get("basis")
    base_basis = (
        dict(metric_basis) if isinstance(metric_basis, Mapping) else fallback_basis
    )

    if request.env is None:
        value = raw_metric.get("value")
        previous_value = raw_metric.get("previous_value")
        delta = raw_metric.get("delta")
        basis = base_basis
        coverage = raw_metric.get("coverage")
        raw_series = raw_metric.get("series")
        series = (
            [dict(pt) for pt in raw_series if isinstance(pt, Mapping)]
            if isinstance(raw_series, list) and raw_series
            else _aggregate_fleet_series(measure, effective_id, agent_rows)
        )
    else:
        value, basis, coverage = _slice_fleet_measure_for_env(
            measure, effective_id, agent_rows, fallback_basis=base_basis
        )
        previous_value = None
        delta = None
        series = _aggregate_fleet_series(measure, effective_id, agent_rows)

    entry: dict[str, Any] = {
        "id": measure.id,
        "label": measure.label
        if effective_id != measure.id
        else str(raw_metric.get("label") or measure.label),
        "unit": measure.unit,
        "kind": measure.kind,
        "value": value,
        "basis": basis,
    }
    if previous_value is not None:
        entry["previous_value"] = previous_value
    if delta is not None:
        entry["delta"] = delta
    if isinstance(coverage, Mapping):
        entry["coverage"] = {
            "measured": int(coverage.get("measured", 0)),
            "in_scope": int(coverage.get("in_scope", 0)),
        }
    if isinstance(series, list) and series:
        entry["series"] = [dict(pt) for pt in series if isinstance(pt, Mapping)]

    if request.group_by is not None:
        entry["buckets"] = _fleet_buckets(
            measure,
            effective_id,
            raw_metric,
            agent_rows,
            group_by=request.group_by,
            total=value,
            default_source=str(base_basis.get("source") or default_source),
            env_filtered=request.env is not None,
        )
    return entry


def _slice_fleet_measure_for_env(
    measure: MeasureDef,
    effective_id: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    fallback_basis: Mapping[str, Any],
) -> tuple[float | None, dict[str, Any], dict[str, int]]:
    if measure.id == "active_deployments":
        in_scope = len(rows)
        return (
            float(in_scope),
            {"kind": "measured", "source": "catalog"},
            {"measured": in_scope, "in_scope": in_scope},
        )
    values: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        raw_val = (row.get("values") or {}).get(effective_id)
        if not isinstance(raw_val, Mapping):
            continue
        num = raw_val.get("value")
        if _is_finite_number(num):
            row_basis = raw_val.get("basis")
            basis = (
                dict(row_basis)
                if isinstance(row_basis, Mapping)
                else dict(fallback_basis)
            )
            values.append((float(num), basis))

    in_scope = len(rows)
    measured = len(values)
    coverage = {"measured": measured, "in_scope": in_scope}
    if measured == 0:
        return (
            None,
            {
                "kind": "unmeasured",
                "source": str(fallback_basis.get("source") or "catalog"),
            },
            coverage,
        )
    first_basis = values[0][1]
    if measured == 1:
        return values[0][0], first_basis, coverage
    if measure.kind in ("count", "flow") or measure.id == "spend_mtd":
        return sum(v for v, _ in values), first_basis, coverage
    caveats = list(first_basis.get("caveats", ()))
    note = (
        f"Filtered {measure.kind} metrics across multiple environments require raw "
        "denominators or histograms; query without an env filter for fleet rollups."
    )
    if note not in caveats:
        caveats.append(note)
    return (
        None,
        {
            "kind": "unmeasured",
            "source": str(first_basis.get("source") or "catalog"),
            "caveats": caveats,
        },
        coverage,
    )


def _fleet_buckets(
    measure: MeasureDef,
    effective_id: str,
    raw_metric: Mapping[str, Any],
    agent_rows: Sequence[Mapping[str, Any]],
    *,
    group_by: str,
    total: Any,
    default_source: str,
    env_filtered: bool = False,
) -> list[dict[str, Any]]:
    if group_by == "model":
        if not env_filtered and raw_metric.get("by_model"):
            rows = []
            for item in raw_metric.get("by_model", ()):
                if not isinstance(item, Mapping):
                    continue
                bucket: dict[str, Any] = {
                    "key": str(item.get("key", "")),
                    "label": str(item.get("label", "")),
                    "value": item.get("value"),
                }
                if item.get("share") is not None:
                    bucket["share"] = item["share"]
                if isinstance(item.get("basis"), Mapping):
                    bucket["basis"] = dict(item["basis"])
                if bucket["key"] and bucket["label"]:
                    rows.append(bucket)
            return rows
        by_model_sum: dict[str, float] = {}
        labels_by_model: dict[str, str] = {}
        for row in agent_rows:
            val_entry = (row.get("values") or {}).get(effective_id)
            if not isinstance(val_entry, Mapping):
                continue
            for item in val_entry.get("by_model", ()):
                if not isinstance(item, Mapping):
                    continue
                mkey = str(item.get("key") or "")
                mlabel = str(item.get("label") or mkey)
                mval = item.get("value")
                if mkey and _is_finite_number(mval):
                    by_model_sum[mkey] = by_model_sum.get(mkey, 0.0) + float(mval)
                    labels_by_model.setdefault(mkey, mlabel)
        model_total = sum(by_model_sum.values())
        return [
            {
                "key": k,
                "label": labels_by_model.get(k, k),
                "value": v,
                **(
                    {"share": max(0.0, min(1.0, v / model_total))}
                    if model_total > 0
                    else {}
                ),
            }
            for k, v in sorted(by_model_sum.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

    if measure.id == "active_deployments":
        total_num = float(len(agent_rows)) if agent_rows else None
        if group_by == "agent":
            out_a: list[dict[str, Any]] = []
            for row in agent_rows:
                agent = str(row.get("agent") or "")
                if not agent:
                    continue
                env_str = (
                    str(row["env"])
                    if isinstance(row.get("env"), str) and row.get("env")
                    else None
                )
                b: dict[str, Any] = {
                    "key": f"{agent}@{env_str}" if env_str else agent,
                    "label": f"{agent} ({env_str})" if env_str else agent,
                    "value": 1.0,
                    "agent": agent,
                }
                if env_str is not None:
                    b["env"] = env_str
                if total_num is not None:
                    b["share"] = 1.0 / total_num
                out_a.append(b)
            return out_a
        counts_by_env: dict[str, int] = {}
        for row in agent_rows:
            env_key = str(row.get("env") or "local")
            counts_by_env[env_key] = counts_by_env.get(env_key, 0) + 1
        return [
            {
                "key": env_key,
                "label": env_key,
                "value": float(cnt),
                **({"share": cnt / total_num} if total_num else {}),
            }
            for env_key, cnt in sorted(counts_by_env.items())
        ]

    additive = measure.kind in ("count", "flow") or measure.id == "spend_mtd"
    total_num = float(total) if _is_finite_number(total) and float(total) > 0 else None

    if group_by == "agent":
        buckets: list[dict[str, Any]] = []
        for row in agent_rows:
            agent = str(row.get("agent") or "")
            if not agent:
                continue
            env = row.get("env")
            env_str = str(env) if isinstance(env, str) and env else None
            val_entry = (row.get("values") or {}).get(effective_id)
            val = val_entry.get("value") if isinstance(val_entry, Mapping) else None
            bucket = {
                "key": f"{agent}@{env_str}" if env_str else agent,
                "label": f"{agent} ({env_str})" if env_str else agent,
                "value": val,
                "agent": agent,
            }
            if env_str is not None:
                bucket["env"] = env_str
            if additive and total_num is not None and _is_finite_number(val):
                bucket["share"] = max(0.0, min(1.0, float(val) / total_num))
            if isinstance(val_entry, Mapping) and isinstance(
                val_entry.get("basis"), Mapping
            ):
                bucket["basis"] = dict(val_entry["basis"])
            buckets.append(bucket)
        return buckets

    # group_by == "env"
    grouped: dict[str, list[float]] = {}
    for row in agent_rows:
        env_key = str(row.get("env") or "local")
        val_entry = (row.get("values") or {}).get(effective_id)
        val = val_entry.get("value") if isinstance(val_entry, Mapping) else None
        bucket_vals = grouped.setdefault(env_key, [])
        if _is_finite_number(val):
            bucket_vals.append(float(val))

    out: list[dict[str, Any]] = []
    for env_key, vals in grouped.items():
        if not vals:
            out.append({"key": env_key, "label": env_key, "value": None})
            continue
        bucket: dict[str, Any]
        if len(vals) == 1:
            agg_val: float | None = vals[0]
            bucket = {"key": env_key, "label": env_key, "value": agg_val}
        elif additive:
            agg_val = sum(vals)
            bucket = {"key": env_key, "label": env_key, "value": agg_val}
        else:
            bucket = {
                "key": env_key,
                "label": env_key,
                "value": None,
                "basis": {
                    "kind": "unmeasured",
                    "source": default_source,
                    "caveats": [
                        f"Multi-deployment {measure.kind} cannot be averaged by env."
                    ],
                },
            }
            agg_val = None
        if additive and total_num is not None and agg_val is not None:
            bucket["share"] = max(0.0, min(1.0, agg_val / total_num))
        out.append(bucket)
    return out


def project_signals_query(
    doc: Mapping[str, Any],
    request: SourceQueryRequest,
    *,
    canonical_source: str = "core.signals",
) -> dict[str, Any]:
    """Project a warmed `signals/v1` document into `source-query/v1`."""
    catalog = core_signal_measures()
    selected = _resolve_requested_measures(
        catalog,
        request.measures,
        source_id=canonical_source,
        group_by=request.group_by,
    )
    active_states = ("open", "acknowledged")
    issue_categories = ("reliability", "quality", "deploy")

    raw_signals = [
        sig
        for sig in doc.get("signals", ())
        if isinstance(sig, Mapping)
        and sig.get("state") in active_states
        and (not request.agents or sig.get("agent") in request.agents)
        and (request.env is None or sig.get("env") == request.env)
    ]

    predicates: dict[str, Callable[[Mapping[str, Any]], bool]] = {
        "active_issues": lambda s: s.get("category") in issue_categories,
        "firing_alerts": lambda s: str(s.get("kind") or "").endswith(".alert"),
        "security_incidents": lambda s: s.get("category") == "security",
        "critical_signals": lambda s: str(s.get("severity") or "").lower() == "critical",
    }

    start, end = _window_bounds(request.range_id)
    results: list[dict[str, Any]] = []
    for measure in selected:
        pred = predicates[measure.id]
        matching = [sig for sig in raw_signals if pred(sig)]
        total = float(len(matching))
        entry: dict[str, Any] = {
            "id": measure.id,
            "label": measure.label,
            "unit": measure.unit,
            "kind": measure.kind,
            "value": total,
            "basis": {
                "kind": "measured",
                "source": "signals",
                "label": "Signals feed",
            },
        }
        if request.group_by is not None:
            counts: dict[str, int] = {}
            for sig in matching:
                if request.group_by == "env":
                    key = str(sig.get("env") or "local")
                else:
                    key = str(sig.get(request.group_by) or "unknown")
                counts[key] = counts.get(key, 0) + 1
            buckets: list[dict[str, Any]] = []
            for key, count in sorted(counts.items()):
                row: dict[str, Any] = {"key": key, "label": key, "value": float(count)}
                if total > 0:
                    row["share"] = count / total
                if request.group_by == "agent" and key != "unknown":
                    row["agent"] = key
                if request.group_by == "env":
                    row["env"] = key
                buckets.append(row)
            entry["buckets"] = buckets
        results.append(entry)

    out: dict[str, Any] = {
        "schema": SOURCE_QUERY_SCHEMA,
        "source": canonical_source,
        "range": request.range_id,
        "start": start,
        "end": end,
        "measures": results,
        "notes": [str(n) for n in doc.get("notes", ())],
    }
    if request.group_by is not None:
        out["group_by"] = request.group_by
    return out


def project_agents_query(
    doc: Mapping[str, Any],
    request: SourceQueryRequest,
    *,
    canonical_source: str = "core.agents",
) -> dict[str, Any]:
    """Project a warmed `agents-list/v1` document into `source-query/v1`."""
    catalog = core_agent_measures()
    selected = _resolve_requested_measures(
        catalog,
        request.measures,
        source_id=canonical_source,
        group_by=request.group_by,
    )

    rows = [
        row
        for row in doc.get("rows", ())
        if isinstance(row, Mapping)
        and not row.get("unlisted")
        and (not request.agents or row.get("agent") in request.agents)
        and (request.env is None or row.get("env") == request.env)
    ]

    start, end = _window_bounds(request.range_id)
    results: list[dict[str, Any]] = []
    for measure in selected:
        entry = _project_single_agent_measure(measure, rows, group_by=request.group_by)
        results.append(entry)

    out: dict[str, Any] = {
        "schema": SOURCE_QUERY_SCHEMA,
        "source": canonical_source,
        "range": request.range_id,
        "start": start,
        "end": end,
        "measures": results,
        "notes": [str(n) for n in doc.get("notes", ())],
    }
    if request.group_by is not None:
        out["group_by"] = request.group_by
    return out


def _row_is_deployed(row: Mapping[str, Any]) -> bool:
    state_kind = row.get("state_kind")
    if isinstance(state_kind, str):
        return state_kind in _DEPLOYED_STATE_KINDS
    return row.get("target") not in (None, "local", "none")


def _row_has_eval_coverage(row: Mapping[str, Any]) -> bool | None:
    lifecycle = row.get("lifecycle")
    if not isinstance(lifecycle, Mapping):
        return None
    stage = lifecycle.get("stage")
    return stage in ("Evaluate", "Ship", "Operate")


def _project_single_agent_measure(
    measure: MeasureDef,
    rows: Sequence[Mapping[str, Any]],
    *,
    group_by: str | None,
) -> dict[str, Any]:
    basis_source = "catalog"
    entry: dict[str, Any]
    if measure.id == "eval_coverage":
        per_agent: dict[str, bool] = {}
        for row in rows:
            covered = _row_has_eval_coverage(row)
            agent = str(row.get("agent") or "")
            if agent and covered is not None:
                per_agent[agent] = per_agent.get(agent, False) or covered
        total_agents = len({str(r.get("agent")) for r in rows if r.get("agent")})
        if per_agent:
            covered_count = sum(1 for ok in per_agent.values() if ok)
            val: float | None = covered_count / len(per_agent)
            basis: dict[str, Any] = {"kind": "measured", "source": basis_source}
        else:
            val = None
            basis = {
                "kind": "unmeasured",
                "source": basis_source,
                "caveats": ["Eval coverage requires lifecycle summary (?lifecycle=1)."],
            }
        entry = {
            "id": measure.id,
            "label": measure.label,
            "unit": measure.unit,
            "kind": measure.kind,
            "value": val,
            "basis": basis,
            "coverage": {"measured": len(per_agent), "in_scope": total_agents},
        }
    elif measure.id == "deployed_agents":
        deployed_rows = [r for r in rows if _row_is_deployed(r)]
        entry = {
            "id": measure.id,
            "label": measure.label,
            "unit": measure.unit,
            "kind": measure.kind,
            "value": float(len(deployed_rows)),
            "basis": {"kind": "measured", "source": basis_source},
        }
    else:
        distinct = {str(r.get("agent")) for r in rows if r.get("agent")}
        entry = {
            "id": measure.id,
            "label": measure.label,
            "unit": measure.unit,
            "kind": measure.kind,
            "value": float(len(distinct)),
            "basis": {"kind": "measured", "source": basis_source},
        }

    if group_by is not None:
        entry["buckets"] = _agent_buckets(measure, rows, group_by=group_by)
    return entry


def _agent_buckets(
    measure: MeasureDef,
    rows: Sequence[Mapping[str, Any]],
    *,
    group_by: str,
) -> list[dict[str, Any]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if group_by == "agent":
            key = str(row.get("agent") or "")
            if not key:
                continue
        elif group_by == "env":
            key = str(row.get("env") or "local")
        else:
            lifecycle = row.get("lifecycle")
            key = str(
                (lifecycle.get("stage") if isinstance(lifecycle, Mapping) else None)
                or row.get("stage")
                or "unknown"
            )
        grouped.setdefault(key, []).append(row)

    out: list[dict[str, Any]] = []
    for key, group_rows in sorted(grouped.items()):
        if measure.id == "deployed_agents":
            val: float | None = float(sum(1 for r in group_rows if _row_is_deployed(r)))
        elif measure.id == "eval_coverage":
            flags = [
                f
                for f in (_row_has_eval_coverage(r) for r in group_rows)
                if f is not None
            ]
            val = (sum(1 for f in flags if f) / len(flags)) if flags else None
        else:
            val = float(len({str(r.get("agent")) for r in group_rows if r.get("agent")}))
        bucket: dict[str, Any] = {"key": key, "label": key, "value": val}
        if group_by == "agent":
            bucket["agent"] = key
            envs = {str(r["env"]) for r in group_rows if r.get("env")}
            if len(envs) == 1:
                bucket["env"] = next(iter(envs))
        elif group_by == "env":
            bucket["env"] = key
        out.append(bucket)
    return out


def _latest_pass_rate_by_agent(
    evals_doc: Mapping[str, Any] | None,
) -> dict[str, float]:
    """Extract each agent's newest completed locally-runnable eval run pass rate."""
    if not isinstance(evals_doc, Mapping):
        return {}
    out: dict[str, float] = {}
    for doc in evals_doc.get("agents", ()):
        if not isinstance(doc, Mapping):
            continue
        agent = str(doc.get("agent") or "").strip()
        if not agent:
            continue
        raw_runs = doc.get("runs")
        if not isinstance(raw_runs, list):
            continue
        candidates: list[tuple[str, float]] = []
        for run in raw_runs:
            if not isinstance(run, Mapping):
                continue
            if str(run.get("state") or "").upper() != "COMPLETED":
                continue
            if run.get("runnable_locally") is False:
                continue
            engine = str(run.get("engine") or "").lower()
            source = str(run.get("source") or "").lower()
            if engine == "harbor" or source == "harbor":
                continue
            counts = run.get("counts") if isinstance(run.get("counts"), Mapping) else {}
            raw_total = counts.get("total", run.get("total"))
            raw_passed = counts.get("passed", run.get("passed"))
            if not (_is_finite_number(raw_total) and _is_finite_number(raw_passed)):
                continue
            total = float(raw_total)
            if total <= 0:
                continue
            at = str(run.get("finished_at") or run.get("created_at") or "")
            candidates.append((at, max(0.0, min(1.0, float(raw_passed) / total))))
        if candidates:
            candidates.sort(key=lambda pair: pair[0], reverse=True)
            out[agent] = candidates[0][1]
    return out


def project_evals_query(
    agents_doc: Mapping[str, Any],
    evals_doc: Mapping[str, Any] | None,
    request: SourceQueryRequest,
    *,
    canonical_source: str = "core.evals",
) -> dict[str, Any]:
    """Project `agents-list/v1` and `eval-runs-summary/v1` into `source-query/v1`."""
    catalog = core_eval_measures()
    selected = _resolve_requested_measures(
        catalog,
        request.measures,
        source_id=canonical_source,
        group_by=request.group_by,
    )

    rows = [
        row
        for row in agents_doc.get("rows", ())
        if isinstance(row, Mapping)
        and not row.get("unlisted")
        and (not request.agents or row.get("agent") in request.agents)
        and (request.env is None or row.get("env") == request.env)
    ]
    pass_rates = _latest_pass_rate_by_agent(evals_doc)
    scoped_agents = sorted({str(r["agent"]) for r in rows if r.get("agent")})
    if not scoped_agents and pass_rates and request.env is None:
        scoped_agents = sorted(
            a for a in pass_rates if not request.agents or a in request.agents
        )

    agent_envs: dict[str, set[str]] = {}
    agent_lifecycle_covered: dict[str, bool] = {}
    for row in rows:
        agent = str(row.get("agent") or "")
        if not agent:
            continue
        env_key = str(row.get("env") or "local")
        agent_envs.setdefault(agent, set()).add(env_key)
        cov = _row_has_eval_coverage(row)
        if cov is not None:
            agent_lifecycle_covered[agent] = (
                agent_lifecycle_covered.get(agent, False) or cov
            )

    start, end = _window_bounds(request.range_id)
    results: list[dict[str, Any]] = []
    for measure in selected:
        if measure.id == "pass_rate":
            measured_agents = [a for a in scoped_agents if a in pass_rates]
            if measured_agents:
                val: float | None = sum(pass_rates[a] for a in measured_agents) / len(
                    measured_agents
                )
                basis: dict[str, Any] = {
                    "kind": "measured",
                    "source": "eval_runs",
                    "label": "Latest eval runs",
                }
            else:
                val = None
                basis = {
                    "kind": "unmeasured",
                    "source": "eval_runs",
                    "label": "Latest eval runs",
                    "caveats": ["No completed eval runs found for scoped agents."],
                }
            entry: dict[str, Any] = {
                "id": measure.id,
                "label": measure.label,
                "unit": measure.unit,
                "kind": measure.kind,
                "value": val,
                "basis": basis,
                "coverage": {
                    "measured": len(measured_agents),
                    "in_scope": len(scoped_agents),
                },
            }
            if request.group_by == "agent":
                buckets: list[dict[str, Any]] = []
                for agent in measured_agents:
                    envs = agent_envs.get(agent, set())
                    b: dict[str, Any] = {
                        "key": agent,
                        "label": agent,
                        "value": pass_rates[agent],
                        "agent": agent,
                    }
                    if len(envs) == 1:
                        b["env"] = next(iter(envs))
                    buckets.append(b)
                entry["buckets"] = buckets
            elif request.group_by == "env":
                by_env: dict[str, set[str]] = {}
                for row in rows:
                    agent = str(row.get("agent") or "")
                    if agent:
                        by_env.setdefault(str(row.get("env") or "local"), set()).add(
                            agent
                        )
                env_buckets: list[dict[str, Any]] = []
                for env_key, env_agents in sorted(by_env.items()):
                    env_rates = [pass_rates[a] for a in env_agents if a in pass_rates]
                    env_val = (sum(env_rates) / len(env_rates)) if env_rates else None
                    env_buckets.append(
                        {
                            "key": env_key,
                            "label": env_key,
                            "value": env_val,
                            "env": env_key,
                        }
                    )
                entry["buckets"] = env_buckets
            results.append(entry)
        else:
            # eval_coverage: combine live completed eval runs with lifecycle stage coverage.
            covered_by_agent: dict[str, bool] = {}
            for agent in scoped_agents:
                if agent in pass_rates:
                    covered_by_agent[agent] = True
                elif agent in agent_lifecycle_covered:
                    covered_by_agent[agent] = agent_lifecycle_covered[agent]
                elif evals_doc is not None:
                    covered_by_agent[agent] = False
            if covered_by_agent:
                covered_count = sum(1 for ok in covered_by_agent.values() if ok)
                cov_val: float | None = covered_count / len(covered_by_agent)
                cov_basis: dict[str, Any] = {
                    "kind": "measured",
                    "source": "eval_runs",
                    "label": "Eval coverage",
                }
            else:
                cov_val = None
                cov_basis = {
                    "kind": "unmeasured",
                    "source": "catalog",
                    "caveats": ["No scoped agents found for eval coverage."],
                }
            cov_entry: dict[str, Any] = {
                "id": measure.id,
                "label": measure.label,
                "unit": measure.unit,
                "kind": measure.kind,
                "value": cov_val,
                "basis": cov_basis,
                "coverage": {
                    "measured": len(covered_by_agent),
                    "in_scope": len(scoped_agents),
                },
            }
            if request.group_by == "agent":
                cov_entry["buckets"] = [
                    {
                        "key": agent,
                        "label": agent,
                        "value": 1.0 if ok else 0.0,
                        "agent": agent,
                        **(
                            {"env": next(iter(agent_envs[agent]))}
                            if len(agent_envs.get(agent, set())) == 1
                            else {}
                        ),
                    }
                    for agent, ok in sorted(covered_by_agent.items())
                ]
            elif request.group_by == "env":
                by_env_cov: dict[str, set[str]] = {}
                for row in rows:
                    agent = str(row.get("agent") or "")
                    if agent:
                        by_env_cov.setdefault(str(row.get("env") or "local"), set()).add(
                            agent
                        )
                cov_entry["buckets"] = [
                    {
                        "key": env_key,
                        "label": env_key,
                        "env": env_key,
                        "value": (
                            sum(1 for a in env_agents if covered_by_agent.get(a))
                            / len([a for a in env_agents if a in covered_by_agent])
                        )
                        if any(a in covered_by_agent for a in env_agents)
                        else None,
                    }
                    for env_key, env_agents in sorted(by_env_cov.items())
                ]
            elif request.group_by == "stage":
                by_stage: dict[str, set[str]] = {}
                for row in rows:
                    agent = str(row.get("agent") or "")
                    if not agent:
                        continue
                    lc = row.get("lifecycle")
                    stage = str(
                        (lc.get("stage") if isinstance(lc, Mapping) else None)
                        or row.get("stage")
                        or "unknown"
                    )
                    by_stage.setdefault(stage, set()).add(agent)
                cov_entry["buckets"] = [
                    {
                        "key": stage,
                        "label": stage,
                        "value": (
                            sum(1 for a in st_agents if covered_by_agent.get(a))
                            / len([a for a in st_agents if a in covered_by_agent])
                        )
                        if any(a in covered_by_agent for a in st_agents)
                        else None,
                    }
                    for stage, st_agents in sorted(by_stage.items())
                ]
            results.append(cov_entry)

    notes = [str(n) for n in agents_doc.get("notes", ())]
    out: dict[str, Any] = {
        "schema": SOURCE_QUERY_SCHEMA,
        "source": canonical_source,
        "range": request.range_id,
        "start": start,
        "end": end,
        "measures": results,
        "notes": notes,
    }
    if request.group_by is not None:
        out["group_by"] = request.group_by
    if isinstance(evals_doc, Mapping) and isinstance(evals_doc.get("unread"), list):
        unread = [
            dict(u)
            for u in evals_doc["unread"]
            if isinstance(u, Mapping) and u.get("source") and u.get("reason")
        ]
        if unread:
            out["unread"] = unread
    return out


class _BuiltinFleetProvider:
    """Built-in provider backed by `fleet_metrics_document`."""

    dynamic_catalog = False
    kind: SourceKind = "builtin"

    def __init__(
        self,
        *,
        source_id: str,
        aliases: tuple[str, ...],
        measures: tuple[MeasureDef, ...],
        cwd: Path | None = None,
    ) -> None:
        self._source_id = source_id
        self._aliases = aliases
        self._measures = measures
        self._cwd = cwd

    @property
    def source_id(self) -> str:
        return self._source_id

    @property
    def aliases(self) -> Sequence[str]:
        return self._aliases

    def describe_measures(self, scope: SourceScope) -> Sequence[MeasureDef]:
        del scope
        return self._measures

    def query(self, request: SourceQueryRequest) -> Mapping[str, object]:
        from google.agents.cli._gcp_client import GcpClient
        from google.agents.cli.hub.cmd_fleet_metrics import fleet_metrics_document

        catalog_project = (
            request.catalog_projects[0] if request.catalog_projects else None
        )
        doc = fleet_metrics_document(
            GcpClient(),
            range_id=request.range_id,
            agents=request.agents,
            project=request.project,
            catalog_project=catalog_project,
            cwd=self._cwd,
        )
        return project_fleet_metrics_query(
            doc,
            request,
            canonical_source=self._source_id,
            allowed_measure_ids=tuple(m.id for m in self._measures),
        )


class _BuiltinSignalsProvider:
    """Built-in provider backed by `signals_document`."""

    source_id = "core.signals"
    aliases = ("signals",)
    kind: SourceKind = "builtin"
    dynamic_catalog = False

    def __init__(self, *, cwd: Path | None = None) -> None:
        self._cwd = cwd

    def describe_measures(self, scope: SourceScope) -> Sequence[MeasureDef]:
        del scope
        return core_signal_measures()

    def query(self, request: SourceQueryRequest) -> Mapping[str, object]:
        from google.agents.cli._gcp_client import GcpClient
        from google.agents.cli.hub.cmd_signals import signals_document

        catalog_project = (
            request.catalog_projects[0] if request.catalog_projects else None
        )
        doc = signals_document(
            GcpClient(),
            view="all",
            agents=request.agents,
            project=request.project,
            catalog_project=catalog_project,
            cwd=self._cwd,
        )
        return project_signals_query(doc, request, canonical_source=self.source_id)


class _BuiltinAgentsProvider:
    """Built-in provider backed by `agents_listing`."""

    source_id = "core.agents"
    aliases = ("agents",)
    kind: SourceKind = "builtin"
    dynamic_catalog = False

    def __init__(self, *, cwd: Path | None = None) -> None:
        self._cwd = cwd

    def describe_measures(self, scope: SourceScope) -> Sequence[MeasureDef]:
        del scope
        return core_agent_measures()

    def query(self, request: SourceQueryRequest) -> Mapping[str, object]:
        from google.agents.cli._gcp_client import GcpClient
        from google.agents.cli.extension._paths import user_config_root
        from google.agents.cli.extension._shared_sets import extension_set
        from google.agents.cli.hub.cmd_agents_list import agents_listing

        cwd = self._cwd or Path.cwd()
        user_dir = user_config_root()
        specs = extension_set(None, user_dir).extensions
        needs_lifecycle = (not request.measures) or ("eval_coverage" in request.measures)
        doc = agents_listing(
            GcpClient(),
            project=request.project,
            include_all=False,
            include_unlisted=False,
            refresh=False,
            cwd=cwd,
            extensions=specs,
            extension_rows=True,
            with_lifecycle=needs_lifecycle,
        )
        return project_agents_query(doc, request, canonical_source=self.source_id)


class _BuiltinEvalsProvider:
    """Built-in provider backed by `agents_listing` and `summarize_eval_runs`."""

    source_id = "core.evals"
    aliases = ("evals",)
    kind: SourceKind = "builtin"
    dynamic_catalog = False

    def __init__(self, *, cwd: Path | None = None) -> None:
        self._cwd = cwd

    def describe_measures(self, scope: SourceScope) -> Sequence[MeasureDef]:
        del scope
        return core_eval_measures()

    def query(self, request: SourceQueryRequest) -> Mapping[str, object]:
        from google.agents.cli._gcp_client import GcpClient
        from google.agents.cli.eval._bundles import summarize_eval_runs
        from google.agents.cli.extension._paths import user_config_root
        from google.agents.cli.extension._shared_sets import extension_set
        from google.agents.cli.hub.cmd_agents_list import agents_listing

        cwd = self._cwd or Path.cwd()
        user_dir = user_config_root()
        specs = extension_set(None, user_dir).extensions
        client = GcpClient()
        agents_doc = agents_listing(
            client,
            project=request.project,
            include_all=False,
            include_unlisted=False,
            refresh=False,
            cwd=cwd,
            extensions=specs,
            extension_rows=True,
            with_lifecycle=True,
        )
        scoped_agents = sorted(
            {
                str(r["agent"])
                for r in agents_doc.get("rows", ())
                if isinstance(r, Mapping)
                and not r.get("unlisted")
                and r.get("agent")
                and (not request.agents or r.get("agent") in request.agents)
                and (request.env is None or r.get("env") == request.env)
            }
        )
        evals_doc: Mapping[str, Any] | None = None
        if scoped_agents:
            catalog_project = (
                request.catalog_projects[0] if request.catalog_projects else None
            )
            evals_doc = summarize_eval_runs(
                scoped_agents,
                project=request.project,
                catalog_project=catalog_project,
                cwd=cwd,
                user_config_dir=user_dir,
                client=client,
            )
        return project_evals_query(
            agents_doc, evals_doc, request, canonical_source=self.source_id
        )


def project_billing_export_query(
    report: Any | None,
    request: SourceQueryRequest,
    *,
    canonical_source: str = "gcp.cloud_billing_export",
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    """Project a `BilledCostReport` (or setup/error state) into `source-query/v1`."""
    catalog = billing_export_measures()
    selected = _resolve_requested_measures(
        catalog,
        request.measures,
        source_id=canonical_source,
        group_by=request.group_by,
    )
    start_iso, end_iso = window_bounds(request.range_id)
    out_notes = list(notes)
    if report is not None:
        for note in report.notes:
            if note not in out_notes:
                out_notes.append(note)

    results: list[dict[str, Any]] = []
    if report is None:
        caveat = out_notes[0] if out_notes else "Cloud Billing export is not configured."
        unmeasured_basis: dict[str, Any] = {
            "kind": "unmeasured",
            "source": "cloud_billing_export",
            "label": "Unmeasured · Cloud Billing Export",
            "caveats": [caveat],
        }
        for m in selected:
            results.append(
                {
                    "id": m.id,
                    "label": m.label,
                    "unit": m.unit,
                    "kind": m.kind,
                    "value": None,
                    "basis": unmeasured_basis,
                }
            )
    else:
        reported_basis: dict[str, Any] = {
            "kind": "reported",
            "source": "cloud_billing_export",
            "label": "Reported · Cloud Billing Export",
        }
        for m in selected:
            if m.id == "project_vertex_spend":
                total = (
                    round(sum(p.net_usd for p in report.by_project), 6)
                    if report.by_project
                    else 0.0
                )
                buckets = [
                    {
                        "key": p.project,
                        "label": p.project,
                        "value": round(p.net_usd, 6),
                        "share": round(p.net_usd / total, 6) if total > 0 else None,
                        "basis": reported_basis,
                    }
                    for p in report.by_project
                ]
                results.append(
                    {
                        "id": m.id,
                        "label": m.label,
                        "unit": m.unit,
                        "kind": m.kind,
                        "value": total,
                        "basis": reported_basis,
                        "coverage": {
                            "measured": len(report.by_project),
                            "in_scope": len(report.by_project),
                        },
                        "buckets": buckets,
                    }
                )
            else:
                scoped_rows = [
                    row
                    for row in report.by_agent
                    if (not request.agents or row.agent in request.agents)
                    and (request.env is None or row.env == request.env)
                ]
                grouped: dict[tuple[str, str, str | None], float] = {}
                for row in scoped_rows:
                    if request.group_by == "project":
                        key_tuple = (row.project, row.project, None)
                    elif request.group_by == "env":
                        env_key = row.env or "default"
                        key_tuple = (env_key, env_key, row.env)
                    else:
                        key = (
                            f"{row.agent}:{row.env}"
                            if request.group_by is None and row.env
                            else row.agent
                        )
                        key_tuple = (key, row.agent, row.env)
                    grouped[key_tuple] = grouped.get(key_tuple, 0.0) + row.net_usd
                total = round(sum(grouped.values()), 6)
                sorted_groups = sorted(grouped.items(), key=lambda kv: (-kv[1], kv[0][0]))
                buckets = []
                for (key, agent_name, env_name), val in sorted_groups:
                    entry: dict[str, Any] = {
                        "key": key,
                        "label": key,
                        "value": round(val, 6),
                        "share": round(val / total, 6) if total > 0 else None,
                        "basis": reported_basis,
                    }
                    if request.group_by not in ("project", "env"):
                        entry["agent"] = agent_name
                    if env_name:
                        entry["env"] = env_name
                    buckets.append(entry)
                unattributed = round(
                    sum(p.unattributed_net_usd for p in report.by_project), 6
                )
                basis_out = dict(reported_basis)
                if unattributed > 0 and not scoped_rows:
                    basis_out["caveats"] = [
                        f"${unattributed:,.2f} in Vertex AI billed spend lacks `adk_agent` labels."
                    ]
                measured_agents = len({r.agent for r in scoped_rows})
                in_scope = len(request.agents) if request.agents else measured_agents
                results.append(
                    {
                        "id": m.id,
                        "label": m.label,
                        "unit": m.unit,
                        "kind": m.kind,
                        "value": total,
                        "basis": basis_out,
                        "coverage": {
                            "measured": measured_agents,
                            "in_scope": max(in_scope, measured_agents),
                        },
                        "buckets": buckets,
                    }
                )

    return {
        "schema": SOURCE_QUERY_SCHEMA,
        "source": canonical_source,
        "range": request.range_id,
        "start": start_iso,
        "end": end_iso,
        "group_by": request.group_by,
        "measures": results,
        "notes": out_notes,
    }


class _BuiltinBillingExportProvider:
    """Built-in provider reading Vertex AI billed spend from BigQuery billing export."""

    source_id = "gcp.cloud_billing_export"
    aliases = ("cloud_billing_export",)
    kind: SourceKind = "builtin"
    dynamic_catalog = False

    def __init__(
        self,
        *,
        cwd: Path | None = None,
        user_config_dir: Path | None = None,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._cwd = cwd
        self._user_config_dir = user_config_dir
        self._client_factory = client_factory

    def describe_measures(self, scope: SourceScope) -> Sequence[MeasureDef]:
        del scope
        return billing_export_measures()

    def query(self, request: SourceQueryRequest) -> Mapping[str, object]:
        from google.agents.cli._gcp_client import GcpClient
        from google.agents.cli.deployments.pricing._billed import (
            BilledCostReader,
            resolve_billing_export_table,
        )
        from google.agents.cli.deployments.pricing._types import parse_iso_datetime

        notes: list[str] = []
        table: tuple[str, str, str] | None = None
        try:
            table = resolve_billing_export_table(user_config_dir=self._user_config_dir)
        except ValueError as exc:
            notes.append(str(exc))

        project_ids = tuple(
            dict.fromkeys(
                p
                for p in (request.project, *request.catalog_projects)
                if isinstance(p, str) and p.strip()
            )
        )
        if table is None and not notes:
            notes.append(
                "Configure `billing_export` (`project.dataset.table`) in hub.yaml "
                "or AGENTS_CLI_BILLING_EXPORT."
            )
        elif table is not None and not project_ids:
            notes.append("No Google Cloud project is configured for billing query.")

        report = None
        if table is not None and project_ids and not notes:
            start_iso, end_iso = window_bounds(request.range_id)
            start_dt = parse_iso_datetime(start_iso)
            end_dt = parse_iso_datetime(end_iso)
            assert start_dt is not None and end_dt is not None
            client = (
                self._client_factory()
                if self._client_factory is not None
                else GcpClient()
            )
            billing_proj = request.project or table[0]
            report = BilledCostReader().query(
                client,
                billing_project=billing_proj,
                table=table,
                project_ids=project_ids,
                start=start_dt,
                until=end_dt,
                notes=notes,
            )

        return project_billing_export_query(
            report,
            request,
            canonical_source=self.source_id,
            notes=notes,
        )


class ProviderRegistry:
    """In-memory registry resolving source IDs and aliases to `DataSourceProvider`s."""

    def __init__(self, providers: Iterable[DataSourceProvider] = ()) -> None:
        self._providers: dict[str, DataSourceProvider] = {}
        self._aliases: dict[str, str] = {}
        for provider in providers:
            self.register(provider)

    def register(self, provider: DataSourceProvider, *, replace: bool = False) -> None:
        source_id = provider.source_id
        if not _SOURCE_ID_RE.fullmatch(source_id):
            raise ValueError(
                f"Invalid source_id {source_id!r}; must match {_SOURCE_ID_RE.pattern}."
            )
        if source_id in self._providers and not replace:
            raise ValueError(f"Provider {source_id!r} is already registered.")
        self._providers[source_id] = provider
        self._aliases[source_id] = source_id
        for alias in provider.aliases:
            if not _SOURCE_ID_RE.fullmatch(alias):
                raise ValueError(f"Invalid source alias {alias!r}.")
            if (
                alias in self._aliases
                and self._aliases[alias] != source_id
                and not replace
            ):
                raise ValueError(f"Alias {alias!r} is already registered.")
            self._aliases[alias] = source_id

    def resolve(self, source_id: str) -> DataSourceProvider | None:
        canonical = self._aliases.get(source_id)
        if canonical is None:
            return None
        return self._providers.get(canonical)

    def providers(self) -> tuple[DataSourceProvider, ...]:
        return tuple(self._providers.values())


def default_provider_registry(
    *,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    extensions: Sequence[ExtensionSpec] = (),
) -> ProviderRegistry:
    """Return a `ProviderRegistry` pre-populated with core and extension providers."""
    providers: list[DataSourceProvider] = [
        _BuiltinFleetProvider(
            source_id="gcp.cloud_monitoring",
            aliases=("cloud_monitoring",),
            measures=cloud_monitoring_measures(),
            cwd=cwd,
        ),
        _BuiltinFleetProvider(
            source_id="gcp.cloud_trace",
            aliases=("cloud_trace",),
            measures=cloud_trace_measures(),
            cwd=cwd,
        ),
        _BuiltinFleetProvider(
            source_id="fleet_metrics",
            aliases=(),
            measures=fleet_metric_measures(),
            cwd=cwd,
        ),
        _BuiltinBillingExportProvider(cwd=cwd, user_config_dir=user_config_dir),
        _BuiltinSignalsProvider(cwd=cwd),
        _BuiltinAgentsProvider(cwd=cwd),
        _BuiltinEvalsProvider(cwd=cwd),
    ]
    if extensions:
        from google.agents.cli.extension._hub_hooks import has_hub_hook
        from google.agents.cli.hub.sources.extensions import ExtensionSourceProvider

        seen: set[str] = {p.source_id for p in providers}
        for spec in extensions:
            if spec.scope != "user" or not has_hub_hook(spec, ("metrics",)):
                continue
            ext_provider = ExtensionSourceProvider(spec, cwd=cwd)
            if ext_provider.source_id in seen:
                continue
            seen.add(ext_provider.source_id)
            providers.append(ext_provider)
    return ProviderRegistry(providers)


@runtime_checkable
class _CatalogProvider(Protocol):
    def describe_catalog(
        self, scope: SourceScope
    ) -> tuple[Sequence[MeasureDef], Sequence[str], Sequence[Mapping[str, Any]]]: ...


def collect_source_catalog(
    source_id: str,
    *,
    scope: SourceScope | None = None,
    registry: ProviderRegistry | None = None,
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a `source-catalog/v1` document for `source_id`."""
    if not _SOURCE_ID_RE.fullmatch(source_id):
        raise ValueError(f"Invalid source id {source_id!r}.")
    active_registry = registry or default_provider_registry()
    provider = active_registry.resolve(source_id)
    if provider is None:
        raise SourceNotFoundError(f"Unknown data source {source_id!r}.")
    active_scope = scope or SourceScope()
    all_notes = list(notes)
    unread: list[dict[str, Any]] = []
    if isinstance(provider, _CatalogProvider):
        measures, cat_notes, cat_unread = provider.describe_catalog(active_scope)
        all_notes.extend(cat_notes)
        unread = [dict(u) for u in cat_unread]
    else:
        measures = provider.describe_measures(active_scope)
    doc: dict[str, Any] = {
        "schema": SOURCE_CATALOG_SCHEMA,
        "source": provider.source_id,
        "measures": [m.to_dict() for m in measures],
        "cached_at": None,
        "notes": all_notes,
    }
    if unread:
        doc["unread"] = unread
    return doc


def run_source_query(
    request: SourceQueryRequest,
    *,
    registry: ProviderRegistry | None = None,
) -> Mapping[str, object]:
    """Validate and execute `request` against `registry`, returning `source-query/v1`."""
    validate_query_request(request)
    active_registry = registry or default_provider_registry()
    provider = active_registry.resolve(request.source)
    if provider is None:
        raise SourceNotFoundError(f"Unknown data source {request.source!r}.")
    return provider.query(request)
