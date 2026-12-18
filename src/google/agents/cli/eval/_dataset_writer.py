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

"""Create evaluation datasets and save eval cases from sessions or trajectories.

Supports saving single- or multi-turn conversations from:
- Local ADK SQLite sessions (`<repo>/artifacts/sessions.db` or `--session-db`)
- Local Playground / `agents-cli run` event logs (`<repo>/artifacts/agent_events/*.jsonl`)
- Live ADK HTTP servers (`GET /apps/{app}/users/{user_id}/sessions/{session_id}`)
- Exported ADK Session JSON, raw ADK Event lists, or ATIF trajectory JSON files

Preserves the target dataset's existing format (`adk-evalset` vs `agents-cli`)
when appending, and writes files atomically so interrupted writes never corrupt
existing datasets. Pure Python stdlib — zero `google-adk` runtime dependency.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import click

from google.agents.cli._json_output import CommandError, ErrorCode
from google.agents.cli._project import ProjectConfig, has_manifest
from google.agents.cli.eval._dataset_catalog import (
    DatasetCatalog,
    InvalidDatasetJsonError,
    _is_valid_dataset_id,
    dataset_stem,
    detect_dataset_format,
    infer_repo_root_for_dataset_path,
    resolve_dataset_file,
)
from google.agents.cli.eval._datasets import resolve_local_eval_repo

EVAL_DATASET_CREATE_SCHEMA = "eval-dataset-create/v1"
EVAL_DATASET_ADD_CASE_SCHEMA = "eval-dataset-add-case/v1"
EVAL_DATASET_REMOVE_CASE_SCHEMA = "eval-dataset-remove-case/v1"
EVAL_DATASET_GENERATE_CASES_SCHEMA = "eval-dataset-generate-cases/v1"

DatasetWriteFormat = Literal["agents-cli", "adk-evalset"]

_HTTP_TIMEOUT_SECONDS = 15.0
_SLUG_RE = re.compile(r"[^A-Za-z0-9_.:~@+=-]+")
_CASE_SLUG_RE = re.compile(r"[^a-z0-9]+")
_OPAQUE_SESSION_ID_RE = re.compile(
    r"^(?:"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|[0-9a-f]{16,}"
    r"|(?:sess|session|playground)[_-]?[0-9a-f]{8,}(?:-[0-9a-f]{4,}){0,4}"
    r")$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExtractedToolCall:
    """One expected tool call captured from a session turn."""

    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class ExtractedToolResponse:
    """One tool response captured from a session turn."""

    name: str
    response: dict[str, Any]


@dataclass(frozen=True)
class ExtractedTurn:
    """One user-to-agent turn extracted from a session or trajectory."""

    invocation_id: str | None
    user_content: dict[str, Any]
    final_response: dict[str, Any] | None = None
    tool_calls: tuple[ExtractedToolCall, ...] = ()
    tool_responses: tuple[ExtractedToolResponse, ...] = ()
    timestamp: float | None = None


@dataclass(frozen=True)
class ExtractedSession:
    """Normalized conversation turns extracted from a session or trajectory source."""

    session_id: str
    source: Literal["sqlite", "agent-events", "http", "file", "manual"]
    source_ref: str
    turns: tuple[ExtractedTurn, ...]
    app_name: str | None = None
    user_id: str | None = None
    initial_state: dict[str, Any] | None = None


@dataclass(frozen=True)
class ExtractedScenario:
    """One conversation scenario for dynamic user-simulated evaluation."""

    starting_prompt: str
    conversation_plan: str
    user_persona: Any = None


@dataclass(frozen=True)
class ExtractedSessionInput:
    """Initial session parameters (`SessionInput`) for eval cases."""

    app_name: str = ""
    user_id: str = "user"
    state: dict[str, Any] | None = None


def _get(mapping: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _nonempty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _clean_content(raw: Any, *, default_role: str) -> dict[str, Any] | None:
    """Normalize a GenAI Content object or string, stripping null Part fields."""
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        return {"role": default_role, "parts": [{"text": text}]}
    if not isinstance(raw, Mapping):
        return None
    raw_parts = raw.get("parts")
    parts: list[dict[str, Any]] = []
    if isinstance(raw_parts, list):
        for part in raw_parts:
            if isinstance(part, Mapping):
                cleaned = {
                    str(k): v
                    for k, v in part.items()
                    if v is not None
                    and str(k) not in ("thought_signature", "thoughtSignature")
                }
                if cleaned == {"text": ""}:
                    continue
                if cleaned:
                    parts.append(cleaned)
            elif isinstance(part, str) and part:
                parts.append({"text": part})
    if not parts:
        return None
    role = _nonempty_str(raw.get("role")) or default_role
    return {"role": role, "parts": parts}


def _content_has_non_thought_text(content: Mapping[str, Any] | None) -> bool:
    if not content:
        return False
    parts = content.get("parts")
    if not isinstance(parts, list):
        return False
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        if part.get("thought") is True:
            continue
        txt = part.get("text")
        if isinstance(txt, str) and txt.strip():
            return True
    return False


def _content_plain_text(content: Mapping[str, Any] | None) -> str:
    if not content:
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        if part.get("thought") is True:
            continue
        txt = part.get("text")
        if isinstance(txt, str) and txt:
            chunks.append(txt)
    return "\n".join(chunks).strip()


def _atif_message_text(message: Any) -> str:
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, list):
        chunks: list[str] = []
        for item in message:
            if isinstance(item, str) and item.strip():
                chunks.append(item.strip())
            elif isinstance(item, Mapping):
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    chunks.append(txt.strip())
        return "\n".join(chunks).strip()
    return ""


def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, Mapping):
        return {str(k): v for k, v in raw_args.items()}
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if stripped:
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, Mapping):
                    return {str(k): v for k, v in parsed.items()}
            except ValueError:
                pass
            return {"raw": stripped}
    return {}


def _is_user_event(event: Mapping[str, Any]) -> bool:
    author = _nonempty_str(event.get("author"))
    if author is not None:
        return author.lower() == "user"
    content = event.get("content")
    if isinstance(content, Mapping):
        role = _nonempty_str(content.get("role"))
        if role is not None and role.lower() == "user":
            raw_parts = content.get("parts")
            if isinstance(raw_parts, list) and any(
                isinstance(p, Mapping)
                and (p.get("function_response") or p.get("functionResponse"))
                for p in raw_parts
            ):
                return False
            return True
    return False


def _extract_turns_from_adk_events(events: Sequence[Any]) -> list[ExtractedTurn]:
    """Convert ADK `Event` JSON dicts into ordered `ExtractedTurn` records."""
    mapping_events = [
        cast(Mapping[str, Any], ev) for ev in events if isinstance(ev, Mapping)
    ]
    if not mapping_events:
        return []

    # Group by non-empty invocation_id (ADK standard), or split at each user event.
    has_inv_ids = any(
        _nonempty_str(_get(ev, "invocation_id", "invocationId")) is not None
        for ev in mapping_events
    )
    groups: list[tuple[str | None, list[Mapping[str, Any]]]] = []
    if has_inv_ids:
        by_inv: dict[str, list[Mapping[str, Any]]] = {}
        orphan_idx = 0
        for ev in mapping_events:
            inv_id = _nonempty_str(_get(ev, "invocation_id", "invocationId"))
            if inv_id is None:
                if _is_user_event(ev) or not groups:
                    orphan_key = f"__orphan_{orphan_idx}"
                    orphan_idx += 1
                    by_inv[orphan_key] = [ev]
                    groups.append((None, by_inv[orphan_key]))
                else:
                    groups[-1][1].append(ev)
                continue
            if inv_id not in by_inv:
                by_inv[inv_id] = []
                groups.append((inv_id, by_inv[inv_id]))
            by_inv[inv_id].append(ev)
    else:
        for ev in mapping_events:
            if _is_user_event(ev):
                groups.append((None, [ev]))
            elif groups:
                groups[-1][1].append(ev)

    turns: list[ExtractedTurn] = []
    for inv_id, inv_events in groups:
        user_content: dict[str, Any] | None = None
        turn_ts: float | None = None
        final_response: dict[str, Any] | None = None
        tool_calls: list[ExtractedToolCall] = []
        tool_responses: list[ExtractedToolResponse] = []

        for ev in inv_events:
            if _is_user_event(ev):
                cleaned_user = _clean_content(ev.get("content"), default_role="user")
                if cleaned_user is not None:
                    user_content = cleaned_user
                    raw_ts = ev.get("timestamp")
                    if isinstance(raw_ts, (int, float)):
                        turn_ts = float(raw_ts)
                continue

            raw_content = ev.get("content")
            if not isinstance(raw_content, Mapping):
                continue
            raw_parts = raw_content.get("parts")
            if not isinstance(raw_parts, list):
                continue

            has_tool_part = False
            for part in raw_parts:
                if not isinstance(part, Mapping):
                    continue
                fc = _get(part, "function_call", "functionCall")
                if isinstance(fc, Mapping):
                    has_tool_part = True
                    tc_name = _nonempty_str(fc.get("name"))
                    if tc_name:
                        tool_calls.append(
                            ExtractedToolCall(
                                name=tc_name,
                                args=_parse_tool_args(fc.get("args")),
                            )
                        )
                fr = _get(part, "function_response", "functionResponse")
                if isinstance(fr, Mapping):
                    has_tool_part = True
                    fr_name = _nonempty_str(fr.get("name"))
                    raw_resp = fr.get("response")
                    resp_map = (
                        {str(k): v for k, v in raw_resp.items()}
                        if isinstance(raw_resp, Mapping)
                        else {"result": raw_resp}
                        if raw_resp is not None
                        else {}
                    )
                    if fr_name:
                        tool_responses.append(
                            ExtractedToolResponse(name=fr_name, response=resp_map)
                        )

            is_partial = ev.get("partial") is True
            if not is_partial and not has_tool_part:
                cleaned_resp = _clean_content(raw_content, default_role="model")
                if cleaned_resp is not None:
                    # Prefer responses with non-thought text (mirrors ADK EvaluationGenerator).
                    final_has_text = _content_has_non_thought_text(final_response)
                    cand_has_text = _content_has_non_thought_text(cleaned_resp)
                    if not final_has_text or cand_has_text:
                        final_response = cleaned_resp

        if user_content is None:
            continue
        turns.append(
            ExtractedTurn(
                invocation_id=inv_id,
                user_content=user_content,
                final_response=final_response,
                tool_calls=tuple(tool_calls),
                tool_responses=tuple(tool_responses),
                timestamp=turn_ts,
            )
        )

    return turns


def _atif_step_text(step: Mapping[str, Any]) -> str:
    """Extract plain text from either ATIF 1.x `message` or ATIF 2.0 `content[]`."""
    if "message" in step:
        return _atif_message_text(step.get("message"))
    parts = step.get("content")
    if isinstance(parts, list):
        chunks = [
            p["text"]
            for p in parts
            if isinstance(p, Mapping)
            and p.get("type") in (None, "text")
            and isinstance(p.get("text"), str)
            and p["text"]
        ]
        return "\n".join(chunks)
    return ""


def _parse_tool_response_text(text: str) -> dict[str, Any]:
    """Parse JSON-object tool response text to a dict, else wrap as `{"result": text}`."""
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"result": text}
    if isinstance(parsed, Mapping):
        return {str(k): v for k, v in parsed.items()}
    return {"result": text}


def _is_synthetic_observation_action(raw_act: Mapping[str, Any]) -> bool:
    """True for synthetic ATIF v2.0 actions representing unlinked observations."""
    if raw_act.get("type") == "internal" and raw_act.get("name") == "observation":
        return True
    exts = raw_act.get("extensions")
    if isinstance(exts, Mapping):
        for ns in ("com.google.agent-eval", "com.harborframework.v1"):
            ext = exts.get(ns)
            if isinstance(ext, Mapping) and ext.get("synthetic_observation") is True:
                return True
    return False


def _extract_turns_from_atif(doc: Mapping[str, Any]) -> list[ExtractedTurn]:
    """Convert an ATIF 1.x or 2.0 trajectory (or bundle root) into ordered `ExtractedTurn`s."""
    raw_steps = doc.get("steps")
    if not isinstance(raw_steps, list):
        trajs = doc.get("trajectories")
        if isinstance(trajs, list) and trajs and isinstance(trajs[0], Mapping):
            raw_steps = trajs[0].get("steps")
    if not isinstance(raw_steps, list):
        return []

    turns: list[ExtractedTurn] = []
    cur_user: dict[str, Any] | None = None
    cur_response: dict[str, Any] | None = None
    cur_calls: list[ExtractedToolCall] = []
    cur_responses: list[ExtractedToolResponse] = []
    cur_call_names: dict[str, str] = {}

    def _flush() -> None:
        nonlocal cur_user, cur_response, cur_calls, cur_responses, cur_call_names
        if cur_user is not None:
            turns.append(
                ExtractedTurn(
                    invocation_id=f"turn_{len(turns)}",
                    user_content=cur_user,
                    final_response=cur_response,
                    tool_calls=tuple(cur_calls),
                    tool_responses=tuple(cur_responses),
                )
            )
        cur_user = None
        cur_response = None
        cur_calls = []
        cur_responses = []
        cur_call_names = {}

    for raw_step in raw_steps:
        if not isinstance(raw_step, Mapping):
            continue
        source = _nonempty_str(raw_step.get("source"))
        if source == "user":
            text = _atif_step_text(raw_step)
            if text:
                _flush()
                cur_user = {"role": "user", "parts": [{"text": text}]}
            continue
        if cur_user is None or source != "agent":
            continue

        step_calls = raw_step.get("tool_calls")
        step_actions = raw_step.get("actions")
        real_actions = (
            [
                a
                for a in step_actions
                if isinstance(a, Mapping) and not _is_synthetic_observation_action(a)
            ]
            if isinstance(step_actions, list)
            else []
        )
        has_calls = (isinstance(step_calls, list) and len(step_calls) > 0) or (
            len(real_actions) > 0
        )
        for raw_act in real_actions:
            name = _nonempty_str(raw_act.get("name"))
            if not name:
                continue
            args = _parse_tool_args(raw_act.get("arguments"))
            cur_calls.append(ExtractedToolCall(name=name, args=args))
            out_parts = raw_act.get("output")
            if isinstance(out_parts, list):
                if not out_parts:
                    resp_map: dict[str, Any] = {}
                else:
                    data_parts = [
                        p["data"]
                        for p in out_parts
                        if isinstance(p, Mapping) and isinstance(p.get("data"), Mapping)
                    ]
                    if len(data_parts) == 1 and len(out_parts) == 1:
                        resp_map = {str(k): v for k, v in data_parts[0].items()}
                    else:
                        out_text = "\n".join(
                            p["text"]
                            for p in out_parts
                            if isinstance(p, Mapping) and isinstance(p.get("text"), str)
                        )
                        resp_map = _parse_tool_response_text(out_text)
                cur_responses.append(ExtractedToolResponse(name=name, response=resp_map))
        if isinstance(step_calls, list):
            for raw_call in step_calls:
                if not isinstance(raw_call, Mapping):
                    continue
                name = _nonempty_str(_get(raw_call, "function_name", "name"))
                if not name:
                    continue
                args = _parse_tool_args(_get(raw_call, "arguments", "args"))
                cur_calls.append(ExtractedToolCall(name=name, args=args))
                call_id = _nonempty_str(_get(raw_call, "tool_call_id", "id"))
                if call_id:
                    cur_call_names[call_id] = name

        obs = raw_step.get("observation")
        if isinstance(obs, Mapping) and isinstance(obs.get("results"), list):
            for raw_res in obs["results"]:
                if not isinstance(raw_res, Mapping):
                    continue
                src_id = _nonempty_str(raw_res.get("source_call_id"))
                tool_name = (
                    cur_call_names.get(src_id, "")
                    if src_id
                    else _nonempty_str(raw_res.get("name")) or ""
                )
                if not tool_name:
                    continue
                res_content = raw_res.get("content")
                if isinstance(res_content, Mapping):
                    resp_map = {str(k): v for k, v in res_content.items()}
                elif isinstance(res_content, str):
                    resp_map = _parse_tool_response_text(res_content)
                elif res_content is not None:
                    resp_map = {"result": res_content}
                else:
                    resp_map = {}
                cur_responses.append(
                    ExtractedToolResponse(name=tool_name, response=resp_map)
                )

        msg = _atif_step_text(raw_step)
        if msg and not has_calls:
            cur_response = {"role": "model", "parts": [{"text": msg}]}

    _flush()
    return turns


def _sqlite_session_latest_mtime(
    db_path: Path, *, app_name: str | None = None, user_id: str | None = None
) -> tuple[str, float] | None:
    """Return `(session_id, update_time)` of the newest session in `db_path`, if any."""
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "sessions" not in tables or "events" not in tables:
            return None
        clauses: list[str] = []
        params: list[Any] = []
        if app_name:
            clauses.append("app_name = ?")
            params.append(app_name)
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = conn.execute(
            f"SELECT id, update_time FROM sessions {where} "
            "ORDER BY update_time DESC, rowid DESC LIMIT 1",
            params,
        ).fetchone()
        if row is None:
            return None
        sid = str(row["id"])
        ts = float(row["update_time"] or 0.0)
        return sid, ts
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        conn.close()


def load_session_from_sqlite(
    db_path: Path,
    session_id: str,
    *,
    app_name: str | None = None,
    user_id: str | None = None,
) -> ExtractedSession | None:
    """Load one session from an ADK `SqliteSessionService` database (`sessions.db`)."""
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        raise click.ClickException(
            f"Could not open session database {db_path}: {exc}"
        ) from exc

    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "sessions" not in tables or "events" not in tables:
            return None

        clauses: list[str] = []
        params: list[Any] = []
        if session_id != "latest":
            clauses.append("id = ?")
            params.append(session_id)
        if app_name:
            clauses.append("app_name = ?")
            params.append(app_name)
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        if session_id == "latest":
            rows = conn.execute(
                f"SELECT app_name, user_id, id, state, update_time FROM sessions {where} "
                "ORDER BY update_time DESC, rowid DESC LIMIT 1",
                params,
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT app_name, user_id, id, state, update_time FROM sessions {where} "
                "ORDER BY update_time DESC, rowid DESC",
                params,
            ).fetchall()

        if not rows:
            return None
        if len(rows) > 1:
            choices = ", ".join(
                f"(app={r['app_name']}, user={r['user_id']})" for r in rows[:5]
            )
            raise click.UsageError(
                f"Session '{session_id}' matched multiple entries in {db_path}: "
                f"{choices}. Pass --app and/or --user-id to disambiguate."
            )

        sess_row = rows[0]
        resolved_app = str(sess_row["app_name"])
        resolved_user = str(sess_row["user_id"])
        resolved_sid = str(sess_row["id"])

        event_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()
        }
        if "event_data" not in event_cols:
            raise click.ClickException(
                f"Session database {db_path} uses a legacy SQLAlchemy events schema "
                "without an 'event_data' column. Migrate it or pass --url / --session-file."
            )

        event_rows = conn.execute(
            "SELECT invocation_id, timestamp, event_data FROM events "
            "WHERE app_name = ? AND user_id = ? AND session_id = ? "
            "ORDER BY timestamp ASC, rowid ASC",
            (resolved_app, resolved_user, resolved_sid),
        ).fetchall()
    except sqlite3.Error as exc:
        raise click.ClickException(
            f"Failed reading session '{session_id}' from {db_path}: {exc}"
        ) from exc
    finally:
        conn.close()

    parsed_events: list[dict[str, Any]] = []
    for erow in event_rows:
        raw_text = erow["event_data"]
        if not isinstance(raw_text, str):
            continue
        try:
            ev = json.loads(raw_text)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if erow["invocation_id"] and not _get(ev, "invocation_id", "invocationId"):
            ev["invocation_id"] = str(erow["invocation_id"])
        if erow["timestamp"] is not None and "timestamp" not in ev:
            ev["timestamp"] = erow["timestamp"]
        parsed_events.append(ev)

    turns = _extract_turns_from_adk_events(parsed_events)
    if not turns:
        raise click.UsageError(
            f"Session '{resolved_sid}' in {db_path} has no user turns to save."
        )

    return ExtractedSession(
        session_id=resolved_sid,
        source="sqlite",
        source_ref=str(db_path),
        turns=tuple(turns),
        app_name=resolved_app,
        user_id=resolved_user,
    )


def load_session_from_agent_events(
    repo_root: Path,
    session_id: str,
    *,
    agent: str | None = None,
) -> ExtractedSession | None:
    """Load one session from local Playground event logs (`artifacts/agent_events/*.jsonl`)."""
    from google.agents.cli.deployments import _local_traces

    eff_agent = agent or repo_root.name
    target_sid = session_id
    if target_sid == "latest":
        listed = _local_traces.list_local_traces(repo_root, agent=eff_agent, limit=1)
        traces = listed.get("traces") or []
        if not traces:
            return None
        first_sid = _nonempty_str(traces[0].get("session_id"))
        if not first_sid:
            return None
        target_sid = first_sid

    opened = _local_traces.open_local_tree(repo_root, target_sid, agent=eff_agent)
    if opened is None:
        return None
    atif_doc, _children, _notes = opened
    turns = _extract_turns_from_atif(atif_doc)
    if not turns:
        raise click.UsageError(
            f"Local trace session '{target_sid}' under artifacts/agent_events/ "
            "has no user turns to save."
        )

    return ExtractedSession(
        session_id=target_sid,
        source="agent-events",
        source_ref=str(_local_traces.events_dir(repo_root)),
        turns=tuple(turns),
        app_name=eff_agent,
    )


def _http_get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_SECONDS) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise CommandError(
                ErrorCode.NOT_FOUND,
                f"Session endpoint returned HTTP 404 for {url}.",
            ) from exc
        raise click.ClickException(
            f"HTTP {exc.code} reading {url}: {exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise click.ClickException(f"Could not connect to {url}: {exc.reason}") from exc
    try:
        return json.loads(body)
    except ValueError as exc:
        raise click.ClickException(
            f"Endpoint {url} did not return valid JSON: {exc}"
        ) from exc


def load_session_from_http(
    base_url: str,
    session_id: str,
    *,
    app_name: str | None = None,
    user_id: str = "user",
) -> ExtractedSession:
    """Fetch one session from a live ADK HTTP server (`adk web` / `adk api_server`)."""
    root_url = base_url.rstrip("/")
    resolved_app = app_name
    if not resolved_app:
        apps = _http_get_json(f"{root_url}/list-apps")
        if isinstance(apps, list) and len(apps) == 1 and isinstance(apps[0], str):
            resolved_app = apps[0]
        else:
            raise click.UsageError(
                f"Could not infer ADK app name from {root_url}/list-apps "
                f"(got {apps!r}). Pass --app <APP_NAME>."
            )

    app_q = urllib.parse.quote(resolved_app, safe="")
    user_q = urllib.parse.quote(user_id, safe="")
    target_sid = session_id

    if target_sid == "latest":
        sessions_url = f"{root_url}/apps/{app_q}/users/{user_q}/sessions"
        raw_list = _http_get_json(sessions_url)
        items = raw_list if isinstance(raw_list, list) else []
        candidates = [s for s in items if isinstance(s, Mapping) and s.get("id")]
        if not candidates:
            raise CommandError(
                ErrorCode.NOT_FOUND,
                f"No sessions found at {sessions_url}.",
            )

        def _session_ts(s: Mapping[str, Any]) -> float:
            raw_t = _get(
                s, "lastUpdateTime", "last_update_time", "update_time", default=0
            )
            return float(raw_t) if isinstance(raw_t, (int, float)) else 0.0

        newest = max(candidates, key=_session_ts)
        target_sid = str(newest["id"])

    sid_q = urllib.parse.quote(target_sid, safe="")
    session_url = f"{root_url}/apps/{app_q}/users/{user_q}/sessions/{sid_q}"
    raw_session = _http_get_json(session_url)
    if not isinstance(raw_session, Mapping):
        raise click.ClickException(
            f"Expected JSON session object from {session_url}, got {type(raw_session).__name__}."
        )
    raw_events = raw_session.get("events")
    if not isinstance(raw_events, list):
        raise click.UsageError(
            f"Session '{target_sid}' from {session_url} contains no 'events' list."
        )
    turns = _extract_turns_from_adk_events(raw_events)
    if not turns:
        raise click.UsageError(
            f"Session '{target_sid}' from {session_url} has no user turns to save."
        )

    return ExtractedSession(
        session_id=str(raw_session.get("id") or target_sid),
        source="http",
        source_ref=session_url,
        turns=tuple(turns),
        app_name=_nonempty_str(_get(raw_session, "appName", "app_name")) or resolved_app,
        user_id=_nonempty_str(_get(raw_session, "userId", "user_id")) or user_id,
    )


def load_session_from_file(session_file: Path) -> ExtractedSession:
    """Load turns from an ADK Session JSON, raw ADK Event list, or ATIF trajectory JSON."""
    resolved = session_file.expanduser().resolve()
    if not resolved.is_file():
        raise CommandError(
            ErrorCode.NOT_FOUND,
            f"Session file not found: {session_file}",
        )
    try:
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        raise click.UsageError(
            f"Session file {session_file} could not be read: {exc}"
        ) from exc
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise click.UsageError(
            f"Session file {session_file} is not valid UTF-8: {exc}"
        ) from exc

    first_line = next(
        (line.rstrip("\r").strip() for line in text.split("\n") if line.strip()),
        "",
    )
    try:
        first_obj: Any = json.loads(first_line) if first_line else None
    except (ValueError, RecursionError):
        first_obj = None

    raw: Any
    if isinstance(first_obj, Mapping) and first_obj.get("type") in ("meta", "event"):
        from google.agents.cli.deployments._atif2_ndjson import parse_trajectory_bytes

        try:
            raw, _ = parse_trajectory_bytes(raw_bytes, source_label=str(session_file))
        except ValueError as ndjson_exc:
            raise click.UsageError(
                f"Session file {session_file} is not valid ATIF NDJSON: {ndjson_exc}"
            ) from ndjson_exc
    else:
        try:
            raw = json.loads(text)
        except (ValueError, RecursionError) as json_exc:
            raise click.UsageError(
                f"Session file {session_file} is not valid JSON: {json_exc}"
            ) from json_exc

    if isinstance(raw, Mapping) and isinstance(raw.get("prompt"), str):
        cleaned_prompt = raw["prompt"].strip()
        if not cleaned_prompt:
            raise click.UsageError(
                f"Manual case file {session_file} has an empty prompt."
            )
        raw_expected = raw.get("expected_response")
        cleaned_expected = raw_expected.strip() if isinstance(raw_expected, str) else ""
        return ExtractedSession(
            session_id="",
            source="manual",
            source_ref="manual",
            app_name=_nonempty_str(raw.get("app_name")),
            user_id=_nonempty_str(raw.get("user_id")),
            turns=(
                ExtractedTurn(
                    invocation_id="turn_0",
                    user_content={"role": "user", "parts": [{"text": cleaned_prompt}]},
                    final_response=(
                        {"role": "model", "parts": [{"text": cleaned_expected}]}
                        if cleaned_expected
                        else None
                    ),
                ),
            ),
        )

    if isinstance(raw, Mapping) and (
        isinstance(raw.get("steps"), list) or isinstance(raw.get("trajectories"), list)
    ):
        turns = _extract_turns_from_atif(raw)
        if not turns:
            raise click.UsageError(
                f"ATIF trajectory file {session_file} has no user turns to save."
            )
        agent_obj = raw.get("agent")
        if not isinstance(agent_obj, Mapping) and isinstance(
            raw.get("trajectories"), list
        ):
            first_traj = raw["trajectories"][0] if raw["trajectories"] else None
            if isinstance(first_traj, Mapping):
                agent_obj = first_traj.get("agent")
        app_name = (
            _nonempty_str(agent_obj.get("name"))
            if isinstance(agent_obj, Mapping)
            else None
        )
        sid = _nonempty_str(raw.get("session_id")) or resolved.stem
        return ExtractedSession(
            session_id=sid,
            source="file",
            source_ref=str(resolved),
            turns=tuple(turns),
            app_name=app_name,
        )

    if isinstance(raw, Mapping) and isinstance(raw.get("events"), list):
        turns = _extract_turns_from_adk_events(raw["events"])
        if not turns:
            raise click.UsageError(
                f"Session file {session_file} has no user turns to save."
            )
        raw_init = raw.get("initial_state")
        init_state = (
            {str(k): v for k, v in raw_init.items()}
            if isinstance(raw_init, Mapping)
            else None
        )
        sid = (
            _nonempty_str(raw.get("id"))
            or _nonempty_str(raw.get("session_id"))
            or resolved.stem
        )
        return ExtractedSession(
            session_id=sid,
            source="file",
            source_ref=str(resolved),
            turns=tuple(turns),
            app_name=_nonempty_str(_get(raw, "appName", "app_name")),
            user_id=_nonempty_str(_get(raw, "userId", "user_id")),
            initial_state=init_state,
        )

    if isinstance(raw, list):
        turns = _extract_turns_from_adk_events(raw)
        if not turns:
            raise click.UsageError(
                f"Event list file {session_file} has no user turns to save."
            )
        return ExtractedSession(
            session_id=resolved.stem,
            source="file",
            source_ref=str(resolved),
            turns=tuple(turns),
        )

    raise click.UsageError(
        f"Unrecognized session file format in {session_file}. Expected an ADK "
        "Session JSON (`events`), ATIF trajectory JSON (`steps`), or ADK Event list."
    )


def resolve_session_source(
    *,
    repo_root: Path | None,
    agent_name: str | None,
    session_id: str | None,
    session_file: Path | None,
    session_db: Path | None,
    url: str | None,
    app_name: str | None,
    user_id: str | None,
) -> ExtractedSession:
    """Resolve and extract conversation turns from the requested session source."""
    if session_file is not None:
        if session_id is not None:
            raise click.UsageError("Pass either --session or --session-file, not both.")
        return load_session_from_file(session_file)

    if not session_id:
        raise click.UsageError(
            "Specify --session <SESSION_ID|latest> or --session-file <PATH>."
        )

    if url:
        return load_session_from_http(
            url,
            session_id,
            app_name=app_name or agent_name,
            user_id=user_id or "user",
        )

    if session_db is not None:
        resolved_db = session_db.expanduser().resolve()
        if not resolved_db.is_file():
            raise CommandError(
                ErrorCode.NOT_FOUND,
                f"Session database not found: {session_db}",
            )
        extracted = load_session_from_sqlite(
            resolved_db, session_id, app_name=app_name, user_id=user_id
        )
        if extracted is None:
            raise CommandError(
                ErrorCode.NOT_FOUND,
                f"Session '{session_id}' not found in {session_db}.",
            )
        return extracted

    if repo_root is None:
        raise CommandError(
            ErrorCode.NOT_FOUND,
            "Could not locate local agent repository for session lookup. "
            "Run inside an agent directory or pass -C, --session-db, --session-file, or --url.",
        )

    default_db = repo_root / "artifacts" / "sessions.db"

    if session_id == "latest":
        sqlite_latest = _sqlite_session_latest_mtime(
            default_db, app_name=app_name, user_id=user_id
        )
        events_latest_sid: str | None = None
        events_latest_ts: float = -1.0
        try:
            from google.agents.cli.deployments import _local_traces

            ev_dir = _local_traces.events_dir(repo_root)
            if ev_dir.is_dir():
                listed = _local_traces.list_local_traces(
                    repo_root, agent=agent_name or repo_root.name, limit=1
                )
                traces = listed.get("traces") or []
                if traces:
                    events_latest_sid = _nonempty_str(traces[0].get("session_id"))
                    ev_file = (
                        _local_traces.find_session_file(repo_root, events_latest_sid)
                        if events_latest_sid
                        else None
                    )
                    if ev_file is not None:
                        events_latest_ts = ev_file.stat().st_mtime
        except (OSError, click.ClickException):
            events_latest_sid = None

        # Prefer sessions.db when it holds the newest session (or when agent_events
        # also points to a session that exists in sessions.db, for lossless ADK events).
        if events_latest_sid and (
            sqlite_latest is None or events_latest_ts > sqlite_latest[1]
        ):
            in_sqlite = load_session_from_sqlite(
                default_db, events_latest_sid, app_name=app_name, user_id=user_id
            )
            if in_sqlite is not None:
                return in_sqlite
            from_events = load_session_from_agent_events(
                repo_root, events_latest_sid, agent=agent_name
            )
            if from_events is not None:
                return from_events

        if sqlite_latest is not None:
            from_sqlite = load_session_from_sqlite(
                default_db, sqlite_latest[0], app_name=app_name, user_id=user_id
            )
            if from_sqlite is not None:
                return from_sqlite

        if events_latest_sid is not None:
            from_events = load_session_from_agent_events(
                repo_root, events_latest_sid, agent=agent_name
            )
            if from_events is not None:
                return from_events

        raise CommandError(
            ErrorCode.NOT_FOUND,
            f"No local sessions found under {repo_root / 'artifacts'} "
            "(checked artifacts/sessions.db and artifacts/agent_events/). "
            "Chat in Playground first, or pass --session-db, --session-file, or --url.",
        )

    from_sqlite = load_session_from_sqlite(
        default_db, session_id, app_name=app_name, user_id=user_id
    )
    if from_sqlite is not None:
        return from_sqlite

    from_events = load_session_from_agent_events(repo_root, session_id, agent=agent_name)
    if from_events is not None:
        return from_events

    raise CommandError(
        ErrorCode.NOT_FOUND,
        f"Session '{session_id}' not found in {default_db} or "
        f"{repo_root / 'artifacts' / 'agent_events'}. "
        "Pass --session-db, --session-file, or --url if the session lives elsewhere.",
    )


def _select_turns(
    turns: Sequence[ExtractedTurn], turn_indices: Sequence[int]
) -> list[ExtractedTurn]:
    if not turn_indices:
        return list(turns)
    selected: list[ExtractedTurn] = []
    seen: set[int] = set()
    for idx in turn_indices:
        if idx < 0 or idx >= len(turns):
            raise click.UsageError(
                f"Turn index {idx} is out of range (session has {len(turns)} turn(s): "
                f"0..{len(turns) - 1})."
            )
        if idx not in seen:
            seen.add(idx)
            selected.append(turns[idx])
    return selected


def _derive_case_id(
    session: ExtractedSession,
    turns: Sequence[ExtractedTurn],
    turn_indices: Sequence[int],
) -> str:
    raw_sid = session.session_id.strip()
    if raw_sid and not _OPAQUE_SESSION_ID_RE.match(raw_sid):
        base = _SLUG_RE.sub("-", raw_sid).strip("-")[:128]
    else:
        first_text = _content_plain_text(turns[0].user_content) if turns else ""
        base = _CASE_SLUG_RE.sub("-", first_text.lower()).strip("-")[:48] or "case"
    if not base or not base[0].isalnum():
        base = f"case-{base}" if base else "case"
    if turn_indices:
        suffix = "_".join(str(i) for i in dict.fromkeys(turn_indices))
        return f"{base}_t{suffix}"
    return base


def _next_unique_case_id(base_id: str, existing_ids: set[str]) -> str:
    if base_id not in existing_ids:
        return base_id
    counter = 2
    while f"{base_id}_{counter}" in existing_ids:
        counter += 1
    return f"{base_id}_{counter}"


def _build_adk_eval_case(
    case_id: str,
    session: ExtractedSession,
    turns: Sequence[ExtractedTurn],
    *,
    creation_timestamp: float,
) -> dict[str, Any]:
    conversation: list[dict[str, Any]] = []
    for idx, turn in enumerate(turns):
        inv: dict[str, Any] = {
            "invocation_id": turn.invocation_id or f"inv-{idx}",
            "user_content": turn.user_content,
        }
        if turn.final_response is not None:
            inv["final_response"] = turn.final_response
        inter: dict[str, Any] = {
            "tool_uses": [
                {"name": tc.name, "args": dict(tc.args)} for tc in turn.tool_calls
            ]
        }
        if turn.tool_responses:
            inter["tool_responses"] = [
                {"name": tr.name, "response": dict(tr.response)}
                for tr in turn.tool_responses
            ]
        inv["intermediate_data"] = inter
        if turn.timestamp is not None:
            inv["creation_timestamp"] = turn.timestamp
        conversation.append(inv)

    return {
        "eval_id": case_id,
        "conversation": conversation,
        "session_input": {
            "app_name": session.app_name or "",
            "user_id": session.user_id or "user",
            "state": dict(session.initial_state) if session.initial_state else {},
        },
        "creation_timestamp": creation_timestamp,
    }


def _build_agents_cli_case(
    case_id: str,
    session: ExtractedSession,
    turns: Sequence[ExtractedTurn],
    *,
    tags: Sequence[str] = (),
) -> dict[str, Any]:
    case_doc: dict[str, Any] = {"eval_case_id": case_id}
    if len(turns) == 1:
        turn = turns[0]
        case_doc["prompt"] = turn.user_content
        reference: dict[str, Any] = {}
        if turn.final_response is not None:
            reference["response"] = turn.final_response
        reference["tool_calls"] = [
            {"name": tc.name, "args": dict(tc.args)} for tc in turn.tool_calls
        ]
        case_doc["reference"] = reference
    else:
        case_doc["agent_data"] = {
            "turns": [
                {
                    "turn_index": idx,
                    "turn_id": turn.invocation_id or f"turn_{idx}",
                    "events": [{"author": "user", "content": turn.user_content}],
                }
                for idx, turn in enumerate(turns)
            ]
        }
        case_doc["reference"] = {
            "turns": [
                {
                    **(
                        {"response": turn.final_response}
                        if turn.final_response is not None
                        else {}
                    ),
                    "tool_calls": [
                        {"name": tc.name, "args": dict(tc.args)} for tc in turn.tool_calls
                    ],
                }
                for turn in turns
            ]
        }

    session_obj: dict[str, Any] = {}
    if session.app_name:
        session_obj["app_name"] = session.app_name
    if session.user_id:
        session_obj["user_id"] = session.user_id
    if session.initial_state:
        session_obj["state"] = dict(session.initial_state)
    if session_obj:
        case_doc["session"] = session_obj

    meta_tags = list(dict.fromkeys([t.strip() for t in tags if t.strip()]))
    if not meta_tags:
        meta_tags = ["from-session"]
    metadata: dict[str, Any] = {
        "source": "session",
        "session_id": session.session_id,
        "tags": meta_tags,
    }
    case_doc["metadata"] = metadata
    return case_doc


def load_session_input_from_file(session_input_file: Path) -> ExtractedSessionInput:
    """Load ADK `SessionInput` JSON (`app_name`, `user_id`, `state`)."""
    resolved = session_input_file.expanduser().resolve()
    if not resolved.is_file():
        raise CommandError(
            ErrorCode.NOT_FOUND,
            f"Session input file not found: {session_input_file}",
        )
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise click.UsageError(
            f"Session input file {session_input_file} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise click.UsageError(
            f"Session input file {session_input_file} must be a JSON object."
        )

    app_name = _nonempty_str(_get(raw, "app_name", "appName")) or ""
    user_id = _nonempty_str(_get(raw, "user_id", "userId")) or "user"
    raw_state = raw.get("state")
    if raw_state is not None and not isinstance(raw_state, Mapping):
        raise click.UsageError(
            f"Session input file {session_input_file} has non-object 'state' field."
        )
    state = (
        {str(k): v for k, v in raw_state.items()}
        if isinstance(raw_state, Mapping)
        else {}
    )
    return ExtractedSessionInput(app_name=app_name, user_id=user_id, state=state)


def _parse_single_scenario(raw_item: Any, *, context: str) -> ExtractedScenario:
    if not isinstance(raw_item, Mapping):
        raise click.UsageError(f"Scenario {context} must be a JSON object.")
    starting_prompt = _nonempty_str(_get(raw_item, "starting_prompt", "startingPrompt"))
    conversation_plan = _nonempty_str(
        _get(raw_item, "conversation_plan", "conversationPlan")
    )
    if not starting_prompt:
        raise click.UsageError(
            f"Scenario {context} is missing a non-empty 'starting_prompt'."
        )
    if not conversation_plan:
        raise click.UsageError(
            f"Scenario {context} is missing a non-empty 'conversation_plan'."
        )
    user_persona = _get(raw_item, "user_persona", "userPersona")
    return ExtractedScenario(
        starting_prompt=starting_prompt,
        conversation_plan=conversation_plan,
        user_persona=user_persona,
    )


def load_scenarios_from_file(scenarios_file: Path) -> list[ExtractedScenario]:
    """Load ADK `ConversationScenarios` JSON (`{"scenarios": [...]}` or list/object)."""
    resolved = scenarios_file.expanduser().resolve()
    if not resolved.is_file():
        raise CommandError(
            ErrorCode.NOT_FOUND,
            f"Scenarios file not found: {scenarios_file}",
        )
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise click.UsageError(
            f"Scenarios file {scenarios_file} is not valid JSON: {exc}"
        ) from exc

    raw_items: list[Any]
    if isinstance(raw, list):
        raw_items = raw
    elif isinstance(raw, Mapping):
        if "scenarios" in raw:
            if not isinstance(raw["scenarios"], list):
                raise click.UsageError(
                    f"Scenarios file {scenarios_file} has non-list 'scenarios' field."
                )
            raw_items = raw["scenarios"]
        elif any(
            k in raw
            for k in (
                "starting_prompt",
                "startingPrompt",
                "conversation_plan",
                "conversationPlan",
            )
        ):
            raw_items = [raw]
        else:
            raise click.UsageError(
                f"Scenarios file {scenarios_file} must contain a 'scenarios' list "
                "(ADK ConversationScenarios JSON)."
            )
    else:
        raise click.UsageError(
            f"Scenarios file {scenarios_file} must be a JSON object or list."
        )

    if not raw_items:
        raise click.UsageError(
            f"Scenarios file {scenarios_file} contains no conversation scenarios."
        )

    return [
        _parse_single_scenario(item, context=f"#{idx} in {scenarios_file}")
        for idx, item in enumerate(raw_items)
    ]


def scenario_eval_id(scenario: ExtractedScenario) -> str:
    """Compute ADK-compatible 8-char SHA-256 ID for a conversation scenario."""
    payload = {
        "starting_prompt": scenario.starting_prompt,
        "conversation_plan": scenario.conversation_plan,
        "user_persona": scenario.user_persona,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()[:8]


def _build_adk_scenario_case(
    case_id: str,
    scenario: ExtractedScenario,
    session_input: ExtractedSessionInput,
    *,
    creation_timestamp: float,
) -> dict[str, Any]:
    scen_doc: dict[str, Any] = {
        "starting_prompt": scenario.starting_prompt,
        "conversation_plan": scenario.conversation_plan,
    }
    if scenario.user_persona is not None:
        scen_doc["user_persona"] = scenario.user_persona
    return {
        "eval_id": case_id,
        "conversation_scenario": scen_doc,
        "session_input": {
            "app_name": session_input.app_name,
            "user_id": session_input.user_id,
            "state": dict(session_input.state) if session_input.state else {},
        },
        "creation_timestamp": creation_timestamp,
    }


def _build_agents_cli_scenario_case(
    case_id: str,
    scenario: ExtractedScenario,
    session_input: ExtractedSessionInput,
    *,
    tags: Sequence[str] = (),
    source: str = "scenarios-file",
) -> dict[str, Any]:
    scen_doc: dict[str, Any] = {
        "starting_prompt": scenario.starting_prompt,
        "conversation_plan": scenario.conversation_plan,
    }
    if scenario.user_persona is not None:
        scen_doc["user_persona"] = scenario.user_persona
    case_doc: dict[str, Any] = {
        "eval_case_id": case_id,
        "user_scenario": scen_doc,
    }
    session_obj: dict[str, Any] = {}
    if session_input.app_name:
        session_obj["app_name"] = session_input.app_name
    if session_input.user_id:
        session_obj["user_id"] = session_input.user_id
    if session_input.state:
        session_obj["state"] = dict(session_input.state)
    if session_obj:
        case_doc["session"] = session_obj

    meta_tags = list(dict.fromkeys([t.strip() for t in tags if t.strip()]))
    if not meta_tags:
        meta_tags = ["scenario"]
    case_doc["metadata"] = {
        "source": source,
        "tags": meta_tags,
    }
    return case_doc


def _looks_like_path(ref: str) -> bool:
    return (
        "/" in ref
        or "\\" in ref
        or ref.startswith(".")
        or ref.startswith("~")
        or ref.lower().endswith(".json")
    )


def _infer_new_format(
    repo_root: Path,
    dataset_ref: str,
    explicit_format: DatasetWriteFormat | None,
) -> DatasetWriteFormat:
    if explicit_format is not None:
        return explicit_format
    lower = dataset_ref.lower()
    if lower.endswith((".evalset.json", ".test.json")):
        return "adk-evalset"
    if lower.endswith(".json"):
        return "agents-cli"
    if has_manifest(repo_root):
        return "agents-cli"
    return "adk-evalset"


def _resolve_new_dataset_path(
    repo_root: Path,
    cfg: ProjectConfig,
    dataset_ref: str,
    fmt: DatasetWriteFormat,
) -> tuple[Path, str]:
    """Resolve destination path and canonical ID when creating a new dataset file."""
    if _looks_like_path(dataset_ref):
        raw_path = Path(dataset_ref).expanduser()
        target = raw_path if raw_path.is_absolute() else (repo_root / raw_path)
        resolved = target.resolve()
        ds_id = dataset_stem(resolved)
        if not _is_valid_dataset_id(ds_id):
            raise click.UsageError(
                f"Invalid dataset filename stem '{ds_id}' from {dataset_ref}."
            )
        return resolved, ds_id

    ds_id = dataset_ref.strip()
    if not _is_valid_dataset_id(ds_id):
        raise click.UsageError(
            f"Invalid dataset id {dataset_ref!r}. Use letters, digits, and "
            "'.', '_', '-', ':', '~', '@', '+', '=' (no spaces or '..')."
        )
    if fmt == "adk-evalset":
        agent_dir = (repo_root / cfg.agent_directory).resolve()
        if (
            cfg.agent_directory not in ("", ".")
            and agent_dir.is_dir()
            and has_manifest(repo_root)
        ):
            return agent_dir / f"{ds_id}.evalset.json", ds_id
        return repo_root / f"{ds_id}.evalset.json", ds_id

    if (cfg.language or "").lower() == "go" or (
        (repo_root / "eval" / "datasets").is_dir()
        and not (repo_root / "tests" / "eval" / "datasets").is_dir()
    ):
        return repo_root / "eval" / "datasets" / f"{ds_id}.json", ds_id
    return repo_root / "tests" / "eval" / "datasets" / f"{ds_id}.json", ds_id


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _empty_dataset_payload(
    *,
    dataset_id: str,
    fmt: DatasetWriteFormat,
    name: str | None = None,
    description: str | None = None,
    creation_timestamp: float | None = None,
) -> dict[str, Any]:
    ts = creation_timestamp if creation_timestamp is not None else time.time()
    if fmt == "adk-evalset":
        doc: dict[str, Any] = {
            "eval_set_id": dataset_id,
            "name": name or dataset_id,
        }
        if description:
            doc["description"] = description
        doc["eval_cases"] = []
        doc["creation_timestamp"] = ts
        return doc

    cli_doc: dict[str, Any] = {"id": dataset_id, "name": name or dataset_id}
    if description:
        cli_doc["description"] = description
    cli_doc["eval_cases"] = []
    return cli_doc


def _rel_display_path(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def create_eval_dataset(
    dataset_id_or_path: str,
    *,
    fmt: DatasetWriteFormat | None = None,
    name: str | None = None,
    description: str | None = None,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Create a new empty `agents-cli` or `adk-evalset` dataset file on disk."""
    notes: list[str] = []
    expanded_ref = Path(dataset_id_or_path).expanduser()
    if repo_path is None and agent is None and expanded_ref.is_absolute():
        eff_root, cfg = infer_repo_root_for_dataset_path(expanded_ref)
        agent_name: str | None = cfg.project_name or None
    else:
        repo_root, agent_name, cfg = resolve_local_eval_repo(
            agent=agent,
            repo_path=repo_path,
            cwd=cwd,
            user_config_dir=user_config_dir,
            notes=notes,
        )
        eff_root = repo_root or (cwd or Path.cwd()).resolve()
    eff_fmt = _infer_new_format(eff_root, dataset_id_or_path, fmt)
    target_path, ds_id = _resolve_new_dataset_path(
        eff_root, cfg, dataset_id_or_path, eff_fmt
    )
    if target_path.exists() and not overwrite:
        raise click.UsageError(
            f"Dataset file already exists: {target_path}. Pass --overwrite to replace it."
        )

    payload = _empty_dataset_payload(
        dataset_id=ds_id,
        fmt=eff_fmt,
        name=name,
        description=description,
    )
    _atomic_write_json(target_path, payload)

    resolved = resolve_dataset_file(target_path)
    return {
        "schema": EVAL_DATASET_CREATE_SCHEMA,
        "agent": agent_name,
        "dataset": {
            "id": resolved.dataset_id,
            "name": resolved.display_name,
            "format": resolved.format,
            "path": _rel_display_path(target_path, eff_root),
            "version": resolved.dataset_version,
            "case_count": 0,
        },
        "notes": notes,
    }


