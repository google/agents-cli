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

"""Fold one graded eval case (`agent_data` turns) into a native ATIF v2.0 trajectory.

A legacy `eval run` without a Run Bundle stores each case's events inside the
grade result's `evaluation_dataset`, and `--format agentdata` bundles store raw
`agent_data` turns on disk. The fold keeps what those events carry (text,
reasoning, tool calls with their outputs/errors, per-step agent names, and
timestamps); they carry no tokens or cost.
"""

from __future__ import annotations

import datetime
import json
import math
from collections.abc import Mapping
from typing import Any

_SCHEMA_VERSION = "ATIF-v2.0"
_EVENT_TIME_KEYS = ("event_time", "eventTime", "timestamp")


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant {token!r}")


def _sanitize_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 64:
        return None
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _sanitize_value(v, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v, depth=depth + 1) for v in value]
    return value


def _parts(content: Any) -> list[Mapping[str, Any]]:
    parts = content.get("parts") if isinstance(content, Mapping) else None
    return [p for p in parts if isinstance(p, Mapping)] if isinstance(parts, list) else []


def _text(content: Any, *, thought: bool = False) -> str:
    return "".join(
        p["text"]
        for p in _parts(content)
        if isinstance(p.get("text"), str) and bool(p.get("thought")) is thought
    )


def _parse_ts(value: Any) -> datetime.datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            fval = float(value)
            if not math.isfinite(fval):
                return None
            return datetime.datetime.fromtimestamp(fval, tz=datetime.UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return (
                dt.replace(tzinfo=datetime.UTC)
                if dt.tzinfo is None
                else dt.astimezone(datetime.UTC)
            )
        except (OverflowError, ValueError):
            return None
    return None


def _event_ts(event: Mapping[str, Any]) -> datetime.datetime | None:
    for key in _EVENT_TIME_KEYS:
        if key in event and event[key] is not None:
            dt = _parse_ts(event[key])
            if dt is not None:
                return dt
    return None


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")


def _max_ts(current: str | None, candidate: datetime.datetime) -> str:
    if current is not None:
        cur_dt = _parse_ts(current)
        if cur_dt is not None and cur_dt >= candidate:
            return current
    return _iso_utc(candidate)


def _normalize_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        sanitized = _sanitize_value(raw)
        return sanitized if isinstance(sanitized, dict) else {}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw, parse_constant=_reject_non_finite)
        except (ValueError, RecursionError):
            return {}
        if isinstance(parsed, Mapping):
            sanitized = _sanitize_value(parsed)
            return sanitized if isinstance(sanitized, dict) else {}
    return {}


def _error_info(err: Any) -> dict[str, str]:
    if isinstance(err, Mapping):
        info: dict[str, str] = {}
        code = err.get("code")
        msg = err.get("message")
        if isinstance(code, str) and code.strip():
            info["code"] = code.strip()
        if isinstance(msg, str) and msg.strip():
            info["message"] = msg.strip()
        if info:
            return info
    return {"message": str(err)}


def _allocate_action_id(
    raw_id: str, step_num: int, used: set[str], synth_counter: list[int]
) -> str:
    if raw_id:
        cand = raw_id
        if cand in used:
            cand = f"{step_num}:{raw_id}"
            suffix = 2
            while cand in used:
                cand = f"{step_num}:{raw_id}-{suffix}"
                suffix += 1
        used.add(cand)
        return cand
    cand = f"call_{synth_counter[0]}"
    synth_counter[0] += 1
    while cand in used:
        cand = f"call_{synth_counter[0]}"
        synth_counter[0] += 1
    used.add(cand)
    return cand


