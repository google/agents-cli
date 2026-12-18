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

"""Shared schema validation and parsing for `hub.<ext>.metrics` hook answers.

Both legacy `metrics/v1` (`hub/metrics.py`) and open data source extension
queries (`hub/sources/extensions.py`) consume `metrics-hook.schema.json`.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from google.agents.cli._contract_schema import (
    SchemaValidationError,
    clean_against_schema,
    load_contract_schema,
    resolve_pointer,
)
from google.agents.cli._text import CONTROL_CHARS
from google.agents.cli.hub.owners import HookAsk

METRICS_HOOK_SCHEMA_FILE = "metrics-hook.schema.json"
LEGACY_METRICS_UNITS = ("usd", "tokens", "count", "seconds")
AGGREGATES = ("sum", "latest", "avg")
MAX_METRICS = 8
MAX_ROWS = 500
MAX_LABEL = 40
MAX_METRIC_ID = 40
MAX_HOOK_NOTES = 5
MAX_ROW_DIMENSIONS = 16
MAX_VALUE = 1e15

DIMENSION_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")


@dataclass
class DroppedCounter:
    """Counts dropped items by kind and remembers the first reason for one note."""

    counts: dict[str, int] = field(default_factory=dict)
    first: str | None = None

    def add(self, kind: str, reason: str) -> None:
        self.counts[kind] = self.counts.get(kind, 0) + 1
        self.first = self.first or reason

    def note(self, extension: str) -> str | None:
        if not self.counts:
            return None
        parts = [
            f"{n} {kind if n == 1 else kind + 's'}"
            for kind in ("metric", "row", "value", "total")
            if (n := self.counts.get(kind, 0))
        ]
        listed = (
            parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"
        )
        return f"Dropped {listed} of extension {extension}; the first: {self.first}"


def finite_or_none(total: float) -> float | None:
    return total if math.isfinite(total) else None


def validate_hook_value(
    value: Any, value_schema: Mapping[str, Any], root: Mapping[str, Any]
) -> float | None:
    """Validate a single numeric value against `metrics-hook.schema.json`."""
    try:
        cleaned = clean_against_schema(value, value_schema, root=root, path="value")
    except SchemaValidationError:
        return None
    return finite_or_none(float(cleaned))


def _format_metric_error(err: SchemaValidationError) -> str:
    if err.path == "metric" and err.keyword == "type":
        return "expected an object."
    field_name = err.path.removeprefix("metric.")
    if field_name == "id":
        return f"id must be lowercase snake_case of at most {MAX_METRIC_ID} characters."
    if field_name == "label":
        return f"label must be plain text on one line of at most {MAX_LABEL} characters."
    if field_name == "unit":
        return f"unit must be one of {', '.join(LEGACY_METRICS_UNITS)}."
    if field_name == "aggregate":
        return f"aggregate must be one of {', '.join(AGGREGATES)}."
    return f"invalid {field_name}."


def validate_hook_metric(
    entry: Any,
    metric_schema: Mapping[str, Any],
    root: Mapping[str, Any],
    seen: set[str],
    *,
    strict_legacy: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one metric declaration from a `metrics` hook answer."""
    try:
        cleaned = clean_against_schema(
            entry, metric_schema, root=root, path="metric", strip_additional=True
        )
    except SchemaValidationError as err:
        return None, _format_metric_error(err)
    if strict_legacy and cleaned.get("unit") not in LEGACY_METRICS_UNITS:
        return None, f"unit must be one of {', '.join(LEGACY_METRICS_UNITS)}."
    if cleaned["id"] in seen:
        return None, f"id {cleaned['id']} is used twice."
    if CONTROL_CHARS.search(cleaned["label"]):
        return (
            None,
            f"label must be plain text on one line of at most {MAX_LABEL} characters.",
        )
    return cleaned, None


