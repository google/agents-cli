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

"""Local ADK runs write agent_events rows to `<dir>/<session_id>.jsonl`.

Runs inside the agent's own env, so it imports zero `google.agents.cli` modules
(see `_bootstrap.py`). It sits in its own folder so a child can put just this
file on `sys.path`. `plugin` is the instance `ApiServer(extra_plugins=...)`,
`adk api_server --extra_plugins` and the template `agent.py` attach; when
`google-adk[bigquery-analytics]` 2.10+ is installed it subclasses
`BigQueryAgentAnalyticsPlugin`, and otherwise falls back to a core `BasePlugin`
writer so bare ADK and Harness runs still write `artifacts/agent_events/`.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

EVENTS_DIR_ENV = "ACC_AGENT_EVENTS_DIR"
FULL_PROMPTS_ENV = "BQ_ANALYTICS_FULL_PROMPTS"
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_MAX_STEM = 200
# Matches BigQueryLoggerConfig.max_content_length (500 KiB).
_MAX_CONTENT_CHARS = 500 * 1024
_TRUNCATION_SUFFIX = "...[truncated]"


def _json_default(value: Any) -> str:
    if isinstance(value, datetime.datetime):
        return value.astimezone(datetime.UTC).isoformat()
    return str(value)


def _file_stem(session_id: Any) -> str:
    """A file-safe stem; a changed or missing id gets a hash so two ids never share a file."""
    sid = str(session_id or "")
    safe = _UNSAFE.sub("_", sid)
    if safe == sid and sid and len(sid) <= _MAX_STEM:
        return sid
    digest = hashlib.sha1(sid.encode(), usedforsecurity=False).hexdigest()[:8]
    return f"{safe[:_MAX_STEM] or 'unknown'}-{digest}"


def _is_user_agent_response(row: dict[str, Any]) -> bool:
    """User-authored events echoed as AGENT_RESPONSE duplicate USER_MESSAGE_RECEIVED."""
    if row.get("event_type") != "AGENT_RESPONSE":
        return False
    attrs = row.get("attributes")
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except ValueError:
            attrs = None
    author = attrs.get("source_event_author") if isinstance(attrs, dict) else None
    return (author or row.get("agent")) == "user"


def _append_rows(directory: Path, rows: list[dict[str, Any]]) -> None:
    rows = [r for r in rows if not _is_user_agent_response(r)]
    if not rows:
        return
    # Rows hold prompts and tool results: keep them private and out of git.
    try:
        directory.mkdir(parents=True, mode=0o700)
    except FileExistsError:
        pass
    else:
        (directory / ".gitignore").write_text("*\n", encoding="utf-8")
    by_session: dict[str, list[str]] = {}
    for row in rows:
        stem = _file_stem(row.get("session_id"))
        by_session.setdefault(stem, []).append(json.dumps(row, default=_json_default))
    for stem, lines in by_session.items():
        fd = os.open(
            directory / f"{stem}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
        )
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


try:
    from google.adk.plugins.base_plugin import BasePlugin
except ImportError:
    BasePlugin = None  # type: ignore[assignment,misc]

try:
    from google.adk.plugins.bigquery_agent_analytics_plugin import (
        BatchProcessor,
        BigQueryAgentAnalyticsPlugin,
        BigQueryLoggerConfig,
    )
except ImportError:
    BigQueryAgentAnalyticsPlugin = None  # type: ignore[assignment,misc]

try:
    from opentelemetry import trace as _otel_trace
except ImportError:
    _otel_trace = None  # type: ignore[assignment]


def _otel_ids() -> tuple[str | None, str | None, str | None]:
    if _otel_trace is None:
        return None, None, None
    try:
        span = _otel_trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        if ctx is None or not getattr(ctx, "is_valid", False):
            return None, None, None
        trace_id = format(ctx.trace_id, "032x")
        span_id = format(ctx.span_id, "016x")
        parent = getattr(span, "parent", None)
        parent_span_id = (
            format(parent.span_id, "016x")
            if parent is not None and getattr(parent, "is_valid", False)
            else None
        )
        return trace_id, span_id, parent_span_id
    except Exception:
        return None, None, None


def _format_parts(content: Any) -> str:
    """Format Content parts matching BigQueryAgentAnalyticsPlugin (`text: '...' | call: ...`)."""
    parts = getattr(content, "parts", None) or ()
    pieces: list[str] = []
    for part in parts:
        text = getattr(part, "text", None)
        if text is not None:
            pieces.append(f"text: '{text}'")
            continue
        call = getattr(part, "function_call", None)
        if call is not None:
            pieces.append(f"call: {getattr(call, 'name', '')}")
            continue
        resp = getattr(part, "function_response", None)
        if resp is not None:
            pieces.append(f"resp: {getattr(resp, 'name', '')}")
            continue
        if getattr(part, "executable_code", None) is not None:
            pieces.append("Executable code ()")
            continue
        if getattr(part, "code_execution_result", None) is not None:
            pieces.append("Code execution result ()")
    return " | ".join(pieces)


def _extract_system_prompt(llm_request: Any) -> str | None:
    config = getattr(llm_request, "config", None)
    instr = getattr(config, "system_instruction", None)
    if instr is None:
        return None
    if isinstance(instr, str):
        return instr
    parts = getattr(instr, "parts", None)
    if parts is not None:
        texts = [p.text for p in parts if isinstance(getattr(p, "text", None), str)]
        return "\n".join(texts) if texts else None
    if isinstance(instr, (list, tuple)):
        chunks: list[str] = []
        for item in instr:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(getattr(item, "text", None), str):
                chunks.append(item.text)
            elif getattr(item, "parts", None):
                chunks.extend(
                    p.text
                    for p in item.parts
                    if isinstance(getattr(p, "text", None), str)
                )
        return "\n".join(chunks) if chunks else None
    return str(instr)


def _extract_tools(llm_request: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    tools_dict = getattr(llm_request, "tools_dict", None)
    if isinstance(tools_dict, dict) and tools_dict:
        for name, tool in tools_dict.items():
            if isinstance(name, str) and name:
                desc = getattr(tool, "description", None)
                out.append(
                    {"name": name, "description": desc if isinstance(desc, str) else ""}
                )
        return out
    config = getattr(llm_request, "config", None)
    for tool_spec in getattr(config, "tools", None) or ():
        for decl in getattr(tool_spec, "function_declarations", None) or ():
            name = getattr(decl, "name", None)
            if isinstance(name, str) and name:
                desc = getattr(decl, "description", None)
                out.append(
                    {"name": name, "description": desc if isinstance(desc, str) else ""}
                )
    return out


def _extract_usage(usage: Any) -> dict[str, Any] | None:
    if usage is None:
        return None
    fields = (
        "prompt_token_count",
        "candidates_token_count",
        "total_token_count",
        "cached_content_token_count",
        "thoughts_token_count",
        "tool_use_prompt_token_count",
    )
    out = {k: getattr(usage, k, None) for k in fields}
    if all(v is None for v in out.values()):
        return None
    return out


def _ctx_fields(
    ctx: Any, *, is_invocation: bool = False
) -> tuple[str | None, str | None, str | None, str | None, str | None, str | None]:
    inv_ctx = ctx if is_invocation else getattr(ctx, "_invocation_context", None)
    session = getattr(ctx, "session", None) or getattr(inv_ctx, "session", None)
    session_id = getattr(session, "id", None)
    user_id = getattr(ctx, "user_id", None) or getattr(session, "user_id", None)
    invocation_id = getattr(ctx, "invocation_id", None) or getattr(
        inv_ctx, "invocation_id", None
    )
    agent_name = None if is_invocation else getattr(ctx, "agent_name", None)
    app_name = getattr(inv_ctx, "app_name", None)
    root_agent_name = getattr(getattr(inv_ctx, "agent", None), "name", None)
    return session_id, user_id, invocation_id, agent_name, app_name, root_agent_name


def _serialize_content(content: Any, limit: int) -> tuple[str, bool]:
    """Serialize `content` cleanly within `limit`, preserving dict shape when truncated."""
    if isinstance(content, str):
        if len(content) <= limit:
            return content, False
        return content[:limit] + _TRUNCATION_SUFFIX, True
    raw = json.dumps(content, default=_json_default)
    if len(raw) <= limit:
        return raw, False
    if not isinstance(content, dict):
        fallback: dict[str, Any] = {
            "text_summary": raw[: max(32, limit - 128)] + _TRUNCATION_SUFFIX
        }
        return json.dumps(fallback, default=_json_default), True
    # Preserve small metadata keys (e.g. `tool`) while trimming large payload fields.
    budget = max(64, limit - 256)
    trimmed: dict[str, Any] = {}
    for key, value in content.items():
        if isinstance(value, str):
            trimmed[key] = (
                value[:budget] + _TRUNCATION_SUFFIX if len(value) > budget else value
            )
            continue
        encoded = json.dumps(value, default=_json_default)
        if len(encoded) > budget:
            trimmed[key] = encoded[:budget] + _TRUNCATION_SUFFIX
        else:
            trimmed[key] = value
    compact = json.dumps(trimmed, default=_json_default)
    if len(compact) <= limit:
        return compact, True
    fallback = {}
    if isinstance(content.get("tool"), str):
        fallback["tool"] = content["tool"]
    fallback["text_summary"] = raw[: max(32, limit - 128)] + _TRUNCATION_SUFFIX
    return json.dumps(fallback, default=_json_default), True


def _event_adk_attrs(event: Any) -> dict[str, Any]:
    """Extract canonical `attributes.adk` metadata (node, route, source_event_id) from an ADK event."""
    adk: dict[str, Any] = {}
    event_id = getattr(event, "id", None)
    if isinstance(event_id, str) and event_id:
        adk["source_event_id"] = event_id
    node_info = getattr(event, "node_info", None)
    path = getattr(node_info, "path", None) if node_info is not None else None
    if isinstance(path, str) and path:
        adk["node"] = {
            "path": path,
            "run_id": getattr(node_info, "run_id", None),
            "parent_run_id": getattr(node_info, "parent_run_id", None),
        }
    actions = getattr(event, "actions", None)
    route = getattr(actions, "route", None) if actions is not None else None
    if route is not None:
        adk["route"] = route
    return adk


def _tool_pending_key(
    inv_id: str | None, tool_name: str, tool_context: Any
) -> tuple[str | None, str]:
    fcid = getattr(tool_context, "function_call_id", None)
    if isinstance(fcid, str) and fcid:
        return (inv_id, f"fcid:{fcid}")
    return (inv_id, f"name:{tool_name}")


if BasePlugin is not None:

    class BasicLocalAgentEventsPlugin(BasePlugin):  # type: ignore[misc]
        """Core ADK BasePlugin writer used when `google-adk[bigquery-analytics]` is absent."""

        def __init__(self, directory: str | Path) -> None:
            super().__init__(name="local_agent_events")
            self._directory = Path(directory)
            self._lock = threading.Lock()
            self._agent_spans: dict[tuple[str | None, str | None], str] = {}
            self._llm_pending: dict[
                tuple[str | None, str | None], list[tuple[str, str | None, float]]
            ] = {}
            self._tool_pending: dict[
                tuple[str | None, str], list[tuple[str, str | None, float]]
            ] = {}

        async def shutdown(self) -> None:
            pass

        def _emit(
            self,
            *,
            event_type: str,
            session_id: str | None,
            invocation_id: str | None,
            user_id: str | None,
            agent: str | None,
            app_name: str | None,
            root_agent_name: str | None,
            content: Any = None,
            content_parts: list[dict[str, Any]] | None = None,
            attributes: dict[str, Any] | None = None,
            latency_ms: dict[str, int] | None = None,
            status: str = "OK",
            error_message: str | None = None,
            trace_id: str | None = None,
            span_id: str | None = None,
            parent_span_id: str | None = None,
        ) -> None:
            if not session_id:
                return
            try:
                attrs: dict[str, Any] = {
                    "adk": {"schema_version": "1", "app_name": app_name},
                    "root_agent_name": root_agent_name,
                }
                if attributes:
                    for key, value in attributes.items():
                        if key == "adk" and isinstance(value, dict):
                            attrs["adk"].update(value)
                        else:
                            attrs[key] = value
                is_truncated = False
                serialized_content: str | None = None
                if content is not None:
                    serialized_content, is_truncated = _serialize_content(
                        content, _MAX_CONTENT_CHARS
                    )
                safe_parts: list[dict[str, Any]] = []
                for part in content_parts or ():
                    text = part.get("text")
                    if isinstance(text, str) and len(text) > _MAX_CONTENT_CHARS:
                        is_truncated = True
                        part = {
                            **part,
                            "text": text[:_MAX_CONTENT_CHARS] + _TRUNCATION_SUFFIX,
                        }
                    safe_parts.append(part)
                row: dict[str, Any] = {
                    "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
                    "event_id": uuid.uuid4().hex,
                    "event_type": event_type,
                    "agent": agent,
                    "session_id": session_id,
                    "invocation_id": invocation_id,
                    "user_id": user_id,
                    "trace_id": trace_id,
                    "span_id": span_id,
                    "parent_span_id": parent_span_id,
                    "content": serialized_content,
                    "content_parts": safe_parts,
                    "attributes": json.dumps(attrs, default=_json_default),
                    "latency_ms": (
                        json.dumps(latency_ms, default=_json_default)
                        if latency_ms is not None
                        else None
                    ),
                    "status": status,
                    "error_message": error_message,
                    "is_truncated": is_truncated,
                }
                _append_rows(self._directory, [row])
            except Exception:
                logger.warning(
                    "agent_events not written to %s", self._directory, exc_info=True
                )

        def _clear_invocation(self, invocation_id: str | None) -> None:
            with self._lock:
                for store in (self._llm_pending, self._tool_pending, self._agent_spans):
                    for key in [k for k in store if k[0] == invocation_id]:
                        store.pop(key, None)

        async def on_user_message_callback(
            self, *, invocation_context: Any, user_message: Any
        ) -> Any:
            session_id, user_id, inv_id, _, app_name, root_name = _ctx_fields(
                invocation_context, is_invocation=True
            )
            trace_id, span_id, parent_span_id = _otel_ids()
            parts = getattr(user_message, "parts", None) or ()
            content_parts = [
                {
                    "mime_type": "text/plain",
                    "uri": None,
                    "object_ref": None,
                    "text": p.text,
                    "part_index": i,
                    "part_attributes": "{}",
                    "storage_mode": "INLINE",
                }
                for i, p in enumerate(parts)
                if isinstance(getattr(p, "text", None), str)
            ]
            text_summary = "\n".join(str(p["text"]) for p in content_parts)
            self._emit(
                event_type="USER_MESSAGE_RECEIVED",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=root_name,
                app_name=app_name,
                root_agent_name=root_name,
                content={"text_summary": text_summary},
                content_parts=content_parts,
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            return None

        async def before_run_callback(self, *, invocation_context: Any) -> Any:
            session_id, user_id, inv_id, _, app_name, root_name = _ctx_fields(
                invocation_context, is_invocation=True
            )
            trace_id, span_id, parent_span_id = _otel_ids()
            self._emit(
                event_type="INVOCATION_STARTING",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=root_name,
                app_name=app_name,
                root_agent_name=root_name,
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            return None

        async def after_run_callback(self, *, invocation_context: Any) -> Any:
            session_id, user_id, inv_id, _, app_name, root_name = _ctx_fields(
                invocation_context, is_invocation=True
            )
            trace_id, span_id, parent_span_id = _otel_ids()
            self._emit(
                event_type="INVOCATION_COMPLETED",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=root_name,
                app_name=app_name,
                root_agent_name=root_name,
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            self._clear_invocation(inv_id)
            return None

        async def on_run_error_callback(
            self, *, invocation_context: Any, error: Exception
        ) -> Any:
            session_id, user_id, inv_id, _, app_name, root_name = _ctx_fields(
                invocation_context, is_invocation=True
            )
            trace_id, span_id, parent_span_id = _otel_ids()
            self._emit(
                event_type="INVOCATION_ERROR",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=root_name,
                app_name=app_name,
                root_agent_name=root_name,
                status="ERROR",
                error_message=str(error),
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            self._clear_invocation(inv_id)
            return None

        async def before_agent_callback(
            self, *, agent: Any, callback_context: Any
        ) -> Any:
            del agent
            _, _, inv_id, agent_name, _, _ = _ctx_fields(callback_context)
            _, otel_span, _ = _otel_ids()
            if otel_span is not None:
                with self._lock:
                    self._agent_spans[inv_id, agent_name] = otel_span
            return None

        async def before_model_callback(
            self, *, callback_context: Any, llm_request: Any
        ) -> Any:
            session_id, user_id, inv_id, agent, app_name, root_name = _ctx_fields(
                callback_context
            )
            trace_id, otel_span, otel_parent = _otel_ids()
            with self._lock:
                agent_span = self._agent_spans.get((inv_id, agent))
                if (
                    otel_span is not None
                    and agent_span is not None
                    and otel_span != agent_span
                ):
                    # Dedicated call_llm OTel span (ADK 2.10/2.11): parent is invoke_agent.
                    span_id = otel_span
                    parent_span_id = otel_parent
                else:
                    # ADK 2.14 / Harness run before_model inside invoke_agent, or no TracerProvider.
                    span_id = uuid.uuid4().hex[:16]
                    parent_span_id = agent_span or otel_span or otel_parent
                    if agent_span is None and parent_span_id is not None:
                        self._agent_spans[inv_id, agent] = parent_span_id
                self._llm_pending.setdefault((inv_id, agent), []).append(
                    (span_id, parent_span_id, time.monotonic())
                )
            content: dict[str, Any] = {}
            system_prompt = _extract_system_prompt(llm_request)
            if system_prompt is not None:
                content["system_prompt"] = system_prompt
            attrs: dict[str, Any] = {}
            model = getattr(llm_request, "model", None)
            if isinstance(model, str) and model:
                attrs["model"] = model
            tools = _extract_tools(llm_request)
            if tools:
                attrs["tools"] = tools
            self._emit(
                event_type="LLM_REQUEST",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=agent,
                app_name=app_name,
                root_agent_name=root_name,
                content=content,
                attributes=attrs,
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            return None

        async def after_model_callback(
            self, *, callback_context: Any, llm_response: Any
        ) -> Any:
            if getattr(llm_response, "partial", False):
                return None
            session_id, user_id, inv_id, agent, app_name, root_name = _ctx_fields(
                callback_context
            )
            trace_id, otel_span, otel_parent = _otel_ids()
            with self._lock:
                pending = self._llm_pending.get((inv_id, agent))
                span_id, parent_span_id, started = (
                    pending.pop() if pending else (otel_span, otel_parent, None)
                )
            latency_ms = (
                {"total_ms": max(0, int((time.monotonic() - started) * 1000))}
                if started is not None
                else None
            )
            usage = _extract_usage(getattr(llm_response, "usage_metadata", None))
            cached = (usage or {}).get("cached_content_token_count") or 0
            attrs: dict[str, Any] = {
                "cache_type": "hit" if cached > 0 else "none",
            }
            finish_reason = getattr(llm_response, "finish_reason", None)
            if finish_reason is not None:
                attrs["finish_reason"] = str(finish_reason)
            model_version = getattr(llm_response, "model_version", None)
            if isinstance(model_version, str) and model_version:
                attrs["model_version"] = model_version
            content: dict[str, Any] = {
                "response": _format_parts(getattr(llm_response, "content", None))
            }
            if usage is not None:
                attrs["usage_metadata"] = usage
                content["usage"] = {
                    "prompt": usage.get("prompt_token_count"),
                    "completion": usage.get("candidates_token_count"),
                    "total": usage.get("total_token_count"),
                }
            err_msg = getattr(llm_response, "error_message", None)
            self._emit(
                event_type="LLM_RESPONSE",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=agent,
                app_name=app_name,
                root_agent_name=root_name,
                content=content,
                attributes=attrs,
                latency_ms=latency_ms,
                status="ERROR" if err_msg else "OK",
                error_message=str(err_msg) if err_msg else None,
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            return None

        async def on_model_error_callback(
            self, *, callback_context: Any, llm_request: Any, error: Exception
        ) -> Any:
            del llm_request
            session_id, user_id, inv_id, agent, app_name, root_name = _ctx_fields(
                callback_context
            )
            trace_id, otel_span, otel_parent = _otel_ids()
            with self._lock:
                pending = self._llm_pending.get((inv_id, agent))
                span_id, parent_span_id, started = (
                    pending.pop() if pending else (otel_span, otel_parent, None)
                )
            latency_ms = (
                {"total_ms": max(0, int((time.monotonic() - started) * 1000))}
                if started is not None
                else None
            )
            self._emit(
                event_type="LLM_ERROR",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=agent,
                app_name=app_name,
                root_agent_name=root_name,
                latency_ms=latency_ms,
                status="ERROR",
                error_message=str(error),
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            return None

        async def before_tool_callback(
            self, *, tool: Any, tool_args: dict[str, Any], tool_context: Any
        ) -> Any:
            session_id, user_id, inv_id, agent, app_name, root_name = _ctx_fields(
                tool_context
            )
            tool_name = str(getattr(tool, "name", tool))
            trace_id, otel_span, otel_parent = _otel_ids()
            tool_key = _tool_pending_key(inv_id, tool_name, tool_context)
            with self._lock:
                agent_span = self._agent_spans.get((inv_id, agent))
                if otel_span is not None and otel_span != agent_span:
                    # Dedicated execute_tool OTel span (ADK LlmAgent): keep its span id for AgentTool linking.
                    span_id = otel_span
                    parent_span_id = otel_parent
                else:
                    # Harness runs before_tool inside invoke_agent, or no TracerProvider is active.
                    span_id = uuid.uuid4().hex[:16]
                    parent_span_id = agent_span or otel_span or otel_parent
                self._tool_pending.setdefault(tool_key, []).append(
                    (span_id, parent_span_id, time.monotonic())
                )
            self._emit(
                event_type="TOOL_STARTING",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=agent,
                app_name=app_name,
                root_agent_name=root_name,
                content={
                    "tool": tool_name,
                    "args": tool_args if isinstance(tool_args, dict) else {},
                },
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            return None

        async def after_tool_callback(
            self,
            *,
            tool: Any,
            tool_args: dict[str, Any],
            tool_context: Any,
            result: Any,
        ) -> Any:
            del tool_args
            session_id, user_id, inv_id, agent, app_name, root_name = _ctx_fields(
                tool_context
            )
            tool_name = str(getattr(tool, "name", tool))
            trace_id, otel_span, otel_parent = _otel_ids()
            tool_key = _tool_pending_key(inv_id, tool_name, tool_context)
            with self._lock:
                pending = self._tool_pending.get(tool_key)
                span_id, parent_span_id, started = (
                    pending.pop(0) if pending else (otel_span, otel_parent, None)
                )
            latency_ms = (
                {"total_ms": max(0, int((time.monotonic() - started) * 1000))}
                if started is not None
                else None
            )
            self._emit(
                event_type="TOOL_COMPLETED",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=agent,
                app_name=app_name,
                root_agent_name=root_name,
                content={"tool": tool_name, "result": result},
                latency_ms=latency_ms,
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            return None

        async def on_tool_error_callback(
            self,
            *,
            tool: Any,
            tool_args: dict[str, Any],
            tool_context: Any,
            error: Exception,
        ) -> Any:
            session_id, user_id, inv_id, agent, app_name, root_name = _ctx_fields(
                tool_context
            )
            tool_name = str(getattr(tool, "name", tool))
            trace_id, otel_span, otel_parent = _otel_ids()
            tool_key = _tool_pending_key(inv_id, tool_name, tool_context)
            with self._lock:
                pending = self._tool_pending.get(tool_key)
                span_id, parent_span_id, started = (
                    pending.pop(0) if pending else (otel_span, otel_parent, None)
                )
            latency_ms = (
                {"total_ms": max(0, int((time.monotonic() - started) * 1000))}
                if started is not None
                else None
            )
            self._emit(
                event_type="TOOL_ERROR",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=agent,
                app_name=app_name,
                root_agent_name=root_name,
                content={
                    "tool": tool_name,
                    "args": tool_args if isinstance(tool_args, dict) else {},
                },
                latency_ms=latency_ms,
                status="ERROR",
                error_message=str(error),
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            return None

        async def on_event_callback(self, *, invocation_context: Any, event: Any) -> Any:
            session_id, user_id, inv_id, _, app_name, root_name = _ctx_fields(
                invocation_context, is_invocation=True
            )
            trace_id, span_id, parent_span_id = _otel_ids()
            author = getattr(event, "author", None)
            adk_attrs = _event_adk_attrs(event)
            base_attrs: dict[str, Any] | None = {"adk": adk_attrs} if adk_attrs else None
            actions = getattr(event, "actions", None)
            transfer = getattr(actions, "transfer_to_agent", None)
            if isinstance(transfer, str) and transfer:
                self._emit(
                    event_type="AGENT_TRANSFER",
                    session_id=session_id,
                    invocation_id=inv_id,
                    user_id=user_id,
                    agent=author,
                    app_name=app_name,
                    root_agent_name=root_name,
                    content={"from_agent": author, "to_agent": transfer},
                    attributes=base_attrs,
                    trace_id=trace_id,
                    span_id=span_id,
                    parent_span_id=parent_span_id,
                )
            content_obj = getattr(event, "content", None)
            node_info = getattr(event, "node_info", None)
            node_path = getattr(node_info, "path", "") if node_info is not None else ""
            output = getattr(event, "output", None)
            route = adk_attrs.get("route")
            if (
                isinstance(node_path, str)
                and node_path
                and getattr(event, "partial", None) is not True
                and (
                    (
                        output is not None
                        and getattr(node_info, "message_as_output", None) is not True
                    )
                    or (route is not None and content_obj is None)
                )
            ):
                self._emit(
                    event_type="NODE_OUTPUT",
                    session_id=session_id,
                    invocation_id=inv_id,
                    user_id=user_id,
                    agent=author,
                    app_name=app_name,
                    root_agent_name=root_name,
                    content=output,
                    attributes=base_attrs,
                    trace_id=trace_id,
                    span_id=span_id,
                    parent_span_id=parent_span_id,
                )
            is_final = getattr(event, "is_final_response", None)
            if (
                callable(is_final)
                and is_final()
                and content_obj is not None
                and author != "user"
            ):
                resp_attrs: dict[str, Any] = {"source_event_author": author}
                if adk_attrs:
                    resp_attrs["adk"] = adk_attrs
                self._emit(
                    event_type="AGENT_RESPONSE",
                    session_id=session_id,
                    invocation_id=inv_id,
                    user_id=user_id,
                    agent=author,
                    app_name=app_name,
                    root_agent_name=root_name,
                    content={"response": _format_parts(content_obj)},
                    attributes=resp_attrs,
                    trace_id=trace_id,
                    span_id=span_id,
                    parent_span_id=parent_span_id,
                )
            return None

        async def on_agent_error_callback(
            self, *, agent: Any, callback_context: Any, error: Exception
        ) -> Any:
            session_id, user_id, inv_id, ctx_agent, app_name, root_name = _ctx_fields(
                callback_context
            )
            trace_id, span_id, parent_span_id = _otel_ids()
            self._emit(
                event_type="AGENT_ERROR",
                session_id=session_id,
                invocation_id=inv_id,
                user_id=user_id,
                agent=getattr(agent, "name", None) or ctx_agent,
                app_name=app_name,
                root_agent_name=root_name,
                status="ERROR",
                error_message=str(error),
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
            )
            return None


def _supported() -> bool:
    """Whether the plugin has the private hooks the subclass overrides or calls."""
    return BigQueryAgentAnalyticsPlugin is not None and all(
        hasattr(owner, name)
        for owner, name in (
            (BigQueryAgentAnalyticsPlugin, "_build_loop_state"),
            (BatchProcessor, "_prepare_arrow_batch"),
        )
    )


if BigQueryAgentAnalyticsPlugin is not None:
    import google.auth.credentials

    class _NoClient:
        def close(self) -> None:
            pass

    def _strip_prompt_history(content: Any, event_type: str) -> Any:
        """Keep only inputs after the last model turn on LLM_REQUEST so storage grows linearly."""
        from google.adk.models.llm_request import LlmRequest
        from google.genai import types

        if event_type == "LLM_REQUEST" and type(content) is LlmRequest:
            contents = content.contents or []
            cut = next(
                (
                    i + 1
                    for i in range(len(contents) - 1, -1, -1)
                    if getattr(contents[i], "role", None) == "model"
                ),
                0,
            )
            return (
                content.model_copy(update={"contents": contents[cut:]})
                if cut
                else content
            )
        if (
            content is None
            or isinstance(content, (str, dict, list))
            or type(content) in (types.Content, types.Part, LlmRequest)
        ):
            return content
        return str(content)

    class LocalAgentEventsPlugin(BigQueryAgentAnalyticsPlugin):  # type: ignore[misc]
        """The BigQuery plugin with its write step swapped for a JSONL append."""

        def __init__(self, directory: str | Path) -> None:
            full_prompts = os.environ.get(FULL_PROMPTS_ENV, "").strip().lower() in (
                "1",
                "true",
                "yes",
            )
            super().__init__(
                "local",
                "local",
                "agent_events",
                config=BigQueryLoggerConfig(
                    content_formatter=None if full_prompts else _strip_prompt_history,
                ),
                credentials=google.auth.credentials.AnonymousCredentials(),
            )
            # The constructor ignores `name`; a distinct one cannot clash with a BigQuery plugin in the app.
            self.name = "local_agent_events"
            self._directory = Path(directory)
            # Pre-set so _lazy_setup skips the BigQuery client and table check.
            self.client = _NoClient()
            self._schema_ready = True

        async def _build_loop_state(self, *args: Any, **kwargs: Any) -> Any:
            # Override over patching module names: it touches only the instance, and
            # the upstream builder (atexit drain, shutdown races) stays untouched.
            state = await super()._build_loop_state(*args, **kwargs)
            processor = state.batch_processor

            async def write(rows: list[dict[str, Any]]) -> None:  # noqa: RUF029
                # Catch here: an error that escapes makes ADK sleep and retry, stalling each turn.
                try:
                    # Arrow prep gives the row as BigQuery stores it (JSON columns as strings).
                    _append_rows(
                        self._directory, processor._prepare_arrow_batch(rows).to_pylist()
                    )
                except Exception:
                    logger.warning(
                        "agent_events not written to %s", self._directory, exc_info=True
                    )

            processor._write_rows_with_retry = write
            return state


def _make_plugin() -> Any:
    if BasePlugin is None:
        return None  # no ADK here (the file is only imported for its helpers)

    directory = os.environ.get(EVENTS_DIR_ENV)
    if directory == "":
        return BasePlugin(
            name="local_agent_events"
        )  # an empty value turns local agent_events off
    target = directory or Path.cwd() / "artifacts" / "agent_events"
    if _supported():
        return LocalAgentEventsPlugin(target)
    return BasicLocalAgentEventsPlugin(target)


plugin = _make_plugin()
