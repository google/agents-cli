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

"""Open data source discovery, catalog, and query projection for extensions."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from google.agents.cli._gcp_client import GcpClient
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli.extension._hook_dispatch import HookRunner, hook_runner
from google.agents.cli.extension._hub_hooks import has_hub_hook
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._spec import ExtensionSpec, StaticMetricSpec
from google.agents.cli.hub.contracts.sources import (
    MeasureDef,
    MetricKind,
    MetricUnit,
    SourceCategory,
    SourceDeclaration,
    SourceKind,
    SourceQueryRequest,
    SourceRequirement,
    SourceScope,
    SourceStatus,
)
from google.agents.cli.hub.fleet import RecordEntry
from google.agents.cli.hub.metrics_hook import (
    LEGACY_METRICS_UNITS,
    parse_metrics_hook_answer,
)
from google.agents.cli.hub.owners import (
    MAX_ASKS,
    PARALLEL,
    HookAsk,
    fan_out_hooks,
    fleet_hook_asks,
)
from google.agents.cli.hub.remote import extension_fleet_records
from google.agents.cli.hub.unread import unread_of

_SOURCE_QUERY_SCHEMA = "source-query/v1"
_SOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")

_RESERVED_BUILTIN_ALIASES = frozenset(
    {
        "cloud_monitoring",
        "cloud_trace",
        "fleet_metrics",
        "signals",
        "agents",
    }
)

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

_KIND_MAP: dict[str, MetricKind] = {
    "count": "count",
    "ratio": "ratio",
    "percentile": "percentile",
    "flow": "flow",
    "stock": "stock",
}

RecordsLoader = Callable[[SourceScope, list[str]], Sequence[RecordEntry]]


def extension_source_id(name: str) -> str:
    """Return canonical dotted source ID for an extension name."""
    return name if name.startswith("ext.") else f"ext.{name}"


def resolve_extension_hook_window(range_id: str) -> tuple[str, str | None]:
    """Map an open query `range_id` to an extension hook `--window` plus caveat note."""
    if range_id == "1d":
        return "24h", None
    if range_id == "7d":
        return "7d", None
    if range_id in ("1h", "6h"):
        return (
            "24h",
            f"Extension metrics hooks report 24h and 7d windows; showing 24h for requested {range_id}.",
        )
    return (
        "7d",
        f"Extension metrics hooks report 24h and 7d windows; showing 7d for requested {range_id}.",
    )


def static_metric_to_measure_def(spec: StaticMetricSpec) -> MeasureDef:
    """Convert manifest `StaticMetricSpec` into canonical `MeasureDef`."""
    unit = _UNIT_MAP.get(spec.unit, "custom")
    kind = _KIND_MAP.get(spec.kind, "count")
    return MeasureDef(
        id=spec.id,
        label=spec.label,
        unit=unit,
        kind=kind,
        unit_label=spec.unit_label,
        dimensions=spec.dimensions,
        caveats=spec.caveats,
    )


def _infer_kind(raw_kind: object, *, aggregate: str, unit: str) -> MetricKind:
    if isinstance(raw_kind, str) and raw_kind in _KIND_MAP:
        return _KIND_MAP[raw_kind]
    if aggregate == "latest":
        return "stock"
    if aggregate == "avg":
        return "ratio" if unit == "ratio" else "stock"
    if unit == "usd":
        return "flow"
    return "count"


class _ExtensionSourceDeclaration:
    """Zero-subprocess `SourceDeclaration` derived from an installed extension spec."""

    def __init__(self, spec: ExtensionSpec) -> None:
        self._spec = spec
        self._has_hook = has_hub_hook(spec, ("metrics",))
        self.source_id = extension_source_id(spec.name)
        self.label = spec.display_name or spec.name
        self.category: SourceCategory = (
            "cost" if any(m.unit == "usd" for m in spec.static_metrics) else "reliability"
        )
        self.feeds = ("views", "metrics")
        self.kind: SourceKind = "extension"
        self.dynamic_catalog = bool(
            spec.dynamic_catalog or (not spec.static_metrics and self._has_hook)
        )
        self.measures: tuple[MeasureDef, ...] | None = tuple(
            static_metric_to_measure_def(m) for m in spec.static_metrics
        )

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        del scope
        return ()

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        del scope
        if self._has_hook:
            return (), None, None
        return (
            (),
            "unavailable",
            f"Extension {self._spec.name} does not declare a hub.{self._spec.name}.metrics hook.",
        )


def extension_source_declarations(
    specs: Sequence[ExtensionSpec],
) -> tuple[SourceDeclaration, ...]:
    """Return zero-subprocess `SourceDeclaration`s for user-scope metrics extensions."""
    decls: list[SourceDeclaration] = []
    seen_ids: set[str] = set()
    for spec in specs:
        if spec.scope != "user":
            continue
        has_hook = has_hub_hook(spec, ("metrics",))
        if not (has_hook or spec.static_metrics or spec.dynamic_catalog):
            continue
        source_id = extension_source_id(spec.name)
        if not _SOURCE_ID_RE.fullmatch(source_id) or source_id in seen_ids:
            continue
        seen_ids.add(source_id)
        decls.append(_ExtensionSourceDeclaration(spec))
    return tuple(decls)


def _bound_note(note: str | None) -> str | None:
    if not note:
        return None
    cleaned = " ".join(note.split())
    return cleaned if len(cleaned) <= 500 else f"{cleaned[:499]}\u2026"


def parse_extension_hook_answer(
    source: HookAsk, expected_window: str, printed: Any, notes: list[str]
) -> dict[str, Any] | None:
    """Validate and normalize one `hub.<ext>.metrics` hook answer."""
    return parse_metrics_hook_answer(
        source, expected_window, printed, notes, strict_legacy=False
    )


class ExtensionSourceProvider:
    """`DataSourceProvider` querying a single extension's `hub.<name>.metrics` hook."""

    def __init__(
        self,
        spec: ExtensionSpec,
        *,
        cwd: Path | None = None,
        run_hook: HookRunner | None = None,
        records: Sequence[RecordEntry] | None = None,
        records_loader: RecordsLoader | None = None,
    ) -> None:
        self._spec = spec
        self._cwd = cwd
        self._run_hook = run_hook
        self._records = tuple(records) if records is not None else None
        self._records_loader = records_loader
        self._source_id = extension_source_id(spec.name)
        alias_ok = (
            _SOURCE_ID_RE.fullmatch(spec.name)
            and spec.name not in _RESERVED_BUILTIN_ALIASES
            and not spec.name.startswith("ext.")
        )
        self._aliases: tuple[str, ...] = (spec.name,) if alias_ok else ()

    @property
    def spec(self) -> ExtensionSpec:
        return self._spec

    @property
    def source_id(self) -> str:
        return self._source_id

    @property
    def aliases(self) -> Sequence[str]:
        return self._aliases

    @property
    def kind(self) -> SourceKind:
        return "extension"

    @property
    def dynamic_catalog(self) -> bool:
        return bool(self._spec.dynamic_catalog or not self._spec.static_metrics)

    def _load_records(
        self, scope: SourceScope, notes: list[str]
    ) -> Sequence[RecordEntry]:
        if self._records is not None:
            return self._records
        if self._records_loader is not None:
            return self._records_loader(scope, notes)
        needs_catalog = bool(self._spec.serves_targets) or has_hub_hook(
            self._spec, ("agents", "list")
        )
        if not needs_catalog:
            return ()
        homes = list(scope.catalog_projects)
        if scope.project and scope.project not in homes:
            homes.insert(0, scope.project)
        if not homes:
            cwd = self._cwd or Path.cwd()
            homes = list(scan_local_workspace(cwd, user_config_root()).projects)
        if not homes:
            return ()
        return extension_fleet_records(GcpClient(), homes, [self._spec], notes)

    def fetch_hook_batch(self, window: str, scope: SourceScope) -> dict[str, Any]:
        """Run ONLY this single extension's metrics hook and return normalized batch data."""
        notes: list[str] = []
        records = self._load_records(scope, notes)
        asks = fleet_hook_asks(
            [self._spec],
            ("metrics",),
            records,
            notes,
            lambda ext, fleet: [
                "hub",
                ext,
                "metrics",
                "--window",
                window,
                *(["--fleet", fleet] if fleet else []),
                "--json",
            ],
        )
        active_runner = self._run_hook or hook_runner(
            user_scope=True,
            id_token=lambda args: "--fleet" in args,
        )
        results = fan_out_hooks(
            asks,
            active_runner,
            notes,
            max_asks=MAX_ASKS,
            parallel=PARALLEL,
            cap_note=lambda limit, total: (
                f"Asked the first {limit} of {total} fleets for metrics."
            ),
        )
        answers = [
            parsed
            for source, out in results
            if (parsed := parse_extension_hook_answer(source, window, out, notes))
            is not None
        ]
        unread = [
            unread_of(ask.extension, ask.label, ask.fleet, out)
            for ask, out in results
            if isinstance(out, str)
        ]
        batch: dict[str, Any] = {
            "window": window,
            "answers": answers,
            "notes": notes,
        }
        if unread:
            batch["unread"] = unread
        return batch

    def describe_catalog(
        self, scope: SourceScope
    ) -> tuple[tuple[MeasureDef, ...], list[str], list[dict[str, Any]]]:
        """Return measures for this extension, running the hook only when catalog is dynamic."""
        static_defs = tuple(
            static_metric_to_measure_def(m) for m in self._spec.static_metrics
        )
        if not self.dynamic_catalog and static_defs:
            return static_defs, [], []

        batch = self.fetch_hook_batch("7d", scope)
        by_id: dict[str, MeasureDef] = {m.id: m for m in static_defs}
        row_dims: list[str] = []
        for ans in batch.get("answers", ()):
            for row in ans.get("rows", ()):
                if row.get("agent") and "agent" not in row_dims:
                    row_dims.append("agent")
                if row.get("env") and "env" not in row_dims:
                    row_dims.append("env")
                if row.get("fleet") and "fleet" not in row_dims:
                    row_dims.append("fleet")
                for dim in row.get("dimensions") or {}:
                    if str(dim) not in row_dims:
                        row_dims.append(str(dim))
        for ans in batch.get("answers", ()):
            for raw_m in ans.get("metrics", ()):
                mdef = _measure_def_from_hook_metric(raw_m, row_dims=row_dims)
                by_id[mdef.id] = mdef
        return (
            tuple(by_id.values()),
            list(batch.get("notes", ())),
            list(batch.get("unread", ())),
        )

    def describe_measures(self, scope: SourceScope) -> Sequence[MeasureDef]:
        return self.describe_catalog(scope)[0]

    def query(self, request: SourceQueryRequest) -> dict[str, Any]:
        hook_window, window_note = resolve_extension_hook_window(request.range_id)
        scope = SourceScope(
            project=request.project, catalog_projects=request.catalog_projects
        )
        batch = self.fetch_hook_batch(hook_window, scope)
        return project_extension_hook_batch(
            self._spec, batch, request, window_note=window_note
        )