def validate_hook_row(
    entry: Any,
    row_schema: Mapping[str, Any],
    root: Mapping[str, Any],
    seen_agent_envs: set[tuple[str, str | None]],
    *,
    strict_legacy: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one row envelope from a `metrics` hook answer."""
    if not isinstance(entry, dict):
        return None, "expected an object"
    drop_none_keys = ("env",) if strict_legacy else ("env", "agent")
    candidate: dict[str, Any] = {
        k: v
        for k, v in entry.items()
        if k != "values" and not (k in drop_none_keys and v is None)
    }
    candidate["values"] = (
        {} if isinstance(entry.get("values"), dict) else entry.get("values")
    )
    try:
        cleaned = clean_against_schema(
            candidate, row_schema, root=root, path="row", strip_additional=True
        )
    except SchemaValidationError as err:
        field_name = err.path.removeprefix("row.")
        if strict_legacy:
            if field_name == "agent":
                return None, "agent must be a name, as agents-list/v1 rows name it"
            if field_name == "env":
                return None, "env must be a name, as agents-list/v1 rows name it"
            return None, "values must be an object of numbers by metric id"
        return None, f"invalid {field_name}"

    agent = cleaned.get("agent")
    env = cleaned.get("env")
    if strict_legacy and agent is None:
        return None, "agent must be a name, as agents-list/v1 rows name it"
    if agent is not None:
        key = (str(agent), str(env) if env is not None else None)
        if key in seen_agent_envs:
            return None, f"{agent}{f' ({env})' if env else ''} is listed twice"
        seen_agent_envs.add(key)

    if not strict_legacy:
        label = cleaned.get("label")
        if isinstance(label, str) and CONTROL_CHARS.search(label):
            return None, "label must be plain text"
        dims = cleaned.get("dimensions")
        if isinstance(dims, Mapping):
            trimmed: dict[str, str] = {}
            for k, v in list(dims.items())[:MAX_ROW_DIMENSIONS]:
                if (
                    DIMENSION_RE.fullmatch(str(k))
                    and isinstance(v, str)
                    and not CONTROL_CHARS.search(v)
                ):
                    trimmed[str(k)] = v
            cleaned["dimensions"] = trimmed
    return cleaned, None


def extract_hook_notes(raw: Any, root: Mapping[str, Any]) -> list[str]:
    """Sanitize and cap optional hook-supplied `notes` strings."""
    if not isinstance(raw, list):
        return []
    note_schema = resolve_pointer(root, "#/$defs/answer/properties/notes/items")
    kept: list[str] = []
    for item in raw:
        try:
            cleaned = clean_against_schema(item, note_schema, root=root, path="note")
        except SchemaValidationError:
            continue
        if not CONTROL_CHARS.search(cleaned):
            kept.append(cleaned)
            if len(kept) >= MAX_HOOK_NOTES:
                break
    return kept


ValueValidator = Callable[[Any, Mapping[str, Any], Mapping[str, Any]], float | None]


def compute_hook_totals(
    raw_totals: Any,
    metrics: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    *,
    value_schema: Mapping[str, Any],
    root: Mapping[str, Any],
    dropped: DroppedCounter,
    value_validator: ValueValidator = validate_hook_value,
) -> dict[str, float | None]:
    """Return each metric's total: explicit hook total, else sum of rows for `sum`."""
    given = raw_totals if isinstance(raw_totals, dict) else {}
    totals: dict[str, float | None] = {}
    for metric in metrics:
        mid = str(metric["id"])
        if mid in given:
            num = value_validator(given[mid], value_schema, root)
            totals[mid] = num
            if num is None:
                dropped.add(
                    "total",
                    f"the {mid} total is not a number from 0 to {MAX_VALUE:g}.",
                )
        elif metric["aggregate"] == "sum":
            totals[mid] = finite_or_none(
                sum(r["values"][mid] for r in rows if mid in r["values"])
            )
        else:
            totals[mid] = None
    return totals


def parse_metrics_hook_answer(
    source: HookAsk,
    expected_window: str,
    printed: Any,
    notes: list[str],
    *,
    strict_legacy: bool,
    value_validator: ValueValidator = validate_hook_value,
) -> dict[str, Any] | None:
    """Validate and normalize one `hub.<ext>.metrics` hook answer.

    Returns a normalized dict (`extension`, `label`, `fleet`, `metrics`, `rows`,
    `totals`, and optional `basis`), or `None` when empty or invalid.
    """
    ext = source.extension
    skipped = f"Skipped the metrics of extension {ext}:"
    if isinstance(printed, str):
        notes.append(f"{skipped} {printed}")
        return None
    if printed == {}:
        return None
    if not isinstance(printed, dict):
        notes.append(f"{skipped} expected an object with window, metrics and rows.")
        return None
    if printed.get("window") != expected_window:
        notes.append(f"{skipped} it did not answer for {expected_window}.")
        return None
    raw_metrics, raw_rows = printed.get("metrics"), printed.get("rows")
    if not isinstance(raw_metrics, list) or not isinstance(raw_rows, list):
        notes.append(f"{skipped} metrics and rows must be lists.")
        return None

    root = load_contract_schema(METRICS_HOOK_SCHEMA_FILE)
    metric_schema = resolve_pointer(root, "#/$defs/answer/properties/metrics/items")
    row_schema = resolve_pointer(root, "#/$defs/answer/properties/rows/items")
    value_schema = resolve_pointer(root, "#/$defs/value")
    dropped = DroppedCounter()

    if len(raw_metrics) > MAX_METRICS:
        notes.append(
            f"Kept the first {MAX_METRICS} of {len(raw_metrics)} metrics of extension {ext}."
        )
    metrics_out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw_metrics[:MAX_METRICS]):
        cleaned, problem = validate_hook_metric(
            entry, metric_schema, root, seen_ids, strict_legacy=strict_legacy
        )
        if problem or cleaned is None:
            dropped.add("metric", f"metric {idx}: {problem}")
            continue
        seen_ids.add(cleaned["id"])
        metrics_out.append(cleaned)

    if len(raw_rows) > MAX_ROWS:
        notes.append(
            f"Kept the first {MAX_ROWS} of {len(raw_rows)} rows of extension {ext}."
        )
    rows_out: list[dict[str, Any]] = []
    seen_agent_envs: set[tuple[str, str | None]] = set()
    for idx, entry in enumerate(raw_rows[:MAX_ROWS]):
        cleaned_row, problem = validate_hook_row(
            entry, row_schema, root, seen_agent_envs, strict_legacy=strict_legacy
        )
        if problem or cleaned_row is None:
            dropped.add("row", f"row {idx}: {problem}.")
            continue
        values: dict[str, float] = {}
        for mid, raw_val in entry["values"].items():
            num = value_validator(raw_val, value_schema, root)
            if mid in seen_ids and num is not None:
                values[mid] = num
            else:
                dropped.add(
                    "value",
                    f"row {idx}: a value is not a number from 0 to {MAX_VALUE:g} "
                    "for one of its metrics.",
                )
        row_doc: dict[str, Any] = {
            "extension": ext,
            "fleet": source.fleet,
            "values": values,
        }
        if strict_legacy:
            row_doc["agent"] = cleaned_row["agent"]
            row_doc["env"] = cleaned_row.get("env")
        else:
            if cleaned_row.get("agent") is not None:
                row_doc["agent"] = cleaned_row["agent"]
            if cleaned_row.get("env") is not None:
                row_doc["env"] = cleaned_row["env"]
            if cleaned_row.get("label") is not None:
                row_doc["label"] = cleaned_row["label"]
            if cleaned_row.get("dimensions"):
                row_doc["dimensions"] = dict(cleaned_row["dimensions"])
        rows_out.append(row_doc)

    totals_out = compute_hook_totals(
        printed.get("totals"),
        metrics_out,
        rows_out,
        value_schema=value_schema,
        root=root,
        dropped=dropped,
        value_validator=value_validator,
    )

    top_basis: dict[str, Any] | None = None
    if not strict_legacy and isinstance(printed.get("basis"), Mapping):
        basis_schema = resolve_pointer(root, "#/$defs/basis")
        try:
            top_basis = clean_against_schema(
                printed["basis"],
                basis_schema,
                root=root,
                path="basis",
                strip_additional=True,
            )
        except SchemaValidationError:
            top_basis = None

    if (drop_note := dropped.note(ext)) is not None:
        notes.append(drop_note)
    notes.extend(f"{ext}: {n}" for n in extract_hook_notes(printed.get("notes"), root))

    out: dict[str, Any] = {
        "extension": ext,
        "label": source.label,
        "fleet": source.fleet,
        "metrics": metrics_out,
        "rows": rows_out,
        "totals": totals_out,
    }
    if top_basis is not None:
        out["basis"] = top_basis
    return out
