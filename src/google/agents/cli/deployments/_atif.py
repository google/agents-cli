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

"""ATIF trajectory document module (v1.x, and 2.x through `_atif2`)."""

from __future__ import annotations

import datetime
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from ._atif2 import (
    ADK_EXTENSION,
    ATIF2_SCHEMA_VERSION,
    Child,
    is_atif2,
    parse_atif_version,
    to_atif2,
    validate_atif2,
)
from ._atif_models import (
    atif_model_name as _atif_model_name,
)
from ._atif_models import (
    v1_tokens_by_model as _v1_tokens_by_model,
)
from ._atif_models import (
    v2_agent_model as _v2_agent_model,
)
from ._atif_models import (
    v2_tokens_by_model as _v2_tokens_by_model,
)
from .pricing import (
    Prices,
    parse_iso_datetime,
    price_of,
    reprice_atif_estimates,
)

ATIF_SCHEMA_VERSION = "ATIF-v1.8"
_MAX_KNOWN_ATIF_MINOR = 8
# The hub's own extension namespace on a 2.0 document: what it read, and what it noted.
HUB_EXTENSION = "com.google.agents-cli"
# Where another producer's 1.x `extra` goes when a document is upgraded: it is not ADK's.
EXTRA_EXTENSION = f"{HUB_EXTENSION}.extra"
# The sources whose `extra` keys are ADK's own: the hub folds them itself.
_ADK_SOURCES = ("bigquery", "local")


class InvalidTrajectoryError(ValueError):
    """A trajectory document cannot be parsed, validated, or sliced."""


class InvalidStepRangeError(ValueError):
    """A requested step range is malformed or exceeds the per-read limit."""


@dataclass(frozen=True)
class TurnSummary:
    """One trajectory distilled for `trace-series/v1` bucketing."""

    start: datetime.datetime
    error: bool
    duration_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    cost_usd: float | None = None
    priced: bool = False
    cost_source: str | None = None
    pricing: Mapping[str, Any] | None = None
    cost_by_model: Mapping[str, float] | None = None
    unpriced_models: tuple[str, ...] = ()
    tokens_by_model: Mapping[str, int] | None = None


# Request detail on a model step (`extra.request`): a reference to the system text and one to
# the tool list. Both repeat on every call of a run, so they sit once under the document's
# `extra.request_shared`. The history is not kept: it grows with the square of the session, and
# the earlier steps of the same agent and invocation already hold it.
_REQ_SYSTEM_MAX = 32 * 1024
_REQ_TOOLS_MAX = 64
_REQ_DESC_MAX = 200
_REQ_NAME_MAX = 100
# Distinct system texts (or tool lists) kept per document; past it a step names none.
_REQ_SHARED_MAX = 32


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _ref(prefix: str, payload: Any) -> str:
    data = payload if isinstance(payload, str) else json.dumps(payload)
    return prefix + hashlib.sha1(data.encode(), usedforsecurity=False).hexdigest()[:16]


def request_extra(
    system: str | None,
    tools: Sequence[tuple[str, str]],
    shared: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """The `extra.request` of a model step, or None when the call recorded nothing of it.

    `shared` collects the system texts and tool lists by reference (see
    `extra.request_shared`); pass the same dict for every step of a document.
    """
    out: dict[str, Any] = {}
    if system:
        text = _clip(system, _REQ_SYSTEM_MAX)
        ref = _ref("s", text)
        table = shared.setdefault("system", {})
        if table.get(ref, text) == text and (
            ref in table or len(table) < _REQ_SHARED_MAX
        ):
            table[ref] = text
            out["system_ref"] = ref
    if tools:
        listed = [
            {
                "name": _clip(n, _REQ_NAME_MAX),
                **({"description": _clip(d, _REQ_DESC_MAX)} if d else {}),
            }
            for n, d in tools[:_REQ_TOOLS_MAX]
        ]
        ref = _ref("t", listed)
        table = shared.setdefault("tools", {})
        if table.get(ref, listed) == listed and (
            ref in table or len(table) < _REQ_SHARED_MAX
        ):
            table[ref] = listed
            out["tools_ref"] = ref
    return out or None


def prune_request_shared(doc: dict[str, Any]) -> None:
    """Drop the `extra.request_shared` entries no step refers to (after a cut)."""
    extra: Any = doc.get("extra")
    shared: Any = extra.get("request_shared") if isinstance(extra, dict) else None
    if not isinstance(shared, dict) or not isinstance(extra, dict):
        return
    used: dict[str, set[Any]] = {"system": set(), "tools": set()}
    for step in doc.get("steps") or []:
        req = (step.get("extra") or {}).get("request") or {}
        used["system"].add(req.get("system_ref"))
        used["tools"].add(req.get("tools_ref"))
    tables: dict[str, Any] = shared
    for kind in list(tables):
        wanted: set[Any] = used.get(kind, set())
        kept = {k: v for k, v in tables[kind].items() if k in wanted}
        if kept:
            tables[kind] = kept
        else:
            del tables[kind]
    if not shared:
        del extra["request_shared"]
        if not extra:
            del doc["extra"]


def _utc_iso(value: str) -> str:
    """`value` as `+00:00` ISO text, like the fold writes it (unchanged when not a time)."""
    parsed = parse_iso_datetime(value)
    if parsed is None:
        return value
    # A time with no offset is UTC, as in the fold.
    return (
        (parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC))
        .astimezone(datetime.UTC)
        .isoformat()
    )


