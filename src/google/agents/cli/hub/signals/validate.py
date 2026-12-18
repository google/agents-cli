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

"""Core's checks on a signal: `signals-v1.schema.json` and `signals-hook.schema.json`.

Hook payloads (`hook_signal`, `hook_notes`) validate against the bundled
`signals-hook.schema.json` via `_contract_schema.py`, plus semantic checks
(control/bidi characters, RFC 3339 time zones, URL spaces). A record that fails
is dropped with a note; nothing a producer or hook returns fails the read.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, get_args

from google.agents.cli._contract_schema import (
    SchemaValidationError,
    clean_against_schema,
    load_contract_schema,
    resolve_pointer,
)
from google.agents.cli.hub.action_text import CONTROL_CHARS
from google.agents.cli.hub.contracts import (
    SecurityClass,
    SignalCategory,
    SignalEvidence,
    SignalLinks,
    SignalRecord,
    SignalSeverity,
    SignalState,
)

SIGNALS_HOOK_SCHEMA_FILE = "signals-hook.schema.json"
CATEGORIES: tuple[str, ...] = get_args(SignalCategory)
CLASSES: tuple[str, ...] = get_args(SecurityClass)
SEVERITIES: tuple[str, ...] = get_args(SignalSeverity)
STATES: tuple[str, ...] = get_args(SignalState)
KIND = re.compile(r"^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)+$")
MAX_HOOK_SIGNALS = 200
MAX_HOOK_NOTES = 5
MAX_NOTE = 500
_EVIDENCE_KEYS = frozenset({"metric", "value", "threshold", "detail"})
_LINK_KEYS = frozenset({"fix_route", "console_url", "docs_url"})
_OPTIONAL_NULLABLE_SIGNAL_STRINGS = frozenset({"class", "first_seen", "last_seen"})
_OPTIONAL_NULLABLE_EVIDENCE_STRINGS = frozenset({"metric", "detail"})
_OPTIONAL_NULLABLE_LINK_STRINGS = frozenset({"fix_route", "console_url", "docs_url"})


def record_problem(record: SignalRecord) -> str | None:
    """Why `record` does not fit signals/v1, or None when it does."""
    checks = (
        _text(record.id, "id", 200),
        _text(record.agent, "agent", 128),
        None if record.env is None else _text(record.env, "env", 128, minimum=0),
        _enum(record.category, "category", CATEGORIES),
        _kind(record.kind),
        None
        if record.security_class is None
        else _enum(record.security_class, "class", CLASSES),
        "a security signal needs a class"
        if record.category == "security" and record.security_class is None
        else None,
        _enum(record.severity, "severity", SEVERITIES),
        _line(record.title, "title", 140),
        _line(record.reason, "reason", 500),
        None if record.evidence is None else _evidence(record.evidence.to_dict()),
        _links(record.links.to_dict()),
        _text(record.source, "source", 64),
        _time(record.first_seen, "first_seen"),
        _time(record.last_seen, "last_seen"),
        _enum(record.state, "state", STATES),
    )
    return next((problem for problem in checks if problem), None)


def hook_signal(
    raw: Any, source: str, now: str
) -> tuple[SignalRecord | None, str | None]:
    """A `signals-hook` signal as a record stamped with `source`, or None and why not."""
    if not isinstance(raw, Mapping):
        return None, "a signal must be an object"
    candidate = _normalize_null_optionals(raw)
    root = load_contract_schema(SIGNALS_HOOK_SCHEMA_FILE)
    signal_schema = resolve_pointer(root, "#/$defs/hookSignal")
    try:
        cleaned = clean_against_schema(
            candidate, signal_schema, root=root, path="signal", strip_additional=False
        )
    except SchemaValidationError as err:
        return None, _format_hook_signal_error(raw, err)
    evidence = cleaned.get("evidence")
    links: Mapping[str, Any] = cleaned.get("links") or {}
    record = SignalRecord(
        id=cleaned["id"],
        agent=cleaned["agent"],
        category=cleaned["category"],
        kind=cleaned["kind"],
        severity=cleaned["severity"],
        title=cleaned["title"],
        reason=cleaned["reason"],
        links=SignalLinks(**{k: links[k] for k in _LINK_KEYS if k in links}),
        source=source,
        first_seen=cleaned.get("first_seen") or now,
        last_seen=cleaned.get("last_seen") or now,
        env=cleaned.get("env"),
        security_class=cleaned.get("class"),
        evidence=None
        if evidence is None
        else SignalEvidence(**{k: evidence[k] for k in _EVIDENCE_KEYS if k in evidence}),
    )
    problem = record_problem(record)
    return (None, problem) if problem else (record, None)


def _normalize_null_optionals(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Strip explicit nulls from optional string fields that `validate.py` treats as absent."""
    out: dict[str, Any] = {
        k: v
        for k, v in raw.items()
        if not (k in _OPTIONAL_NULLABLE_SIGNAL_STRINGS and v is None)
    }
    if isinstance(out.get("evidence"), Mapping):
        out["evidence"] = {
            k: v
            for k, v in out["evidence"].items()
            if not (k in _OPTIONAL_NULLABLE_EVIDENCE_STRINGS and v is None)
        }
    if isinstance(out.get("links"), Mapping):
        out["links"] = {
            k: v
            for k, v in out["links"].items()
            if not (k in _OPTIONAL_NULLABLE_LINK_STRINGS and v is None)
        }
    return out