def _find_existing_dataset_target(
    dataset_id_or_path: str,
    *,
    repo_root: Path,
    cfg: ProjectConfig,
    cwd: Path,
) -> Path | None:
    raw = Path(dataset_id_or_path).expanduser()
    if raw.is_absolute():
        return raw.resolve() if raw.is_file() else None
    rel_repo = (repo_root / raw).resolve()
    if rel_repo.is_file():
        return rel_repo
    rel_cwd = (cwd / raw).resolve()
    if rel_cwd.is_file():
        return rel_cwd
    if raw.is_file():
        return raw.resolve()
    catalog = DatasetCatalog.for_repo(repo_root, cfg=cfg)
    entry = catalog.find(dataset_id_or_path)
    if entry is not None:
        return entry.path
    return None


def _open_or_init_dataset_doc(
    dataset_id_or_path: str,
    *,
    eff_root: Path,
    cfg: ProjectConfig,
    eff_cwd: Path,
    create: bool,
    fmt: DatasetWriteFormat | None,
) -> tuple[Path, dict[str, Any], DatasetWriteFormat, str, bool]:
    existing_path = _find_existing_dataset_target(
        dataset_id_or_path, repo_root=eff_root, cfg=cfg, cwd=eff_cwd
    )
    if existing_path is None:
        if not create:
            raise CommandError(
                ErrorCode.NOT_FOUND,
                f"Dataset '{dataset_id_or_path}' not found in {eff_root}. "
                "Pass --create to create a new dataset file, or run "
                "`agents-cli eval dataset list` to see existing datasets.",
            )
        eff_fmt = _infer_new_format(eff_root, dataset_id_or_path, fmt)
        target_path, ds_id = _resolve_new_dataset_path(
            eff_root, cfg, dataset_id_or_path, eff_fmt
        )
        doc = _empty_dataset_payload(dataset_id=ds_id, fmt=eff_fmt)
        return target_path, doc, eff_fmt, "eval_cases", True

    try:
        raw_doc = json.loads(existing_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise click.UsageError(
            f"Dataset file {existing_path} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(raw_doc, dict):
        raise click.UsageError(
            f"Cannot append to legacy list-format dataset {existing_path}. "
            "Create a JSON object dataset (such as *.evalset.json or "
            "tests/eval/datasets/*.json) and pass --create."
        )
    doc = dict(raw_doc)
    detected = detect_dataset_format(doc, path=existing_path)
    if detected == "adk-evalset":
        target_format: DatasetWriteFormat = "adk-evalset"
        cases_key = (
            "evalCases"
            if "evalCases" in doc and "eval_cases" not in doc
            else "eval_cases"
        )
    elif detected == "eval-rfc" and "cases" in doc and "eval_cases" not in doc:
        target_format = "agents-cli"
        cases_key = "cases"
    else:
        target_format = "agents-cli"
        cases_key = "eval_cases"
    if cases_key not in doc:
        doc[cases_key] = []
    if not isinstance(doc[cases_key], list):
        raise click.UsageError(
            f"Dataset file {existing_path} has non-list '{cases_key}' field."
        )
    return existing_path, doc, target_format, cases_key, False


def _resolve_case_versions_by_id(
    resolved: Any,
    existing_cases: Sequence[Any],
    id_keys: tuple[str, ...],
) -> dict[str, str]:
    versions: dict[str, str] = {}
    for parsed_case in resolved.test_cases:
        if parsed_case.case_version is not None:
            versions[parsed_case.eval_case_id] = parsed_case.case_version
    if len(resolved.case_versions) == len(existing_cases):
        for item, cv in zip(existing_cases, resolved.case_versions, strict=False):
            if isinstance(item, Mapping):
                cid = _nonempty_str(_get(item, *id_keys))
                if cid and cid not in versions:
                    versions[cid] = cv
    return versions


def add_scenarios_to_dataset(
    dataset_id_or_path: str,
    scenarios: Sequence[ExtractedScenario],
    *,
    session_input: ExtractedSessionInput | None = None,
    case_id: str | None = None,
    tags: Sequence[str] = (),
    create: bool = False,
    fmt: DatasetWriteFormat | None = None,
    overwrite: bool = False,
    schema: str = EVAL_DATASET_ADD_CASE_SCHEMA,
    source_kind: str = "scenarios-file",
    source_ref: str = "",
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    """Append one or more conversation scenarios into a dataset with ADK ID dedup."""
    if not scenarios:
        raise click.UsageError("At least one conversation scenario is required.")
    if case_id and case_id.strip() and len(scenarios) > 1:
        raise click.UsageError(
            "--case-id can only be used when adding a single scenario."
        )

    notes: list[str] = []
    eff_cwd = (cwd or Path.cwd()).resolve()
    expanded_ref = Path(dataset_id_or_path).expanduser()
    if repo_path is None and agent is None and expanded_ref.is_absolute():
        eff_root, cfg = infer_repo_root_for_dataset_path(expanded_ref)
        agent_name: str | None = cfg.project_name or None
    else:
        repo_root, agent_name, cfg = resolve_local_eval_repo(
            agent=agent,
            repo_path=repo_path,
            cwd=eff_cwd,
            user_config_dir=user_config_dir,
            notes=notes,
        )
        eff_root = repo_root or eff_cwd

    eff_session_input = session_input or ExtractedSessionInput(
        app_name=agent_name or "",
        user_id="user",
        state={},
    )

    target_path, doc, target_format, cases_key, created_dataset = (
        _open_or_init_dataset_doc(
            dataset_id_or_path,
            eff_root=eff_root,
            cfg=cfg,
            eff_cwd=eff_cwd,
            create=create,
            fmt=fmt,
        )
    )
    id_keys: tuple[str, ...] = (
        ("eval_id", "evalId")
        if target_format == "adk-evalset"
        else ("eval_case_id", "eval_id", "id")
    )

    existing_cases = list(doc[cases_key])
    id_to_index: dict[str, int] = {}
    for idx, item in enumerate(existing_cases):
        if isinstance(item, Mapping):
            existing_id = _nonempty_str(_get(item, *id_keys))
            if existing_id and existing_id not in id_to_index:
                id_to_index[existing_id] = idx

    now_ts = time.time()
    written_entries: list[dict[str, Any]] = []
    skipped_case_ids: list[str] = []
    added_count = 0
    replaced_count = 0

    for scenario in scenarios:
        eff_case_id = (
            case_id.strip() if case_id and case_id.strip() else scenario_eval_id(scenario)
        )
        if target_format == "adk-evalset":
            new_case = _build_adk_scenario_case(
                eff_case_id,
                scenario,
                eff_session_input,
                creation_timestamp=now_ts,
            )
        else:
            new_case = _build_agents_cli_scenario_case(
                eff_case_id,
                scenario,
                eff_session_input,
                tags=tags,
                source=source_kind,
            )

        if eff_case_id in id_to_index:
            if not overwrite:
                skipped_case_ids.append(eff_case_id)
                continue
            existing_cases[id_to_index[eff_case_id]] = new_case
            replaced_count += 1
            written_entries.append(
                {
                    "eval_case_id": eff_case_id,
                    "starting_prompt": scenario.starting_prompt,
                    "replaced": True,
                }
            )
        else:
            id_to_index[eff_case_id] = len(existing_cases)
            existing_cases.append(new_case)
            added_count += 1
            written_entries.append(
                {
                    "eval_case_id": eff_case_id,
                    "starting_prompt": scenario.starting_prompt,
                    "replaced": False,
                }
            )

    if created_dataset or added_count > 0 or replaced_count > 0:
        doc[cases_key] = existing_cases
        _atomic_write_json(target_path, doc)

    try:
        resolved = resolve_dataset_file(target_path)
    except InvalidDatasetJsonError as exc:
        raise click.ClickException(exc.message) from exc

    versions_by_id = _resolve_case_versions_by_id(resolved, existing_cases, id_keys)
    cases_out = [
        {
            "eval_case_id": entry["eval_case_id"],
            "case_version": versions_by_id.get(entry["eval_case_id"]),
            "starting_prompt": entry["starting_prompt"],
            "replaced": entry["replaced"],
        }
        for entry in written_entries
    ]

    result: dict[str, Any] = {
        "schema": schema,
        "agent": agent_name,
        "dataset": {
            "id": resolved.dataset_id,
            "name": resolved.display_name,
            "format": resolved.format,
            "path": _rel_display_path(target_path, eff_root),
            "version": resolved.dataset_version,
            "case_count": len(existing_cases),
        },
        "cases": cases_out,
        "skipped_case_ids": skipped_case_ids,
        "added_count": added_count,
        "replaced_count": replaced_count,
        "skipped_count": len(skipped_case_ids),
        "source": {
            "kind": source_kind,
            "ref": source_ref,
        },
        "created_dataset": created_dataset,
        "notes": notes,
    }
    return result


def add_case_to_dataset(
    dataset_id_or_path: str,
    *,
    session_id: str | None = None,
    session_file: Path | None = None,
    session_db: Path | None = None,
    url: str | None = None,
    prompt: str | None = None,
    expected_response: str | None = None,
    scenarios_file: Path | None = None,
    session_input_file: Path | None = None,
    app_name: str | None = None,
    user_id: str | None = None,
    case_id: str | None = None,
    turns: Sequence[int] = (),
    tags: Sequence[str] = (),
    create: bool = False,
    fmt: DatasetWriteFormat | None = None,
    overwrite: bool = False,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    """Extract a session/trajectory, manual prompt, or scenarios and update a dataset."""
    notes: list[str] = []
    eff_cwd = (cwd or Path.cwd()).resolve()
    expanded_ref = Path(dataset_id_or_path).expanduser()
    has_session_source = any(
        x is not None for x in (session_id, session_file, session_db, url)
    )
    source_kinds_selected = sum(
        bool(flag)
        for flag in (has_session_source, prompt is not None, scenarios_file is not None)
    )
    if source_kinds_selected > 1:
        raise click.UsageError(
            "Specify only one input source: --scenarios-file, --prompt, or a session "
            "source (--session / --session-file / --url)."
        )
    if expected_response is not None and prompt is None:
        raise click.UsageError("--expected-response requires --prompt.")
    if session_input_file is not None and scenarios_file is None and prompt is None:
        raise click.UsageError(
            "--session-input-file requires --scenarios-file or --prompt."
        )
    if scenarios_file is not None and turns:
        raise click.UsageError("--turn cannot be combined with --scenarios-file.")

    loaded_session_input = (
        load_session_input_from_file(session_input_file)
        if session_input_file is not None
        else None
    )

    if scenarios_file is not None:
        scenarios = load_scenarios_from_file(scenarios_file)
        if loaded_session_input is not None:
            eff_sess_input = ExtractedSessionInput(
                app_name=app_name or loaded_session_input.app_name,
                user_id=user_id or loaded_session_input.user_id,
                state=loaded_session_input.state,
            )
        else:
            eff_sess_input = (
                ExtractedSessionInput(
                    app_name=app_name or "",
                    user_id=user_id or "user",
                    state={},
                )
                if (app_name or user_id)
                else None
            )
        return add_scenarios_to_dataset(
            dataset_id_or_path,
            scenarios,
            session_input=eff_sess_input,
            case_id=case_id,
            tags=tags,
            create=create,
            fmt=fmt,
            overwrite=overwrite,
            schema=EVAL_DATASET_ADD_CASE_SCHEMA,
            source_kind="scenarios-file",
            source_ref=str(scenarios_file.expanduser().resolve()),
            agent=agent,
            repo_path=repo_path,
            cwd=cwd,
            user_config_dir=user_config_dir,
        )

    explicit_external_source = (
        session_file is not None
        or session_db is not None
        or url is not None
        or prompt is not None
    )
    if (
        repo_path is None
        and agent is None
        and expanded_ref.is_absolute()
        and explicit_external_source
    ):
        eff_root, cfg = infer_repo_root_for_dataset_path(expanded_ref)
        repo_root: Path | None = None
        agent_name: str | None = cfg.project_name or None
    else:
        repo_root, agent_name, cfg = resolve_local_eval_repo(
            agent=agent,
            repo_path=repo_path,
            cwd=eff_cwd,
            user_config_dir=user_config_dir,
            notes=notes,
        )
        eff_root = repo_root or eff_cwd

    if prompt is not None:
        cleaned_prompt = prompt.strip()
        if not cleaned_prompt:
            raise click.UsageError("--prompt must not be empty.")
        cleaned_expected = expected_response.strip() if expected_response else ""
        extracted = ExtractedSession(
            session_id="",
            source="manual",
            source_ref="manual",
            app_name=(
                app_name
                or (loaded_session_input.app_name if loaded_session_input else None)
                or agent_name
            ),
            user_id=(
                user_id
                or (loaded_session_input.user_id if loaded_session_input else None)
            ),
            initial_state=(
                dict(loaded_session_input.state)
                if loaded_session_input and loaded_session_input.state
                else None
            ),
            turns=(
                ExtractedTurn(
                    invocation_id="turn_0",
                    user_content={"role": "user", "parts": [{"text": cleaned_prompt}]},
                    final_response=(
                        {"role": "model", "parts": [{"text": cleaned_expected}]}
                        if cleaned_expected
                        else None
                    ),
                ),
            ),
        )
    else:
        extracted = resolve_session_source(
            repo_root=repo_root,
            agent_name=agent_name,
            session_id=session_id,
            session_file=session_file,
            session_db=session_db,
            url=url,
            app_name=app_name,
            user_id=user_id,
        )
    selected_turns = _select_turns(extracted.turns, turns)
    target_path, doc, target_format, cases_key, created_dataset = (
        _open_or_init_dataset_doc(
            dataset_id_or_path,
            eff_root=eff_root,
            cfg=cfg,
            eff_cwd=eff_cwd,
            create=create,
            fmt=fmt,
        )
    )

    id_keys: tuple[str, ...] = (
        ("eval_id", "evalId")
        if target_format == "adk-evalset"
        else ("eval_case_id", "eval_id", "id")
    )
    existing_cases = list(doc[cases_key])
    existing_ids: set[str] = set()
    for item in existing_cases:
        if not isinstance(item, Mapping):
            continue
        existing_id = _nonempty_str(_get(item, *id_keys))
        if existing_id:
            existing_ids.add(existing_id)

    if case_id and case_id.strip():
        eff_case_id = case_id.strip()
    else:
        base_case_id = _derive_case_id(extracted, selected_turns, turns)
        eff_case_id = (
            base_case_id
            if overwrite
            else _next_unique_case_id(base_case_id, existing_ids)
        )

    replace_idx: int | None = None
    for idx, item in enumerate(existing_cases):
        if not isinstance(item, Mapping):
            continue
        existing_id = _nonempty_str(_get(item, *id_keys))
        if existing_id == eff_case_id:
            replace_idx = idx
            break

    replaced = False
    if replace_idx is not None:
        if not overwrite:
            raise click.UsageError(
                f"Case '{eff_case_id}' already exists in {target_path}. "
                "Pass --case-id <new-id> or --overwrite to replace it."
            )

    if target_format == "adk-evalset":
        new_case = _build_adk_eval_case(
            eff_case_id, extracted, selected_turns, creation_timestamp=time.time()
        )
    else:
        new_case = _build_agents_cli_case(
            eff_case_id, extracted, selected_turns, tags=tags
        )

    if replace_idx is not None:
        existing_cases[replace_idx] = new_case
        replaced = True
    else:
        existing_cases.append(new_case)

    doc[cases_key] = existing_cases
    _atomic_write_json(target_path, doc)

    try:
        resolved = resolve_dataset_file(target_path)
    except InvalidDatasetJsonError as exc:
        raise click.ClickException(exc.message) from exc

    versions_by_id = _resolve_case_versions_by_id(resolved, existing_cases, id_keys)
    case_version = versions_by_id.get(eff_case_id)

    return {
        "schema": EVAL_DATASET_ADD_CASE_SCHEMA,
        "agent": agent_name,
        "dataset": {
            "id": resolved.dataset_id,
            "name": resolved.display_name,
            "format": resolved.format,
            "path": _rel_display_path(target_path, eff_root),
            "version": resolved.dataset_version,
            "case_count": len(existing_cases),
        },
        "case": {
            "eval_case_id": eff_case_id,
            "case_version": case_version,
            "turn_count": len(selected_turns),
            "tool_call_count": sum(len(t.tool_calls) for t in selected_turns),
            "replaced": replaced,
        },
        "source": {
            "kind": extracted.source,
            "session_id": extracted.session_id,
            "ref": extracted.source_ref,
        },
        "created_dataset": created_dataset,
        "notes": notes,
    }


def remove_case_from_dataset(
    dataset_id_or_path: str,
    case_id: str,
    *,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    """Remove an eval case by ID from an existing dataset while preserving its format."""
    target_case_id = case_id.strip()
    if not target_case_id:
        raise click.UsageError("case_id must not be empty.")

    notes: list[str] = []
    eff_cwd = (cwd or Path.cwd()).resolve()
    expanded_ref = Path(dataset_id_or_path).expanduser()
    if repo_path is None and agent is None and expanded_ref.is_absolute():
        eff_root, cfg = infer_repo_root_for_dataset_path(expanded_ref)
        agent_name: str | None = cfg.project_name or None
    else:
        repo_root, agent_name, cfg = resolve_local_eval_repo(
            agent=agent,
            repo_path=repo_path,
            cwd=eff_cwd,
            user_config_dir=user_config_dir,
            notes=notes,
        )
        eff_root = repo_root or eff_cwd

    existing_path = _find_existing_dataset_target(
        dataset_id_or_path, repo_root=eff_root, cfg=cfg, cwd=eff_cwd
    )
    if existing_path is None:
        raise CommandError(
            ErrorCode.NOT_FOUND,
            f"Dataset '{dataset_id_or_path}' not found in {eff_root}.",
        )

    try:
        raw_doc = json.loads(existing_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise click.UsageError(
            f"Dataset file {existing_path} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(raw_doc, dict):
        raise click.UsageError(
            f"Cannot modify legacy list-format dataset {existing_path}."
        )

    doc = dict(raw_doc)
    detected = detect_dataset_format(doc, path=existing_path)
    if detected == "adk-evalset":
        cases_key = (
            "evalCases"
            if "evalCases" in doc and "eval_cases" not in doc
            else "eval_cases"
        )
        id_keys: tuple[str, ...] = ("eval_id", "evalId")
    elif detected == "eval-rfc" and "cases" in doc and "eval_cases" not in doc:
        cases_key = "cases"
        id_keys = ("eval_case_id", "eval_id", "id")
    else:
        cases_key = "eval_cases"
        id_keys = ("eval_case_id", "eval_id", "id")

    raw_cases = doc.get(cases_key)
    if not isinstance(raw_cases, list):
        raise click.UsageError(
            f"Dataset file {existing_path} has non-list '{cases_key}' field."
        )

    remaining: list[Any] = []
    removed = False
    for item in raw_cases:
        if (
            not removed
            and isinstance(item, Mapping)
            and _nonempty_str(_get(item, *id_keys)) == target_case_id
        ):
            removed = True
            continue
        remaining.append(item)

    if not removed:
        raise CommandError(
            ErrorCode.NOT_FOUND,
            f"Case '{target_case_id}' not found in dataset '{dataset_id_or_path}'.",
        )

    doc[cases_key] = remaining
    _atomic_write_json(existing_path, doc)

    try:
        resolved = resolve_dataset_file(existing_path)
    except InvalidDatasetJsonError as exc:
        raise click.ClickException(exc.message) from exc

    return {
        "schema": EVAL_DATASET_REMOVE_CASE_SCHEMA,
        "agent": agent_name,
        "dataset": {
            "id": resolved.dataset_id,
            "name": resolved.display_name,
            "format": resolved.format,
            "path": _rel_display_path(existing_path, eff_root),
            "version": resolved.dataset_version,
            "case_count": len(remaining),
        },
        "removed_case_id": target_case_id,
        "notes": notes,
    }