def timing_extra(
    start: str | None, end: str | None, duration_ms: int | None = None
) -> dict[str, Any]:
    """`started_at`, `ended_at` and `duration_ms` (given, else the difference) of a call."""
    out: dict[str, Any] = {}
    if start:
        out["started_at"] = _utc_iso(start)
    if end:
        out["ended_at"] = _utc_iso(end)
    if duration_ms is None and start and end:
        duration_ms = _duration_between(start, end)
    if duration_ms is not None:
        out["duration_ms"] = duration_ms
    return out


# What a malformed object can raise while it is read: the reader skips the object, never the read.
UNREADABLE = (TypeError, ValueError, AttributeError, RecursionError)


def unreadable_reason(exc: Exception) -> str:
    """One line for a note: a trajectory, Click or HTTP error's own message, else the error's type."""
    if isinstance(exc, (InvalidTrajectoryError, InvalidStepRangeError)):
        return str(exc)
    message = getattr(exc, "message", None)
    return message if isinstance(message, str) else f"not readable ({type(exc).__name__})"


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse_utc(value: Any) -> datetime.datetime | None:
    parsed = parse_iso_datetime(value)
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC)


def _duration_between(start_iso: str, end_iso: str) -> int | None:
    s_dt = _parse_utc(start_iso)
    e_dt = _parse_utc(end_iso)
    if s_dt is None or e_dt is None:
        return None
    return max(0, int((e_dt - s_dt).total_seconds() * 1000))


