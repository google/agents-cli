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

"""Fleet metrics from extensions, as `metrics/v1`.

Every user-scope extension that declares `hub.<name>.metrics`
(`metrics-hook.schema.json`) is asked for a window. One that serves fleets (its
manifest's `acc.serves.targets`, or a catalog record of a target it owns) is
asked once per fleet the catalog names for it, with `--fleet`, as for rows, and
never without one; any other once, without a fleet, about core's agents.
Each answer says what it measures (id, label, unit, aggregate), the values per
agent row and the totals, always as the signed-in person. Core keeps only what
fits the schema, with one note per source counting whatever it drops, and
merges the answers: metrics with the same id, unit and aggregate are one entry,
and a `sum` metric's total adds up the sources' totals with a per-source
breakdown. Nothing a hook prints fails the read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from google.agents.cli.extension._hook_dispatch import HookRunner
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub.fleet import RecordEntry
from google.agents.cli.hub.metrics_hook import (
    AGGREGATES,
    MAX_HOOK_NOTES,
    MAX_LABEL,
    MAX_METRIC_ID,
    MAX_METRICS,
    MAX_ROWS,
    MAX_VALUE,
    parse_metrics_hook_answer,
)
from google.agents.cli.hub.metrics_hook import (
    LEGACY_METRICS_UNITS as UNITS,
)
from google.agents.cli.hub.metrics_hook import (
    finite_or_none as _finite,
)
from google.agents.cli.hub.metrics_hook import (
    validate_hook_value as _validate_value,
)
from google.agents.cli.hub.owners import (
    MAX_ASKS,
    PARALLEL,
    HookAsk,
    fan_out_hooks,
    fleet_hook_asks,
    has_hub_hook,
)
from google.agents.cli.hub.unread import unread_of

METRICS_SCHEMA = "metrics/v1"
WINDOWS = ("24h", "7d")
__all__ = [
    "AGGREGATES",
    "MAX_HOOK_NOTES",
    "MAX_LABEL",
    "MAX_METRICS",
    "MAX_METRIC_ID",
    "MAX_ROWS",
    "MAX_VALUE",
    "METRICS_SCHEMA",
    "UNITS",
    "WINDOWS",
    "collect_metrics",
    "try_fast_path",
]


@dataclass(frozen=True)
class _Metric:
    id: str
    label: str
    unit: str
    aggregate: str


@dataclass(frozen=True)
class _Answer:
    """One source's answer after core's checks."""

    source: HookAsk
    metrics: tuple[_Metric, ...]
    rows: tuple[dict[str, Any], ...]
    totals: Mapping[str, float | None]


def try_fast_path(window: str, specs: Sequence[ExtensionSpec]) -> dict[str, Any] | None:
    """Return empty `metrics/v1` in process when no user-scope extension declares `metrics`."""
    if any(s.scope == "user" and has_hub_hook(s, ("metrics",)) for s in specs):
        return None
    return {
        "schema": METRICS_SCHEMA,
        "window": window,
        "metrics": [],
        "rows": [],
        "notes": [],
    }


def collect_metrics(
    window: str,
    specs: Sequence[ExtensionSpec],
    records: Sequence[RecordEntry],
    run_hook: HookRunner,
) -> dict[str, Any]:
    """The `metrics/v1` document for `window` from every extension that declares the hook.

    `records` are the catalog's records of extension targets, which say which
    fleets each owner is asked about.
    """
    notes: list[str] = []
    asks = fleet_hook_asks(
        specs,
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
    results = fan_out_hooks(
        asks,
        run_hook,
        notes,
        max_asks=MAX_ASKS,
        parallel=PARALLEL,
        cap_note=lambda limit, total: (
            f"Asked the first {limit} of {total} fleets for metrics."
        ),
    )
    answers = [
        answer
        for source, out in results
        if (answer := _parse(source, window, out, notes)) is not None
    ]
    document = _merge(window, answers, notes)
    unread = [
        unread_of(s.extension, s.label, s.fleet, out)
        for s, out in results
        if isinstance(out, str)
    ]
    return {**document, "unread": unread} if unread else document


def _parse(
    source: HookAsk, window: str, printed: Any, notes: list[str]
) -> _Answer | None:
    """The answer as core keeps it, or None with a note; `{}` is no answer and no note."""
    parsed = parse_metrics_hook_answer(
        source,
        window,
        printed,
        notes,
        strict_legacy=True,
        value_validator=_validate_value,
    )
    if parsed is None:
        return None
    metrics = tuple(
        _Metric(m["id"], m["label"], m["unit"], m["aggregate"]) for m in parsed["metrics"]
    )
    return _Answer(source, metrics, tuple(parsed["rows"]), parsed["totals"])


def _merge(window: str, answers: Sequence[_Answer], notes: list[str]) -> dict[str, Any]:
    merged: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for answer in answers:
        ext = answer.source.extension
        refused: set[str] = set()
        for metric in answer.metrics:
            entry: dict[str, Any] | None = merged.get(metric.id)
            if entry is None:
                entry = merged[metric.id] = {
                    "id": metric.id,
                    "label": metric.label,
                    "unit": metric.unit,
                    "aggregate": metric.aggregate,
                    "sources": [],
                }
            elif (entry["unit"], entry["aggregate"]) != (metric.unit, metric.aggregate):
                notes.append(
                    f"Skipped metric {metric.id} of extension {ext}: another source "
                    f"sends {metric.id} in {entry['unit']} as {entry['aggregate']}, "
                    f"not in {metric.unit} as {metric.aggregate}."
                )
                refused.add(metric.id)
                continue
            entry["sources"].append(
                {
                    "extension": ext,
                    "label": answer.source.label,
                    "fleet": answer.source.fleet,
                    "total": answer.totals.get(metric.id),
                }
            )
        for row in answer.rows:
            values = {k: v for k, v in row["values"].items() if k not in refused}
            rows.append({**row, "values": values})
    metrics = []
    for metric in merged.values():
        total = _total(metric)
        if total is None and metric["aggregate"] == "sum" and _known(metric):
            notes.append(
                f"Left out the {metric['id']} total: the sources add up past a number."
            )
        metrics.append({**metric, "total": total})
    return {
        "schema": METRICS_SCHEMA,
        "window": window,
        "metrics": metrics,
        "rows": rows,
        "notes": notes,
    }


def _known(metric: Mapping[str, Any]) -> list[float]:
    return [s["total"] for s in metric["sources"] if s["total"] is not None]


def _total(metric: Mapping[str, Any]) -> float | None:
    """A sum metric's sources added up; another metric's one source's total."""
    if metric["aggregate"] == "sum":
        known = _known(metric)
        return _finite(sum(known)) if known else None
    totals = [s["total"] for s in metric["sources"]]
    return totals[0] if len(totals) == 1 else None
