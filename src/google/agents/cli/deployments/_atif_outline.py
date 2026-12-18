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

"""The outline of an ATIF document (Q12 of #672): every step with light fields only.

`outline_of` and `steps_of` are pure views of a document, so every source (BigQuery, GCS,
Cloud Trace, an extension) answers the same shape. A reader opens the outline first and
asks for the content of the steps it shows (`steps_of`).

Both read ATIF 2.0 as well (`_atif2`): a row has the same keys as a 1.x one, from the 2.0 fields
and `extensions["com.google.adk"]`; its `metrics` has the 2.0 names. A bundle is read one
trajectory at a time: the root, or the one `trajectory_id` names.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from ._atif import (
    EXTRA_EXTENSION,
    InvalidStepRangeError,
    InvalidTrajectoryError,
    v1_step_failed,
    v2_failed,
    v2_root,
)
from ._atif2 import ADK_EXTENSION, is_atif2

OUTLINE_SCHEMA = "trace-outline/v1"
STEPS_SCHEMA = "trace-steps/v1"
PREVIEW_CHARS = 200
# One content read returns at most this many steps; a viewer asks for the ones it shows.
MAX_STEPS_PER_READ = 100
_RANGE = re.compile(r"([0-9]{1,9})(?:-([0-9]{1,9}))?", re.ASCII)


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            str(b["text"]) for b in value if isinstance(b, Mapping) and b.get("text")
        )
    return ""


def _results(step: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    obs = step.get("observation")
    results = obs.get("results") if isinstance(obs, Mapping) else None
    return (
        [r for r in results if isinstance(r, Mapping)]
        if isinstance(results, list)
        else []
    )


def _size(value: Any) -> int:
    """Characters of a tool argument or result as the viewer counts them: a string as is, else its indented JSON."""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value)
    try:
        return len(json.dumps(value, indent=2, ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(value))


# The viewer's `unwrapRepr` (atif/analyze.ts): a result that is a Python repr of one `content` or `output` string.
_PY_SINGLE_KEY = re.compile(
    r"""^\{\s*'(?:content|output)'\s*:\s*(?:'((?:[^'\\]|\\.)*)\\?(?:'\s*\})?|"((?:[^"\\]|\\.)*)\\?(?:"\s*\})?)$""",
    re.DOTALL,
)
_PY_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"'}
_PY_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|(.))", re.DOTALL)


def _unwrap_repr(text: str) -> str:
    m = _PY_SINGLE_KEY.match(text.strip())
    body = (m.group(1) if m.group(1) is not None else m.group(2)) if m else None
    if body is None:
        return text

    def read(e: re.Match[str]) -> str:
        if e.group(1) or e.group(2):
            return chr(int(e.group(1) or e.group(2), 16))
        return _PY_ESCAPES.get(e.group(3), e.group(0))

    return _PY_ESCAPE.sub(read, body)


def _result_size(content: Any) -> int:
    """Characters of a 1.x tool result as the viewer reads it: a string unwrapped from its repr, parts as their text, else indented JSON."""
    if isinstance(content, str):
        return len(_unwrap_repr(content))
    if isinstance(content, list) and all(
        isinstance(p, Mapping) and "type" in p for p in content
    ):
        return len(
            "\n\n".join(str(p.get("text") or "") for p in content if p.get("text"))
        )
    return _size(content)