def _as_int(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _v1_extra_failed(extra: Any) -> bool:
    """A 1.x step or result `extra` that marks a failure: `is_error`, `error`, or `status == "failed"`."""
    return isinstance(extra, Mapping) and bool(
        extra.get("is_error") or extra.get("error") or extra.get("status") == "failed"
    )


def v1_step_failed(step: Mapping[str, Any]) -> bool:
    """Whether a 1.x step or any of its observation results recorded a failure."""
    if _v1_extra_failed(step.get("extra")):
        return True
    obs = step.get("observation")
    results = obs.get("results") if isinstance(obs, Mapping) else None
    if isinstance(results, list):
        return any(
            isinstance(r, Mapping) and _v1_extra_failed(r.get("extra")) for r in results
        )
    return False


def v2_root(
    doc: Mapping[str, Any], trajectory_id: str | None = None
) -> tuple[Mapping[str, Any], list[Mapping[str, Any]]]:
    """A 2.x document's trajectory (a bundle's root, or `trajectory_id`) and its object steps."""
    trajectories = doc.get("trajectories")
    root: Mapping[str, Any] = doc
    is_bundle = doc.get("schema_kind") == "bundle"
    has_direct_steps = isinstance(doc.get("steps"), list)
    if is_bundle or (isinstance(trajectories, list) and not has_direct_steps):
        items = (
            [t for t in trajectories if isinstance(t, Mapping)]
            if isinstance(trajectories, list)
            else []
        )
        found = [t for t in items if trajectory_id in (None, t.get("trajectory_id"))]
        if found:
            root = found[0]
        elif trajectory_id is not None:
            raise InvalidTrajectoryError(
                f"No trajectory '{trajectory_id}' in this bundle."
            )
        else:
            root = {}
    raw = root.get("steps")
    steps = [s for s in raw if isinstance(s, Mapping)] if isinstance(raw, list) else []
    return root, steps


def v2_failed(root: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the trajectory, a step or an action recorded a failure."""
    return bool(root.get("error")) or any(
        bool(s.get("error"))
        or s.get("stop_reason") == "errored"
        or any(
            isinstance(a, Mapping) and bool(a.get("errored"))
            for a in _list(s.get("actions"))
        )
        for s in steps
    )


def _v2_tokens(
    holder: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]
) -> tuple[int | None, int | None]:
    """`(input, output)` tokens of a 2.x document: its `final_metrics`, else the sum over its steps."""
    fm = holder.get("final_metrics")
    fm = fm if isinstance(fm, Mapping) else {}
    out: list[int | None] = []
    for total, per_step in (
        ("total_input_tokens", "input_tokens"),
        ("total_output_tokens", "output_tokens"),
    ):
        value = fm.get(total)
        if not isinstance(value, int) or isinstance(value, bool):
            seen = [
                m[per_step]
                for s in steps
                if isinstance(m := s.get("metrics"), Mapping)
                and isinstance(m.get(per_step), int)
                and not isinstance(m.get(per_step), bool)
            ]
            value = sum(seen) if seen else None
        out.append(value)
    return out[0], out[1]


def _extract_atif_cost(
    fm: Any, meta_container: Any
) -> tuple[float | None, str | None, Mapping[str, Any] | None]:
    if not isinstance(fm, Mapping):
        return None, None, None
    raw_cost = fm.get("total_cost_usd")
    cost_usd = (
        float(raw_cost)
        if isinstance(raw_cost, int | float)
        and not isinstance(raw_cost, bool)
        and math.isfinite(raw_cost)
        and raw_cost >= 0
        else None
    )
    raw_src = fm.get("cost_source")
    if not isinstance(raw_src, str) or not raw_src.strip():
        raw_src = (
            meta_container.get("cost_source")
            if isinstance(meta_container, Mapping)
            else None
        )
    cost_source = (
        raw_src.strip() if isinstance(raw_src, str) and raw_src.strip() else None
    )
    pricing = (
        meta_container.get("pricing")
        if isinstance(meta_container, Mapping)
        and isinstance(meta_container.get("pricing"), Mapping)
        else None
    )
    return cost_usd, cost_source, pricing


def _rename_extension(value: Any, old: str, new: str) -> Any:
    """`value` with every `extensions[old]` key moved to `new`."""
    if isinstance(value, list):
        return [_rename_extension(v, old, new) for v in value]
    if not isinstance(value, dict):
        return value
    out = {k: _rename_extension(v, old, new) for k, v in value.items()}
    ext = out.get("extensions")
    if isinstance(ext, dict) and old in ext:
        out["extensions"] = {(new if k == old else k): v for k, v in ext.items()}
    return out


def _upgrade_atif1(
    doc: dict[str, Any],
    version: str,
    source: str,
    children: Sequence[Child] = (),
) -> dict[str, Any]:
    """`doc` (normalized 1.x) as 2.0, or itself with a reader note when it cannot be one.

    What 1.x kept in `extra` goes under `com.google.adk` when BigQuery or a local file wrote it
    (ADK's own keys), else under `com.google.agents-cli.extra`: another producer's `extra` is not
    ADK's.
    """
    is_adk = source in _ADK_SOURCES
    try:
        up = to_atif2(doc, children)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        label = "ATIF 1.8" if is_adk else "ATIF 1.x"
        extra = dict(doc["extra"])
        existing = extra.get("reader_notes")
        prior = [str(x) for x in existing] if isinstance(existing, list) else []
        extra["reader_notes"] = [*prior, f"Served as {label}: {exc}"[:400]]
        return {**doc, "extra": extra}
    if is_adk:
        return up
    up = _rename_extension(up, ADK_EXTENSION, EXTRA_EXTENSION)
    ext: dict[str, Any] = {"source": source, "source_version": version}
    notes = doc["extra"].get("reader_notes")
    if notes:
        ext["reader_notes"] = notes
    up["extensions"] = {**up.get("extensions", {}), HUB_EXTENSION: ext}
    return up


def _read_atif2(
    doc: Mapping[str, Any],
    version: str,
    minor: int,
    extra_reader_notes: Sequence[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(doc.get("steps"), list) and not isinstance(
        doc.get("trajectories"), list
    ):
        raise InvalidTrajectoryError(
            f"ATIF 2.0 document '{version}' has neither steps nor trajectories."
        )
    notes: list[str] = []
    if minor:
        notes.append(
            f"Trajectory uses schema_version '{version}', newer than "
            f"{ATIF2_SCHEMA_VERSION}; reading best effort."
        )
    # The model pins 2.0: a newer minor is checked as 2.0, and its new fields may then fail it.
    probe: Any = doc
    if minor:
        probe = {**doc, "schema_version": ATIF2_SCHEMA_VERSION}
        if isinstance(doc.get("trajectories"), list):
            probe["trajectories"] = [
                {**t, "schema_version": ATIF2_SCHEMA_VERSION}
                if isinstance(t, Mapping)
                else t
                for t in doc["trajectories"]
            ]
    try:
        validate_atif2(probe)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        reason = f"{where}: {first['msg']}" if where else first["msg"]
        notes.append(
            f"Does not match the ATIF 2.0 model ({reason}); served as written."[:400]
        )
    out = dict(doc)
    attached = [*notes, *extra_reader_notes]
    if attached:
        existing = out.get("extensions")
        if existing is not None and not isinstance(existing, Mapping):
            msg = "`extensions` is not an object; replaced by the reader's notes."
            notes.append(msg)
            attached.append(msg)
            existing = None
        existing = dict(existing or {})
        mine = existing.get(HUB_EXTENSION)
        mine = dict(mine) if isinstance(mine, Mapping) else {}
        prior = mine.get("reader_notes")
        mine["reader_notes"] = [*(prior if isinstance(prior, list) else []), *attached]
        out["extensions"] = {**existing, HUB_EXTENSION: mine}
    return out, notes


def _validate(
    doc: Mapping[str, Any],
    source: str,
    bigquery_provisioned: bool,
    target_version: str,
    *,
    children: Sequence[Child] = (),
    extra_reader_notes: Sequence[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    notes: list[str] = []
    version = doc.get("schema_version")
    if not isinstance(version, str):
        raise InvalidTrajectoryError("Trajectory is missing a string 'schema_version'.")
    parsed = parse_atif_version(version)
    if parsed is None:
        raise InvalidTrajectoryError(
            f"Unsupported trajectory schema_version '{version}': expected ATIF-v1.x or ATIF-v2.x."
        )
    major, minor = parsed
    if major == 2:
        return _read_atif2(doc, version, minor, extra_reader_notes)
    if major != 1:
        raise InvalidTrajectoryError(
            f"Trajectory schema_version '{version}' is newer than this reader understands "
            "(ATIF-v1.x and ATIF-v2.x)."
        )
    if minor > _MAX_KNOWN_ATIF_MINOR:
        notes.append(
            f"Trajectory uses schema_version '{version}', newer than "
            f"{ATIF_SCHEMA_VERSION}; reading best effort."
        )

    out = dict(doc)
    if not isinstance(out.get("session_id"), str) or not out["session_id"]:
        out["session_id"] = "unknown-session"
    if not isinstance(out.get("agent"), Mapping) or not out["agent"].get("name"):
        out["agent"] = {"name": "unknown-agent"}
    if not isinstance(out.get("steps"), list):
        out["steps"] = []

    extra = dict(out["extra"]) if isinstance(out.get("extra"), Mapping) else {}
    losses = extra.get("losses")
    loss_list = [str(x) for x in losses] if isinstance(losses, list) else []
    content_captured = extra.get("content_captured")
    if not isinstance(content_captured, bool):
        content_captured = "message_content" not in loss_list

    extra["source"] = source
    extra["content_captured"] = content_captured
    extra["bigquery_provisioned"] = bigquery_provisioned
    attached = [*notes, *extra_reader_notes]
    if attached:
        existing_notes = extra.get("reader_notes")
        merged_notes = (
            [str(x) for x in existing_notes] if isinstance(existing_notes, list) else []
        )
        merged_notes.extend(attached)
        extra["reader_notes"] = merged_notes
    out["extra"] = extra
    if target_version == "2":
        out = _upgrade_atif1(out, version, source, children)
    all_notes = _extract_reader_notes(out) or list(attached)
    return out, all_notes


class TrajectoryDocument:
    """One ATIF trajectory (v1.x or v2.x single/bundle) with unified validation, upgrade and views."""

    def __init__(self, doc: dict[str, Any], *, reader_notes: Sequence[str] = ()) -> None:
        self._doc = doc
        self._reader_notes = tuple(reader_notes)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TrajectoryDocument:
        """Wrap an already-loaded ATIF mapping without re-validating or modifying it."""
        if not isinstance(raw, Mapping):
            raise InvalidTrajectoryError("Trajectory is not a JSON object.")
        return cls(dict(raw))

    @classmethod
    def load(
        cls,
        raw: Mapping[str, Any],
        *,
        source: str,
        bigquery_provisioned: bool,
        target_version: str = "2",
        children: Sequence[Child] = (),
        prices: Prices | None = None,
        reprice: bool = False,
        reader_notes: Sequence[str] = (),
    ) -> TrajectoryDocument:
        """Validate, optionally reprice, normalize and (for `target_version="2"`) upgrade an ATIF doc."""
        if not isinstance(raw, Mapping):
            raise InvalidTrajectoryError("Trajectory is not a JSON object.")
        try:
            working: Mapping[str, Any] = (
                reprice_atif_estimates(raw, prices=price_of if prices is None else prices)
                if reprice
                else raw
            )
            normalized, notes = _validate(
                working,
                source,
                bigquery_provisioned,
                target_version,
                children=children,
                extra_reader_notes=reader_notes,
            )
        except InvalidTrajectoryError:
            raise
        except (TypeError, AttributeError, RecursionError) as exc:
            raise InvalidTrajectoryError(
                f"Trajectory could not be read ({type(exc).__name__})."
            ) from exc
        return cls(normalized, reader_notes=notes)

    def as_dict(self) -> dict[str, Any]:
        return self._doc

    @property
    def schema_version(self) -> str:
        return str(self._doc.get("schema_version") or ATIF_SCHEMA_VERSION)

    @property
    def reader_notes(self) -> tuple[str, ...]:
        return self._reader_notes

    def summary_row(
        self,
        trace_id: str,
        *,
        source_kind: str = "deployed",
        fallback_start: str | None = None,
    ) -> dict[str, Any]:
        """Summarize this trajectory into a `trace-list/v1` row."""
        if is_atif2(self._doc):
            return _summary_row_v2(
                self._doc,
                trace_id=trace_id,
                source_kind=source_kind,
                fallback_start=fallback_start,
            )
        return _summary_row_v1(
            self._doc,
            trace_id=trace_id,
            source_kind=source_kind,
            fallback_start=fallback_start,
        )

    def turn_summary(
        self, fallback_time: datetime.datetime | None = None
    ) -> TurnSummary | None:
        """Distill this trajectory into one `TurnSummary` for `trace-series/v1` bucketing."""
        if is_atif2(self._doc):
            return _turn_summary_v2(self._doc, fallback_time)
        return _turn_summary_v1(self._doc, fallback_time)

    def outline(self, trajectory_id: str | None = None) -> dict[str, Any]:
        """Return `trace-outline/v1` (envelope + light rows) for this document."""
        # `_atif_outline` imports helpers from this module.
        from ._atif_outline import outline_of

        return outline_of(self._doc, trajectory_id)

    def steps(
        self,
        step_range: str | tuple[int, int],
        trajectory_id: str | None = None,
    ) -> dict[str, Any]:
        """Return `trace-steps/v1` for the requested step id range."""
        # `_atif_outline` imports helpers from this module.
        from ._atif_outline import MAX_STEPS_PER_READ, parse_step_range, steps_of

        if isinstance(step_range, str):
            first, last = parse_step_range(step_range)
        else:
            first, last = step_range
            if (
                not isinstance(first, int)
                or isinstance(first, bool)
                or not isinstance(last, int)
                or isinstance(last, bool)
                or first < 1
                or last < first
            ):
                raise InvalidStepRangeError(
                    f"Invalid step range '{first}-{last}': use N or N-M, from 1."
                )
            if last - first + 1 > MAX_STEPS_PER_READ:
                raise InvalidStepRangeError(
                    f"Step range '{first}-{last}' is over {MAX_STEPS_PER_READ} steps: "
                    "ask for fewer at a time."
                )
        return steps_of(self._doc, first, last, trajectory_id)


def validate_and_normalize_atif(
    doc: Mapping[str, Any],
    *,
    source: str,
    bigquery_provisioned: bool,
    atif: str = "2",
) -> tuple[dict[str, Any], list[str]]:
    """Validate an ATIF document from a producer (GCS, an extension) and attach source metadata."""
    loaded = TrajectoryDocument.load(
        doc,
        source=source,
        bigquery_provisioned=bigquery_provisioned,
        target_version=atif,
    )
    return loaded.as_dict(), list(loaded.reader_notes)


def _extract_reader_notes(doc: Mapping[str, Any]) -> list[str]:
    extra = doc.get("extra")
    if isinstance(extra, Mapping) and isinstance(extra.get("reader_notes"), list):
        return [str(x) for x in extra["reader_notes"]]
    extensions = doc.get("extensions")
    hub_ext = extensions.get(HUB_EXTENSION) if isinstance(extensions, Mapping) else None
    if isinstance(hub_ext, Mapping) and isinstance(hub_ext.get("reader_notes"), list):
        return [str(x) for x in hub_ext["reader_notes"]]
    return []


def _summary_row_v1(
    doc: Mapping[str, Any],
    *,
    trace_id: str,
    source_kind: str,
    fallback_start: str | None,
) -> dict[str, Any]:
    raw_steps = doc.get("steps")
    steps = raw_steps if isinstance(raw_steps, list) else []
    step_dicts = [s for s in steps if isinstance(s, Mapping)]
    timestamps = [
        str(s["timestamp"])
        for s in step_dicts
        if isinstance(s.get("timestamp"), str) and s["timestamp"]
    ]
    start_iso = (
        timestamps[0] if timestamps else (fallback_start or "1970-01-01T00:00:00Z")
    )
    duration_ms = (
        _duration_between(timestamps[0], timestamps[-1]) if len(timestamps) >= 2 else None
    )

    has_error = any(v1_step_failed(s) for s in step_dicts)
    first_user: str | None = None
    for s in step_dicts:
        if s.get("source") == "user":
            msg = s.get("message")
            if isinstance(msg, str) and msg.strip():
                first_user = msg.strip()[:160]
                break

    row: dict[str, Any] = {
        "id": trace_id,
        "start": start_iso,
        "status": "error" if has_error else "ok",
        "source": source_kind,
        "steps": len(step_dicts),
        "schema_version": str(doc.get("schema_version") or ATIF_SCHEMA_VERSION),
    }
    if duration_ms is not None:
        row["duration_ms"] = duration_ms
    if first_user:
        row["title"] = first_user
    session_id = doc.get("session_id")
    if isinstance(session_id, str) and session_id:
        row["session_id"] = session_id
    return row


def _summary_row_v2(
    doc: Mapping[str, Any],
    *,
    trace_id: str,
    source_kind: str,
    fallback_start: str | None,
) -> dict[str, Any]:
    """The row of a 2.x trajectory, or of a bundle's root: steps, times, tokens and cost from 2.0 fields."""
    root, steps = v2_root(doc)
    starts = [
        s["start_time"]
        for s in steps
        if isinstance(s.get("start_time"), str) and s["start_time"]
    ]
    ends = [
        s["end_time"]
        for s in steps
        if isinstance(s.get("end_time"), str) and s["end_time"]
    ]
    start_iso = (
        (_opt_str(root.get("start_time")) or (starts[0] if starts else None))
        or fallback_start
        or "1970-01-01T00:00:00Z"
    )
    end_iso = _opt_str(root.get("end_time")) or (ends[-1] if ends else None)
    duration_ms = _duration_between(start_iso, end_iso) if end_iso else None

    has_error = v2_failed(root, steps)
    title = _opt_str(root.get("title"))
    for s in steps:
        if s.get("source") != "user":
            continue
        for part in _list(s.get("content")):
            text = part.get("text") if isinstance(part, Mapping) else None
            if isinstance(text, str) and text.strip():
                title = text.strip()
                break
        if title:
            break

    row: dict[str, Any] = {
        "id": trace_id,
        "start": start_iso,
        "status": "error" if has_error else "ok",
        "source": source_kind,
        "steps": len(steps),
        "schema_version": str(doc.get("schema_version")),
    }
    if duration_ms is not None:
        row["duration_ms"] = duration_ms
    if title:
        row["title"] = title[:160]
    if isinstance(doc.get("session_id"), str) and doc["session_id"]:
        row["session_id"] = doc["session_id"]
    tokens = _v2_tokens(
        doc if isinstance(doc.get("final_metrics"), Mapping) else root, steps
    )
    for key, value in zip(("input_tokens", "output_tokens"), tokens, strict=True):
        if value is not None:
            row[key] = value
    fm = (
        doc.get("final_metrics")
        if isinstance(doc.get("final_metrics"), Mapping)
        else root.get("final_metrics")
    )
    cost = fm.get("total_cost_usd") if isinstance(fm, Mapping) else None
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        row["cost_usd"] = cost
    return row


def _positive_float(raw: Any) -> float | None:
    if (
        isinstance(raw, int | float)
        and not isinstance(raw, bool)
        and math.isfinite(raw)
        and raw > 0
    ):
        return float(raw)
    return None


def _v1_cost_by_model(
    doc: Mapping[str, Any],
    steps: Sequence[Mapping[str, Any]],
    total_cost_usd: float | None,
) -> dict[str, float] | None:
    agent = doc.get("agent")
    agent_model = (
        _atif_model_name(agent.get("model_name")) if isinstance(agent, Mapping) else None
    )
    by_model: dict[str, float] = {}
    seen_models: set[str] = set()
    for step in steps:
        step_model = _atif_model_name(step.get("model_name")) or agent_model
        if step_model:
            seen_models.add(step_model)
        metrics = step.get("metrics")
        step_cost = (
            _positive_float(metrics.get("cost_usd"))
            if isinstance(metrics, Mapping)
            else None
        )
        if step_cost is not None and step_model:
            by_model[step_model] = by_model.get(step_model, 0.0) + step_cost
    if not by_model and total_cost_usd is not None and total_cost_usd > 0:
        fallback = agent_model or (
            next(iter(seen_models)) if len(seen_models) == 1 else None
        )
        if fallback:
            by_model[fallback] = total_cost_usd
    return by_model or None


def _v2_cost_by_model(
    doc: Mapping[str, Any],
    root: Mapping[str, Any],
    steps: Sequence[Mapping[str, Any]],
    total_cost_usd: float | None,
) -> dict[str, float] | None:
    agent_model = _v2_agent_model(root) or _v2_agent_model(doc)
    by_model: dict[str, float] = {}
    seen_models: set[str] = set()
    for step in steps:
        step_model = (
            _atif_model_name(step.get("model"))
            or _atif_model_name(step.get("model_name"))
            or agent_model
        )
        if step_model:
            seen_models.add(step_model)
        metrics = step.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        granular_added = False
        raw_granular = metrics.get("granular")
        if isinstance(raw_granular, list):
            for entry in raw_granular:
                if not isinstance(entry, Mapping):
                    continue
                g_cost = _positive_float(entry.get("cost_usd"))
                if g_cost is None:
                    continue
                g_model = (
                    _atif_model_name(entry.get("model_name"))
                    or _atif_model_name(entry.get("model"))
                    or step_model
                )
                if g_model:
                    by_model[g_model] = by_model.get(g_model, 0.0) + g_cost
                    seen_models.add(g_model)
                    granular_added = True
        if not granular_added:
            step_cost = _positive_float(metrics.get("cost_usd"))
            if step_cost is not None and step_model:
                by_model[step_model] = by_model.get(step_model, 0.0) + step_cost
    if not by_model and total_cost_usd is not None and total_cost_usd > 0:
        fallback = agent_model or (
            next(iter(seen_models)) if len(seen_models) == 1 else None
        )
        if fallback:
            by_model[fallback] = total_cost_usd
    return by_model or None


def _v1_unpriced_models(
    doc: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]
) -> tuple[str, ...]:
    agent = doc.get("agent")
    agent_model = (
        _atif_model_name(agent.get("model_name")) if isinstance(agent, Mapping) else None
    )
    unpriced: set[str] = set()
    for step in steps:
        metrics = step.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        has_tok = (
            _as_int(metrics.get("prompt_tokens")) is not None
            or _as_int(metrics.get("completion_tokens")) is not None
        )
        if not has_tok or isinstance(metrics.get("cost_usd"), int | float):
            continue
        step_model = _atif_model_name(step.get("model_name")) or agent_model
        if step_model:
            unpriced.add(step_model)
    return tuple(sorted(unpriced))


def _v2_unpriced_models(
    doc: Mapping[str, Any], root: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]
) -> tuple[str, ...]:
    agent_model = _v2_agent_model(root) or _v2_agent_model(doc)
    unpriced: set[str] = set()
    for step in steps:
        metrics = step.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        has_tok = (
            _as_int(metrics.get("input_tokens")) is not None
            or _as_int(metrics.get("output_tokens")) is not None
        )
        if not has_tok or isinstance(metrics.get("cost_usd"), int | float):
            continue
        step_model = (
            _atif_model_name(step.get("model"))
            or _atif_model_name(step.get("model_name"))
            or agent_model
        )
        if step_model:
            unpriced.add(step_model)
    return tuple(sorted(unpriced))


def _first_cached_int(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        val = _as_int(mapping.get(key))
        if val is not None:
            return val
    return None


def _cached_from_metrics_and_steps(
    metrics: Mapping[str, Any] | None,
    steps: Sequence[Mapping[str, Any]],
) -> int | None:
    if isinstance(metrics, Mapping):
        direct = _first_cached_int(
            metrics, ("total_cache_read_tokens", "total_cached_tokens")
        )
        if direct is not None:
            return direct
    seen = [
        val
        for s in steps
        if isinstance(m := s.get("metrics"), Mapping)
        and (val := _first_cached_int(m, ("cache_read_tokens", "cached_tokens")))
        is not None
    ]
    return sum(seen) if seen else None


def _turn_summary_v2(
    doc: Mapping[str, Any], fallback_time: datetime.datetime | None
) -> TurnSummary | None:
    """A 2.x trajectory (a bundle's root) as a turn, from its 2.0 time, error and metric fields."""
    root, steps = v2_root(doc)
    starts = [t for t in (_parse_utc(s.get("start_time")) for s in [root, *steps]) if t]
    ends = [t for t in (_parse_utc(s.get("end_time")) for s in [root, *steps]) if t]
    start = min(starts) if starts else fallback_time
    if start is None:
        return None
    error = v2_failed(root, steps)
    fm_holder = doc if isinstance(doc.get("final_metrics"), Mapping) else root
    tokens_in, tokens_out = _v2_tokens(fm_holder, steps)
    fm = fm_holder.get("final_metrics")
    cached_tokens = _cached_from_metrics_and_steps(
        fm if isinstance(fm, Mapping) else None, steps
    )
    exts = fm.get("extensions") if isinstance(fm, Mapping) else None
    adk_ext = (
        (exts.get(ADK_EXTENSION) or exts.get(EXTRA_EXTENSION))
        if isinstance(exts, Mapping)
        else None
    )
    cost_usd, cost_source, pricing = _extract_atif_cost(fm, adk_ext)
    total_tokens = (tokens_in or 0) + (tokens_out or 0)
    return TurnSummary(
        start=start,
        error=error,
        duration_ms=max(0, int((max(ends) - start).total_seconds() * 1000))
        if ends
        else None,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        cached_tokens=cached_tokens,
        cost_usd=cost_usd,
        priced=cost_usd is not None,
        cost_source=cost_source,
        pricing=pricing,
        cost_by_model=_v2_cost_by_model(doc, root, steps, cost_usd),
        unpriced_models=(
            _v2_unpriced_models(doc, root, steps) if cost_usd is None else ()
        ),
        tokens_by_model=_v2_tokens_by_model(doc, root, steps, total_tokens),
    )


def _turn_summary_v1(
    doc: Mapping[str, Any], fallback_time: datetime.datetime | None
) -> TurnSummary | None:
    steps = [s for s in doc.get("steps") or [] if isinstance(s, Mapping)]
    stamps = [t for t in (_parse_utc(s.get("timestamp")) for s in steps) if t]
    start = min(stamps) if stamps else fallback_time
    if start is None:
        return None
    error = any(v1_step_failed(s) for s in steps)
    metrics = doc.get("final_metrics")
    metrics = metrics if isinstance(metrics, Mapping) else {}
    cached_tokens = _cached_from_metrics_and_steps(metrics, steps)
    cost_usd, cost_source, pricing = _extract_atif_cost(metrics, metrics.get("extra"))
    tokens_in = _as_int(metrics.get("total_prompt_tokens"))
    tokens_out = _as_int(metrics.get("total_completion_tokens"))
    total_tokens = (tokens_in or 0) + (tokens_out or 0)
    return TurnSummary(
        start=start,
        error=error,
        duration_ms=max(0, int((max(stamps) - min(stamps)).total_seconds() * 1000))
        if len(stamps) >= 2
        else None,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        cached_tokens=cached_tokens,
        cost_usd=cost_usd,
        priced=cost_usd is not None,
        cost_source=cost_source,
        pricing=pricing,
        cost_by_model=_v1_cost_by_model(doc, steps, cost_usd),
        unpriced_models=_v1_unpriced_models(doc, steps) if cost_usd is None else (),
        tokens_by_model=_v1_tokens_by_model(doc, steps, total_tokens),
    )