def _measure_def_from_hook_metric(
    raw_m: Mapping[str, Any], *, row_dims: Sequence[str] = ()
) -> MeasureDef:
    unit = _UNIT_MAP.get(str(raw_m.get("unit", "custom")), "custom")
    kind = _infer_kind(
        raw_m.get("kind"),
        aggregate=str(raw_m.get("aggregate", "sum")),
        unit=unit,
    )
    declared_dims = tuple(str(d) for d in raw_m.get("dimensions", ()))
    dims = declared_dims if declared_dims else tuple(row_dims or ("agent",))
    unit_label = raw_m.get("unit_label")
    caveats = tuple(str(c) for c in raw_m.get("caveats", ()))
    return MeasureDef(
        id=str(raw_m["id"]),
        label=str(raw_m["label"]),
        unit=unit,
        kind=kind,
        unit_label=str(unit_label) if isinstance(unit_label, str) else None,
        dimensions=dims,
        caveats=caveats,
    )


def _metric_catalog_from_batch(
    spec: ExtensionSpec, batch: Mapping[str, Any]
) -> tuple[dict[str, tuple[MeasureDef, str]], list[str]]:
    row_dims: list[str] = []
    for ans in batch.get("answers", ()):
        for row in ans.get("rows", ()):
            for key in ("agent", "env", "fleet"):
                if row.get(key) and key not in row_dims:
                    row_dims.append(key)
            for dim in row.get("dimensions") or {}:
                if str(dim) not in row_dims:
                    row_dims.append(str(dim))

    by_id: dict[str, tuple[MeasureDef, str]] = {}
    for static_m in spec.static_metrics:
        mdef = static_metric_to_measure_def(static_m)
        default_agg = (
            "latest"
            if mdef.kind == "stock"
            else ("avg" if mdef.kind == "ratio" else "sum")
        )
        by_id[mdef.id] = (mdef, default_agg)

    for ans in batch.get("answers", ()):
        for raw_m in ans.get("metrics", ()):
            mdef = _measure_def_from_hook_metric(raw_m, row_dims=row_dims)
            by_id[mdef.id] = (mdef, str(raw_m.get("aggregate", "sum")))
    return by_id, row_dims