def _times(source: Any, start: str, end: str, duration: str | None) -> dict[str, Any]:
    """The start, end and length a tool call or its result carries, each only when it has the contract's type."""
    if not isinstance(source, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key, name in (("started_at", start), ("ended_at", end)):
        if isinstance(source.get(name), str) and source[name]:
            out[key] = source[name]
    if duration and _is_int(source.get(duration)):
        out["duration_ms"] = source[duration]
    return out


def _tool_times(times: list[dict[str, Any]]) -> dict[str, Any]:
    """`tool_times`, one entry per tool name in order, when any call has a time (the waterfall draws parallel calls by them)."""
    return {"tool_times": times} if any(times) else {}


def _is_int(v: Any, minimum: int = 0) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= minimum


_ROW_FIELDS = {
    "node": lambda v: isinstance(v, str),
    "node_path": lambda v: isinstance(v, str),
    "node_run": _is_int,
    "invocation_id": lambda v: isinstance(v, str),
    "started_at": lambda v: isinstance(v, str),
    "duration_ms": _is_int,
    "route": lambda v: isinstance(v, Mapping) and "from" in v and "to" in v,
}


_SPAN_KEYS = {
    "agent": "span_agent",
    "archetype": "span_archetype",
    "driver": "span_driver",
}


def _span_fields(extra: Any) -> dict[str, str]:
    """`extra["span"]` as the viewer groups and gates a run by: the agent, the archetype and the driver, each capped like a preview."""
    span = extra.get("span") if isinstance(extra, Mapping) else None
    if not isinstance(span, Mapping):
        return {}
    return {
        out: span[key][:PREVIEW_CHARS]
        for key, out in _SPAN_KEYS.items()
        if isinstance(span.get(key), str) and span[key]
    }


def _outline_step(step: Mapping[str, Any]) -> dict[str, Any]:
    extra = step.get("extra")
    extra = extra if isinstance(extra, Mapping) else {}
    results = _results(step)
    calls = (
        [c for c in step.get("tool_calls") or [] if isinstance(c, Mapping)]
        if isinstance(step.get("tool_calls"), list)
        else []
    )
    names = [str(c.get("function_name") or "") for c in calls]
    reasoning = _size(step.get("reasoning_content"))
    wrote = (
        len(_text(step.get("message")))
        + reasoning
        + sum(_size(c.get("arguments")) for c in calls)
    )
    preview = _text(step.get("message"))
    has_message = bool(preview)
    if not preview and results:
        preview = _text(results[0].get("content"))
    if not preview and names:
        preview = "→ " + ", ".join(names)
    out: dict[str, Any] = {
        "step_id": step.get("step_id"),
        "source": step.get("source"),
        "tool_names": names,
        "error": v1_step_failed(step),
        "preview": preview[:PREVIEW_CHARS],
        "content_chars": wrote + sum(_result_size(r.get("content")) for r in results),
        "out_chars": wrote,
    }
    if has_message:
        out["has_message"] = True
    by_id = {r.get("source_call_id"): r for r in results if r.get("source_call_id")}
    out.update(
        _tool_times(
            [
                _times(
                    (by_id.get(c.get("tool_call_id")) or {}).get("extra"),
                    "started_at",
                    "ended_at",
                    "duration_ms",
                )
                for c in calls
            ]
        )
    )
    for key in ("timestamp", "model_name", "metrics"):
        if step.get(key):
            out[key] = step[key]
    # What the trajectory view groups and draws by (see `_agent_events_atif`); a hook's
    # values are kept only when they have the contract's type.
    for key, ok in _ROW_FIELDS.items():
        if ok(extra.get(key)):
            out[key] = extra[key]
    out.update(_span_fields(extra))
    return out


def _adk(obj: Any) -> Mapping[str, Any]:
    """`extensions["com.google.adk"]` (or upgraded `com.google.agents-cli.extra`) of a 2.0 object."""
    ext = obj.get("extensions") if isinstance(obj, Mapping) else None
    if not isinstance(ext, Mapping):
        return {}
    adk = ext.get(ADK_EXTENSION)
    if isinstance(adk, Mapping):
        return adk
    upgraded = ext.get(EXTRA_EXTENSION)
    return upgraded if isinstance(upgraded, Mapping) else {}


def _guarded(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """A document too malformed (or too deep) to slice is an InvalidTrajectoryError, not a traceback."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except (TypeError, AttributeError, RecursionError) as exc:
            raise InvalidTrajectoryError(
                f"Trajectory could not be read ({type(exc).__name__})."
            ) from exc

    return wrapper


def _maps(value: Any) -> list[Mapping[str, Any]]:
    """The objects of a list, or nothing when `value` is not a list (a malformed document)."""
    return [x for x in value if isinstance(x, Mapping)] if isinstance(value, list) else []


def _parts_text(parts: Any) -> str:
    return _text(parts if isinstance(parts, list) else [])


def _outline_step2(step: Mapping[str, Any]) -> dict[str, Any]:
    actions = _maps(step.get("actions"))
    names = [str(a.get("name") or "") for a in actions if a.get("type") in (None, "tool")]
    raw_content = step.get("content")
    content: list[Any] = raw_content if isinstance(raw_content, list) else []
    wrote = (
        sum(
            len(p["text"]) if isinstance(p.get("text"), str) else _size(p.get("data"))
            for p in content
            if isinstance(p, Mapping) and "reasoning" not in p
        )
        + sum(
            _size(p["reasoning"].get("text"))
            for p in content
            if isinstance(p, Mapping) and isinstance(p.get("reasoning"), Mapping)
        )
        + sum(_size(a.get("arguments")) for a in actions)
    )
    preview = _parts_text(step.get("content"))
    has_message = bool(preview)
    if not preview and actions:
        preview = _parts_text(actions[0].get("output"))
    if not preview and names:
        preview = "→ " + ", ".join(names)
    out: dict[str, Any] = {
        "step_id": step.get("step_id"),
        "source": step.get("source"),
        "tool_names": names,
        "error": v2_failed({}, [step]),
        "preview": preview[:PREVIEW_CHARS],
        "content_chars": wrote + sum(len(_parts_text(a.get("output"))) for a in actions),
        "out_chars": wrote,
    }
    if has_message:
        out["has_message"] = True
    out.update(
        _tool_times(
            [
                _times(
                    {**a, "duration_ms": _adk(a).get("duration_ms")},
                    "start_time",
                    "end_time",
                    "duration_ms",
                )
                for a in actions
                if a.get("type") in (None, "tool")
            ]
        )
    )
    model = step.get("model")
    for key, value in (
        ("timestamp", step.get("start_time")),
        ("model_name", model.get("name") if isinstance(model, Mapping) else None),
        ("metrics", step.get("metrics")),
        ("stop_reason", step.get("stop_reason")),
    ):
        if value:
            out[key] = value
    adk = _adk(step)
    for key, ok in _ROW_FIELDS.items():
        if ok(adk.get(key)):
            out[key] = adk[key]
    out.update(_span_fields(adk))
    if isinstance(step.get("start_time"), str):
        out["started_at"] = step["start_time"]
    if isinstance(step.get("end_time"), str):
        out["ended_at"] = step["end_time"]
    subagents = [
        c["subagent"]["trajectory_id"]
        for a in actions
        if isinstance(c := a.get("canonical"), Mapping)
        and isinstance(c.get("subagent"), Mapping)
        and c["subagent"].get("trajectory_id")
    ]
    if subagents:
        out["subagent_trajectory_ids"] = subagents
    return out


def _agent_name(trajectory: Mapping[str, Any]) -> Any:
    agent = trajectory.get("agent")
    return agent.get("name") if isinstance(agent, Mapping) else None


@_guarded
def outline_of(
    doc: Mapping[str, Any], trajectory_id: str | None = None
) -> dict[str, Any]:
    """The envelope of `doc` (session, agent, final metrics, extra) and a light row per step.

    For a 2.0 bundle the envelope is the chosen trajectory's, plus `trajectories`: one line
    for each (id, parent, parent action and step, agent, step count).
    """
    if is_atif2(doc):
        pick, pick_steps = v2_root(doc, trajectory_id)
        out = {k: v for k, v in pick.items() if k != "steps"}
        ext_raw = out.get("extensions")
        if isinstance(ext_raw, Mapping):
            ext = dict(ext_raw)
            changed = False
            for ns in (ADK_EXTENSION, EXTRA_EXTENSION):
                ns_val = ext.get(ns)
                if isinstance(ns_val, Mapping) and "request_shared" in ns_val:
                    ext[ns] = {k: v for k, v in ns_val.items() if k != "request_shared"}
                    changed = True
            if changed:
                out["extensions"] = ext
        if pick is not doc:
            out["trajectories"] = [
                {
                    k: v
                    for k, v in (
                        ("trajectory_id", t.get("trajectory_id")),
                        ("parent_trajectory_id", t.get("parent_trajectory_id")),
                        ("parent_action_id", t.get("parent_action_id")),
                        ("parent_step_id", t.get("parent_step_id")),
                        ("agent_name", _agent_name(t)),
                        ("step_count", len(_maps(t.get("steps")))),
                    )
                    if v is not None
                }
                for t in _maps(doc.get("trajectories"))
            ]
        out["schema"] = OUTLINE_SCHEMA
        out["steps"] = [_outline_step2(s) for s in pick_steps]
        return out
    out = {k: v for k, v in doc.items() if k != "steps"}
    # The shared texts come with the steps read (`steps_of`), not with every outline.
    extra = out.get("extra")
    if isinstance(extra, Mapping) and "request_shared" in extra:
        out["extra"] = {k: v for k, v in extra.items() if k != "request_shared"}
    out["schema"] = OUTLINE_SCHEMA
    out["steps"] = [
        _outline_step(s) for s in doc.get("steps") or [] if isinstance(s, Mapping)
    ]
    return out


def parse_step_range(text: str) -> tuple[int, int]:
    """`7` or `5-9` (ASCII step ids, inclusive) as `(first, last)`, at most `MAX_STEPS_PER_READ` steps."""
    m = _RANGE.fullmatch(text)
    lo, hi = (int(m[1]), int(m[2] or m[1])) if m else (0, 0)
    if lo < 1 or hi < lo:
        raise InvalidStepRangeError(f"Invalid step range '{text}': use N or N-M, from 1.")
    if hi - lo + 1 > MAX_STEPS_PER_READ:
        raise InvalidStepRangeError(
            f"Step range '{text}' is over {MAX_STEPS_PER_READ} steps: ask for fewer at a time."
        )
    return lo, hi


@_guarded
def steps_of(
    doc: Mapping[str, Any], first: int, last: int, trajectory_id: str | None = None
) -> dict[str, Any]:
    """The full content of steps `first` to `last` (ids, inclusive) of `doc`.

    `schema_version` says what the steps are; a 2.0 bundle answers for one trajectory
    (`trajectory_id`, the root by default) and says which.
    """
    v2 = is_atif2(doc)
    if v2:
        pick, held = v2_root(doc, trajectory_id)
    else:
        pick, held = doc, _maps(doc.get("steps"))
    steps = [
        s
        for s in held
        if isinstance(s.get("step_id"), int) and first <= s["step_id"] <= last
    ]
    out: dict[str, Any] = {
        "schema": STEPS_SCHEMA,
        "schema_version": doc.get("schema_version"),
        "session_id": doc.get("session_id"),
        "total_steps": len(held),
        "steps": steps,
    }
    if v2:
        out["trajectory_id"] = pick.get("trajectory_id")
    # The system texts and tool lists these steps refer to.
    holder = _adk(pick) if v2 else pick.get("extra")
    shared = holder.get("request_shared") if isinstance(holder, Mapping) else None
    if isinstance(shared, Mapping):
        keep: dict[str, Any] = {}
        for kind, field in (("system", "system_ref"), ("tools", "tools_ref")):
            table = shared.get(kind)
            refs = set()
            for s in steps:
                x = _adk(s) if v2 else s.get("extra")
                req = x.get("request") if isinstance(x, Mapping) else None
                ref = req.get(field) if isinstance(req, Mapping) else None
                if isinstance(ref, str):
                    refs.add(ref)
            if isinstance(table, Mapping) and (
                found := {k: v for k, v in table.items() if k in refs}
            ):
                keep[kind] = found
        if keep:
            out["request_shared"] = keep
    return out