def _format_hook_signal_error(raw: Mapping[str, Any], err: SchemaValidationError) -> str:
    if err.keyword == "additionalProperties":
        first = err.unknown_keys[0]
        if err.path == "signal.evidence":
            return f"unknown evidence field {first}"
        if err.path == "signal.links":
            return f"unknown link {first}"
        return f"unknown field {first}"
    field = err.path.removeprefix("signal.")
    if err.keyword == "required":
        if field == "class":
            return "a security signal needs a class"
        return f"{field} is required"
    if field in ("evidence", "links"):
        return f"{field} must be an object"
    if field == "agent":
        return "agent must be an agent name"
    if err.keyword == "type" and field in (
        "id",
        "env",
        "category",
        "kind",
        "class",
        "severity",
        "title",
        "reason",
        "first_seen",
        "last_seen",
    ):
        return f"{field} must be a string"
    if field == "kind":
        return "kind must be a namespaced kind such as cloud-monitoring.alert"
    if field == "category":
        return f"category must be one of {', '.join(CATEGORIES)}"
    if field == "class":
        return f"class must be one of {', '.join(CLASSES)}"
    if field == "severity":
        return f"severity must be one of {', '.join(SEVERITIES)}"
    if field == "id":
        return "id must be 1 to 200 characters"
    if field == "env":
        return "env must be 0 to 128 characters"
    if field == "title":
        return (
            "title must be one line of plain text"
            if err.keyword == "pattern"
            else "title must be 1 to 140 characters"
        )
    if field == "reason":
        return (
            "reason must be one line of plain text"
            if err.keyword == "pattern"
            else "reason must be 1 to 500 characters"
        )
    if field in ("first_seen", "last_seen"):
        return f"{field} must be a string"
    if field == "evidence.metric":
        return "evidence.metric must be a non-empty string"
    if field in ("evidence.value", "evidence.threshold"):
        key = field.removeprefix("evidence.")
        ev = raw.get("evidence")
        val = ev.get(key) if isinstance(ev, Mapping) else None
        if isinstance(val, float) and not math.isfinite(val):
            return f"evidence.{key} must be finite"
        return f"evidence.{key} must be a number or a string"
    if field == "evidence.detail":
        return "evidence.detail must be at most 500 characters"
    if field == "links.fix_route":
        return "links.fix_route must be 1 to 300 characters"
    if field in ("links.console_url", "links.docs_url"):
        return f"{field} must be an https:// URL"
    return f"{field} is invalid"


def hook_notes(raw: Any) -> tuple[list[str], str | None]:
    """A hook answer's `notes`, or none and why they were dropped."""
    if raw is None:
        return [], None
    root = load_contract_schema(SIGNALS_HOOK_SCHEMA_FILE)
    notes_schema = resolve_pointer(root, "#/$defs/answer/properties/notes")
    try:
        cleaned = clean_against_schema(raw, notes_schema, root=root, path="notes")
    except SchemaValidationError:
        return [], f"notes must be at most {MAX_HOOK_NOTES} strings of 1 to {MAX_NOTE}"
    return [str(n) for n in cleaned], None


def _text(value: object, name: str, maximum: int, *, minimum: int = 1) -> str | None:
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        return f"{name} must be {minimum} to {maximum} characters"
    return None


def _line(value: object, name: str, maximum: int) -> str | None:
    problem = _text(value, name, maximum)
    if problem:
        return problem
    if CONTROL_CHARS.search(str(value)):
        return f"{name} must be one line of plain text"
    return None


def _enum(value: object, name: str, allowed: tuple[str, ...]) -> str | None:
    return None if value in allowed else f"{name} must be one of {', '.join(allowed)}"


def _kind(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 80 or not KIND.match(value):
        return "kind must be a namespaced kind such as cloud-monitoring.alert"
    return None


def _time(value: object, name: str) -> str | None:
    if not isinstance(value, str):
        return f"{name} must be an RFC 3339 time"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return f"{name} must be an RFC 3339 time"
    return None if parsed.tzinfo is not None else f"{name} must carry a time zone"


def _evidence(raw: Mapping[str, Any]) -> str | None:
    unknown = sorted(set(raw) - _EVIDENCE_KEYS)
    if unknown:
        return f"unknown evidence field {unknown[0]}"
    metric = raw.get("metric")
    if metric is not None and (not isinstance(metric, str) or not metric):
        return "evidence.metric must be a non-empty string"
    for key in ("value", "threshold"):
        value = raw.get(key)
        if value is None or isinstance(value, str):
            continue
        if isinstance(value, bool) or not isinstance(value, int | float):
            return f"evidence.{key} must be a number or a string"
        if not math.isfinite(value):
            return f"evidence.{key} must be finite"
    detail = raw.get("detail")
    if detail is not None and (not isinstance(detail, str) or len(detail) > 500):
        return "evidence.detail must be at most 500 characters"
    return None


def _links(raw: Mapping[str, Any]) -> str | None:
    unknown = sorted(set(raw) - _LINK_KEYS)
    if unknown:
        return f"unknown link {unknown[0]}"
    fix = raw.get("fix_route")
    if fix is not None and (
        not isinstance(fix, str) or not 1 <= len(fix) <= 300 or CONTROL_CHARS.search(fix)
    ):
        return "links.fix_route must be 1 to 300 characters"
    for key in ("console_url", "docs_url"):
        url = raw.get(key)
        if url is None:
            continue
        if (
            not isinstance(url, str)
            or not url.startswith("https://")
            or len(url) > 2000
            or CONTROL_CHARS.search(url)
            or " " in url
        ):
            return f"links.{key} must be an https:// URL"
    return None