def _aggregate_group_value(
    vals: Sequence[float],
    *,
    aggregate: str,
    kind: MetricKind,
    default_source: str,
) -> tuple[float | None, dict[str, Any]]:
    if not vals:
        return None, {"kind": "unmeasured", "source": default_source}
    if len(vals) == 1:
        return vals[0], {"kind": "reported", "source": default_source}
    if aggregate == "sum":
        return sum(vals), {"kind": "reported", "source": default_source}
    if aggregate == "latest" and kind == "stock":
        return sum(vals), {"kind": "reported", "source": default_source}
    return None, {
        "kind": "unmeasured",
        "source": default_source,
        "caveats": [
            f"Multi-row {kind} cannot be averaged across rows without denominator counts."
        ],
    }


def _row_matches_filters(row: Mapping[str, Any], request: SourceQueryRequest) -> bool:
    if request.agents and row.get("agent") not in request.agents:
        return False
    if request.env is not None and row.get("env") != request.env:
        return False
    return True


def _bucket_key_for_row(row: Mapping[str, Any], group_by: str) -> str | None:
    if group_by in ("agent", "env", "fleet"):
        val = row.get(group_by)
        return str(val) if isinstance(val, str) and val else None
    dims = row.get("dimensions")
    if isinstance(dims, Mapping):
        val = dims.get(group_by)
        if isinstance(val, str) and val:
            return val
    return None