def case_to_atif(case: Mapping[str, Any], *, session_id: str) -> dict[str, Any]:
    """Return a native `ATIF-v2.0` Trajectory dict for one `evaluation_dataset` case."""
    steps: list[dict[str, Any]] = []
    prompt = _text(case.get("prompt"))
    if prompt:
        steps.append({"source": "user", "content": [{"type": "text", "text": prompt}]})

    agent_name: str | None = None
    used_action_ids: set[str] = set()
    synth_counter = [0]
    # action_id -> (action dict, owning step dict, raw_call_id)
    actions_by_id: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {}
    # Unanswered queues: by raw id, id-less calls, and all unanswered calls in call order.
    pending_by_raw_id: dict[str, list[str]] = {}
    last_by_raw_id: dict[str, str] = {}
    pending_idless: list[str] = []
    pending_all: list[str] = []

    def _claim_action(aid: str) -> None:
        if aid in pending_all:
            pending_all.remove(aid)
        if aid in pending_idless:
            pending_idless.remove(aid)
        raw_cid = actions_by_id[aid][2]
        if raw_cid and raw_cid in pending_by_raw_id and aid in pending_by_raw_id[raw_cid]:
            pending_by_raw_id[raw_cid].remove(aid)

    agent_data = case.get("agent_data")
    raw_turns = agent_data.get("turns") if isinstance(agent_data, Mapping) else None
    turns = raw_turns if isinstance(raw_turns, list) else []
    for turn in turns:
        raw_events = turn.get("events") if isinstance(turn, Mapping) else None
        if not isinstance(raw_events, list):
            continue
        for event in raw_events:
            if not isinstance(event, Mapping):
                continue
            content = event.get("content")
            dt = _event_ts(event)
            ts = _iso_utc(dt) if dt is not None else None
            text, parts = _text(content), _parts(content)
            responses = [
                resp
                for p in parts
                if isinstance(
                    (resp := p.get("function_response") or p.get("functionResponse")),
                    Mapping,
                )
            ]
            for resp in responses:
                raw_rid = resp.get("id")
                rid = str(raw_rid).strip() if raw_rid is not None else ""
                resp_name = (
                    resp.get("name").strip() if isinstance(resp.get("name"), str) else ""
                )
                target_aid: str | None = None
                if rid:
                    queue = pending_by_raw_id.get(rid)
                    if queue:
                        target_aid = queue[0]
                    elif rid in last_by_raw_id:
                        target_aid = last_by_raw_id[rid]
                else:
                    # Prefer unanswered id-less calls; fall back to oldest unanswered call
                    # (matching tool name first) so id-less responses pair with id-ful calls too.
                    if pending_idless:
                        target_aid = next(
                            (
                                a
                                for a in pending_idless
                                if resp_name and actions_by_id[a][0]["name"] == resp_name
                            ),
                            pending_idless[0],
                        )
                    elif pending_all:
                        target_aid = next(
                            (
                                a
                                for a in pending_all
                                if resp_name and actions_by_id[a][0]["name"] == resp_name
                            ),
                            pending_all[0],
                        )
                if target_aid is None:
                    continue
                _claim_action(target_aid)
                act, owning_step, _ = actions_by_id[target_aid]
                body = resp.get("response")
                act.setdefault("output", []).append(
                    {"type": "text", "text": _json_text(body)}
                )
                if isinstance(body, Mapping) and body.get("error"):
                    act["errored"] = True
                    act["error"] = _error_info(body["error"])
                if dt is not None:
                    act["end_time"] = _max_ts(
                        act.get("end_time") or act.get("start_time"), dt
                    )
                    owning_step["end_time"] = _max_ts(
                        owning_step.get("end_time") or owning_step.get("start_time"),
                        dt,
                    )

            raw_author = event.get("author")
            author = raw_author.strip() if isinstance(raw_author, str) else ""
            raw_calls = [
                call
                for p in parts
                if isinstance(
                    (call := p.get("function_call") or p.get("functionCall")),
                    Mapping,
                )
            ]
            if author == "user" and not raw_calls:
                if text:
                    u_step: dict[str, Any] = {
                        "source": "user",
                        "content": [{"type": "text", "text": text}],
                    }
                    if ts is not None:
                        u_step["start_time"] = ts
                        u_step["end_time"] = ts
                    steps.append(u_step)
                continue

            reasoning = _text(content, thought=True)
            if not text and not raw_calls and not reasoning:
                continue
            if author and author != "user":
                agent_name = agent_name or author

            step_num = len(steps) + 1
            step_content: list[dict[str, Any]] = []
            if reasoning:
                step_content.append(
                    {"type": "reasoning", "reasoning": {"text": reasoning}}
                )
            if text:
                step_content.append({"type": "text", "text": text})

            step_actions: list[dict[str, Any]] = []
            for call in raw_calls:
                raw_cid = call.get("id")
                cid_str = str(raw_cid).strip() if raw_cid is not None else ""
                aid = _allocate_action_id(
                    cid_str, step_num, used_action_ids, synth_counter
                )
                raw_name = call.get("name")
                fn_name = (
                    raw_name.strip()
                    if isinstance(raw_name, str) and raw_name.strip()
                    else "tool"
                )
                act = {
                    "action_id": aid,
                    "type": "tool",
                    "name": fn_name,
                    "arguments": _normalize_args(call.get("args")),
                }
                if ts is not None:
                    act["start_time"] = ts
                step_actions.append(act)
                step_content.append({"type": "action", "action_id": aid})
                pending_all.append(aid)
                if cid_str:
                    pending_by_raw_id.setdefault(cid_str, []).append(aid)
                    last_by_raw_id[cid_str] = aid
                else:
                    pending_idless.append(aid)

            a_step: dict[str, Any] = {"source": "agent", "content": step_content}
            if author and author != "user":
                a_step["agent_name"] = author
            if ts is not None:
                a_step["start_time"] = ts
                a_step["end_time"] = ts
            if step_actions:
                a_step["actions"] = step_actions
                for act, call in zip(step_actions, raw_calls, strict=True):
                    raw_cid = call.get("id")
                    cid_str = str(raw_cid).strip() if raw_cid is not None else ""
                    actions_by_id[act["action_id"]] = (act, a_step, cid_str)
            steps.append(a_step)

    numbered_steps = [{"step_id": i, **s} for i, s in enumerate(steps, 1)]
    starts = [
        dt for s in numbered_steps if (dt := _parse_ts(s.get("start_time"))) is not None
    ]
    ends = [
        dt
        for s in numbered_steps
        if (dt := _parse_ts(s.get("end_time") or s.get("start_time"))) is not None
    ]
    eff_sid = (
        session_id.strip()
        if isinstance(session_id, str) and session_id.strip()
        else "trajectory-1"
    )
    final_metrics: dict[str, Any] = {"total_steps": len(numbered_steps)}
    doc: dict[str, Any] = {
        "schema_version": _SCHEMA_VERSION,
        "schema_kind": "trajectory",
        "session_id": eff_sid,
        "trajectory_id": eff_sid,
        "agent": {"name": agent_name or "agent", "version": "unknown"},
        "steps": numbered_steps,
        "step_count": len(numbered_steps),
        "final_metrics": final_metrics,
    }
    if starts:
        min_start = min(starts)
        doc["start_time"] = _iso_utc(min_start)
        if ends:
            max_end = max(ends)
            doc["end_time"] = _iso_utc(max_end)
            final_metrics["total_duration_ms"] = max(
                0.0, (max_end - min_start).total_seconds() * 1000.0
            )
    elif ends:
        doc["end_time"] = _iso_utc(max(ends))
    return doc


def _json_text(value: Any) -> str:
    # ADK wraps a plain tool return as {"result": ...}.
    if isinstance(value, Mapping) and set(value) == {"result"}:
        value = value["result"]
    if isinstance(value, str):
        return value
    sanitized = _sanitize_value(value)
    try:
        return json.dumps(sanitized, allow_nan=False, default=str)
    except (TypeError, ValueError):
        return str(value)