def _merge_basis_caveats(
    basis: dict[str, Any], extra_caveats: Sequence[str]
) -> dict[str, Any]:
    if not extra_caveats:
        return basis
    merged = list(basis.get("caveats", ()))
    for caveat in extra_caveats:
        if caveat not in merged:
            merged.append(caveat)
    return {**basis, "caveats": merged}


def project_extension_hook_batch(
    spec: ExtensionSpec,
    batch: Mapping[str, Any],
    request: SourceQueryRequest,
    *,
    window_note: str | None = None,
) -> dict[str, Any]:
    """Project a single extension's hook batch into `source-query/v1`."""
    from google.agents.cli.hub.sources.query import (
        MeasureNotFoundError,
        window_bounds,
    )

    source_id = extension_source_id(spec.name)
    answers = list(batch.get("answers", ()))
    unread = [dict(u) for u in batch.get("unread", ()) if isinstance(u, Mapping)]
    notes = [str(n) for n in batch.get("notes", ())]
    if window_note and window_note not in notes:
        notes.insert(0, window_note)

    catalog_map, _ = _metric_catalog_from_batch(spec, batch)
    hook_metric_ids = {
        str(m["id"]) for ans in answers for m in ans.get("metrics", ()) if "id" in m
    }

    selected: list[tuple[MeasureDef, str]] = []
    if not request.measures:
        selected = [
            catalog_map[mid]
            for mid in catalog_map
            if mid in hook_metric_ids or not hook_metric_ids
        ]
        if not selected and catalog_map:
            selected = list(catalog_map.values())
    else:
        seen_req: set[str] = set()
        for mid in request.measures:
            if mid in seen_req:
                continue
            seen_req.add(mid)
            item = catalog_map.get(mid)
            if item is None:
                if unread:
                    fallback = MeasureDef(
                        id=mid,
                        label=mid,
                        unit="custom",
                        kind="count",
                    )
                    item = (fallback, "sum")
                else:
                    raise MeasureNotFoundError(
                        f"Unknown measure {mid!r} for source {source_id!r}."
                    )
            selected.append(item)

    if request.group_by is not None:
        for mdef, _ in selected:
            if mdef.dimensions and request.group_by not in mdef.dimensions:
                supported = ", ".join(mdef.dimensions) or "(none)"
                raise MeasureNotFoundError(
                    f"Measure {mdef.id!r} on {source_id!r} does not support "
                    f"group_by={request.group_by!r} (supported: {supported})."
                )

    all_rows = [
        row
        for ans in answers
        for row in ans.get("rows", ())
        if isinstance(row, Mapping) and _row_matches_filters(row, request)
    ]
    top_basis: dict[str, Any] | None = None
    for ans in answers:
        b = ans.get("basis")
        if isinstance(b, Mapping):
            top_basis = dict(b)
            break

    filtered_scope = bool(request.agents or request.env is not None)
    hook_window = str(
        batch.get("window") or resolve_extension_hook_window(request.range_id)[0]
    )
    measures_out: list[dict[str, Any]] = []

    for mdef, aggregate in selected:
        mid = mdef.id
        if mid not in hook_metric_ids:
            reason = (
                _bound_note(str(unread[0].get("reason")))
                if unread
                else f"{mid} is not reported by {spec.name} for window {hook_window}."
            )
            unmeasured_basis = _merge_basis_caveats(
                {
                    "kind": "unmeasured",
                    "source": source_id,
                    **({"caveats": [reason]} if reason else {}),
                },
                mdef.caveats,
            )
            entry: dict[str, Any] = {
                "id": mdef.id,
                "label": mdef.label,
                "unit": mdef.unit,
                "kind": mdef.kind,
                "value": None,
                "basis": unmeasured_basis,
            }
            if mdef.unit_label is not None:
                entry["unit_label"] = mdef.unit_label
            if request.group_by is not None:
                entry["buckets"] = []
            measures_out.append(entry)
            continue

        row_vals: list[float] = []
        for row in all_rows:
            val = row.get("values", {}).get(mid)
            if isinstance(val, int | float) and not isinstance(val, bool):
                row_vals.append(float(val))

        hook_totals = [
            ans.get("totals", {}).get(mid)
            for ans in answers
            if mid in {str(m["id"]) for m in ans.get("metrics", ())}
        ]
        basis_doc: dict[str, Any] = (
            dict(top_basis)
            if top_basis is not None
            else {"kind": "reported", "source": source_id}
        )
        total_val: float | None
        if not filtered_scope:
            known_totals = [
                float(t)
                for t in hook_totals
                if isinstance(t, int | float) and not isinstance(t, bool)
            ]
            if known_totals:
                if aggregate == "sum":
                    total_val = sum(known_totals)
                elif len(known_totals) == 1:
                    total_val = known_totals[0]
                elif mdef.kind == "stock" and aggregate == "latest":
                    total_val = sum(known_totals)
                else:
                    total_val, basis_doc = _aggregate_group_value(
                        row_vals,
                        aggregate=aggregate,
                        kind=mdef.kind,
                        default_source=source_id,
                    )
            else:
                total_val, basis_doc = _aggregate_group_value(
                    row_vals,
                    aggregate=aggregate,
                    kind=mdef.kind,
                    default_source=source_id,
                )
        else:
            total_val, basis_doc = _aggregate_group_value(
                row_vals,
                aggregate=aggregate,
                kind=mdef.kind,
                default_source=source_id,
            )

        measured_entry: dict[str, Any] = {
            "id": mdef.id,
            "label": mdef.label,
            "unit": mdef.unit,
            "kind": mdef.kind,
            "value": total_val,
            "basis": _merge_basis_caveats(basis_doc, mdef.caveats),
        }
        if mdef.unit_label is not None:
            measured_entry["unit_label"] = mdef.unit_label
        if request.group_by is not None:
            measured_entry["buckets"] = _extension_buckets(
                mdef,
                all_rows,
                group_by=request.group_by,
                aggregate=aggregate,
                total_value=total_val,
                source_id=source_id,
            )
        measures_out.append(measured_entry)

    start_iso, end_iso = window_bounds(request.range_id)
    out: dict[str, Any] = {
        "schema": _SOURCE_QUERY_SCHEMA,
        "source": source_id,
        "range": request.range_id,
        "start": start_iso,
        "end": end_iso,
        "measures": measures_out,
        "notes": notes,
    }
    if request.group_by is not None:
        out["group_by"] = request.group_by
    if unread:
        out["unread"] = unread
    return out


def _extension_buckets(
    measure: MeasureDef,
    rows: Sequence[Mapping[str, Any]],
    *,
    group_by: str,
    aggregate: str,
    total_value: float | None,
    source_id: str,
) -> list[dict[str, Any]]:
    grouped: dict[str, list[tuple[Mapping[str, Any], float]]] = {}
    for row in rows:
        key = _bucket_key_for_row(row, group_by)
        if key is None:
            continue
        val = row.get("values", {}).get(measure.id)
        if isinstance(val, int | float) and not isinstance(val, bool):
            grouped.setdefault(key, []).append((row, float(val)))

    additive = aggregate == "sum" or (aggregate == "latest" and measure.kind == "stock")
    total_num = (
        float(total_value)
        if additive and isinstance(total_value, int | float) and total_value > 0
        else None
    )
    buckets: list[dict[str, Any]] = []
    for key, pairs in grouped.items():
        group_rows = [p[0] for p in pairs]
        vals = [p[1] for p in pairs]
        agg_val, basis = _aggregate_group_value(
            vals,
            aggregate=aggregate,
            kind=measure.kind,
            default_source=source_id,
        )
        labels = {str(r["label"]) for r in group_rows if r.get("label")}
        bucket_label = next(iter(labels)) if len(labels) == 1 else key
        bucket: dict[str, Any] = {
            "key": key,
            "label": bucket_label,
            "value": agg_val,
        }
        if group_by == "agent":
            bucket["agent"] = key
            envs = {str(r["env"]) for r in group_rows if r.get("env")}
            if len(envs) == 1:
                bucket["env"] = next(iter(envs))
        else:
            agents = {str(r["agent"]) for r in group_rows if r.get("agent")}
            if len(agents) == 1:
                bucket["agent"] = next(iter(agents))
            if group_by == "env":
                bucket["env"] = key
            else:
                envs = {str(r["env"]) for r in group_rows if r.get("env")}
                if len(envs) == 1:
                    bucket["env"] = next(iter(envs))
        if basis.get("kind") == "unmeasured":
            bucket["basis"] = basis
        if total_num is not None and agg_val is not None:
            bucket["share"] = max(0.0, min(1.0, agg_val / total_num))
        buckets.append(bucket)
    return buckets


def try_project_metrics_v1_for_extension(
    metrics_doc: Mapping[str, Any],
    spec: ExtensionSpec,
    request: SourceQueryRequest,
    *,
    window_note: str | None = None,
) -> dict[str, Any] | None:
    """Slice a warmed `metrics/v1` cache entry for one extension when compatible, else None."""
    if request.group_by is not None and request.group_by not in (
        "agent",
        "env",
        "fleet",
    ):
        return None
    for u in metrics_doc.get("unread", ()):
        if isinstance(u, Mapping) and u.get("source") == spec.name:
            return None

    static_by_id = {m.id: static_metric_to_measure_def(m) for m in spec.static_metrics}
    ext_metrics: list[dict[str, Any]] = []
    ext_totals: dict[str, float | None] = {}
    for metric in metrics_doc.get("metrics", ()):
        if not isinstance(metric, Mapping):
            continue
        sources = [
            s
            for s in metric.get("sources", ())
            if isinstance(s, Mapping) and s.get("extension") == spec.name
        ]
        if not sources:
            continue
        mid = str(metric["id"])
        static_def = static_by_id.get(mid)
        m_doc: dict[str, Any] = {
            "id": mid,
            "label": static_def.label if static_def else str(metric["label"]),
            "unit": str(metric["unit"]),
            "aggregate": str(metric["aggregate"]),
        }
        if static_def is not None:
            m_doc["kind"] = static_def.kind
            if static_def.dimensions:
                m_doc["dimensions"] = list(static_def.dimensions)
            if static_def.caveats:
                m_doc["caveats"] = list(static_def.caveats)
        ext_metrics.append(m_doc)
        known_src_totals = [
            float(s["total"])
            for s in sources
            if isinstance(s.get("total"), int | float)
            and not isinstance(s.get("total"), bool)
        ]
        if known_src_totals:
            if m_doc["aggregate"] == "sum":
                ext_totals[mid] = sum(known_src_totals)
            elif len(known_src_totals) == 1:
                ext_totals[mid] = known_src_totals[0]

    metric_ids = {m["id"] for m in ext_metrics}
    # If requested measures include non-legacy measures absent from metrics/v1, fall back to
    # running the extension hook directly.
    if not request.measures:
        if any(
            mid not in metric_ids and static_def.unit not in LEGACY_METRICS_UNITS
            for mid, static_def in static_by_id.items()
        ):
            return None
    else:
        for mid in request.measures:
            if mid not in metric_ids:
                static_def = static_by_id.get(mid)
                if static_def is not None and static_def.unit not in LEGACY_METRICS_UNITS:
                    return None

    ext_rows = [
        {
            "agent": row.get("agent"),
            "env": row.get("env"),
            "extension": spec.name,
            "fleet": row.get("fleet"),
            "values": dict(row.get("values", {})),
        }
        for row in metrics_doc.get("rows", ())
        if isinstance(row, Mapping) and row.get("extension") == spec.name
    ]
    if not ext_metrics and not ext_rows:
        return None

    batch = {
        "window": str(metrics_doc.get("window") or "7d"),
        "answers": [
            {
                "extension": spec.name,
                "label": spec.display_name or spec.name,
                "fleet": None,
                "metrics": ext_metrics,
                "rows": ext_rows,
                "totals": ext_totals,
            }
        ],
        "notes": [],
    }
    return project_extension_hook_batch(spec, batch, request, window_note=window_note)
