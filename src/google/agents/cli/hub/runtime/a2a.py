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

"""Translate ADK HTTP runtime routes onto A2A for local and deployed agents.

Agent Command Center's Playground speaks ADK (`GET /list-apps`,
`/apps/{app}/users/{user}/sessions`, `POST /run_sse`). For any runtime serving
A2A without native ADK routes, both the local proxy and the remote proxy
delegate those routes here. Sessions map onto A2A `context_id`s; when a local
`A2ASessionStore` is attached, session create/list/get/patch/delete and reload
history work in-process alongside streamed A2A turns.
"""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from typing import Any
from urllib.parse import parse_qs

import httpx
from a2a.types import Part

from google.agents.cli._adk_client import iter_async
from google.agents.cli._agent_transport import (
    AgentCardNotFoundError,
    a2a_card_bases,
    a2a_events_as_adk,
    find_a2a_base,
    stream_a2a,
)
from google.agents.cli._modes import MODE_A2A, MODE_ADK
from google.agents.cli.hub.api import ApiResponse, error_response, stream_response
from google.agents.cli.hub.runner import ParamError, id_param, name_param

logger = logging.getLogger(__name__)

_SSE = "text/event-stream; charset=utf-8"
_MAX_LOCAL_SESSIONS = 256
_MAX_SESSION_EVENTS = 200
_CARD_SUFFIXES = ("/.well-known/agent-card.json", "/.well-known/agent.json")

_SessionKey = tuple[str, str, str, str]


def parse_run_payload(body: bytes) -> dict[str, Any]:
    """Decode and validate a `POST /run_sse` JSON object body."""
    if not body.strip():
        raise ParamError("POST /run_sse requires a JSON object body.")
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        raise ParamError("POST /run_sse body must be valid JSON.") from exc
    if not isinstance(parsed, dict):
        raise ParamError("POST /run_sse body must be a JSON object.")
    return parsed


def extract_prompt(new_message: Any) -> str:
    """Extract concatenated non-empty user text parts from an ADK message payload."""
    text = ""
    if isinstance(new_message, str):
        text = new_message.strip()
    elif isinstance(new_message, Mapping):
        parts = new_message.get("parts")
        if isinstance(parts, list):
            chunks = [
                part["text"]
                for part in parts
                if isinstance(part, Mapping) and isinstance(part.get("text"), str)
            ]
            text = "\n".join(c for c in chunks if c).strip()
    if not text:
        raise ParamError("newMessage must include at least one non-empty text part.")
    if "\x00" in text:
        raise ParamError("newMessage must not contain null bytes.")
    return text


def is_a2a_only_protocols(protocols: Collection[str]) -> bool:
    """True when an agent advertises A2A without ADK routes."""
    return MODE_A2A in protocols and MODE_ADK not in protocols


def choose_chat_protocol(protocols: Collection[str], raw_query: str) -> str:
    """Select `adk` or `a2a` from `?protocol=` or fallback protocol capabilities."""
    values = parse_qs(raw_query).get("protocol")
    if values:
        if values[0] not in (MODE_ADK, MODE_A2A):
            raise ParamError(f"'protocol' must be {MODE_ADK} or {MODE_A2A}.")
        return values[0]
    if is_a2a_only_protocols(protocols):
        return MODE_A2A
    return MODE_ADK


def protocols_from_openapi(openapi: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Infer served `(adk, a2a)` protocols from a runtime's `/openapi.json` paths."""
    if not isinstance(openapi, Mapping):
        return ()
    paths = openapi.get("paths")
    if not isinstance(paths, Mapping):
        return ()
    path_keys = [p for p in paths if isinstance(p, str)]
    has_adk = any(
        p in ("/run_sse", "/list-apps") or p.startswith("/apps/") for p in path_keys
    )
    has_a2a = any(
        p == "/a2a"
        or p.startswith("/a2a/")
        or any(p == suffix or p.endswith(suffix) for suffix in _CARD_SUFFIXES)
        for p in path_keys
    )
    detected: list[str] = []
    if has_adk:
        detected.append(MODE_ADK)
    if has_a2a:
        detected.append(MODE_A2A)
    return tuple(detected)


def a2a_openapi_spec(app_name: str, *, local_sessions: bool = False) -> dict[str, Any]:
    """Return the synthetic ADK OpenAPI spec exposed for A2A runtimes."""
    paths: dict[str, Any] = {
        "/list-apps": {"get": {}},
        "/version": {"get": {}},
        "/apps/{app}/users/{user}/sessions": (
            {"get": {}, "post": {}} if local_sessions else {"post": {}}
        ),
        "/run_sse": {"post": {}},
    }
    if local_sessions:
        paths["/apps/{app}/users/{user}/sessions/{session_id}"] = {
            "get": {},
            "patch": {},
            "delete": {},
        }
        paths["/apps/{app}/users/{user}/sessions/{session_id}/artifacts"] = {"get": {}}
    return {
        "openapi": "3.1.0",
        "info": {"title": app_name, "version": "a2a"},
        "paths": paths,
    }


def _session_dict(
    session_id: str,
    app: str,
    user: str,
    *,
    events: Sequence[dict[str, Any]] = (),
    state: Mapping[str, Any] | None = None,
    last_update_time: float | None = None,
) -> dict[str, Any]:
    return {
        "id": session_id,
        "appName": app,
        "userId": user,
        "events": copy.deepcopy(list(events)),
        "state": copy.deepcopy(dict(state or {})),
        "lastUpdateTime": (
            time.time() if last_update_time is None else float(last_update_time)
        ),
    }


class A2ASessionStore:
    """Thread-safe bounded in-memory session history for local A2A runtimes."""

    def __init__(
        self,
        *,
        max_sessions: int = _MAX_LOCAL_SESSIONS,
        max_events_per_session: int = _MAX_SESSION_EVENTS,
    ) -> None:
        self._max_sessions = max(1, max_sessions)
        self._max_events = max(1, max_events_per_session)
        self._lock = threading.Lock()
        self._sessions: OrderedDict[_SessionKey, dict[str, Any]] = OrderedDict()

    def create(
        self,
        scope: str,
        app: str,
        user: str,
        *,
        session_id: str | None = None,
        events: Sequence[dict[str, Any]] = (),
        state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = session_id or str(uuid.uuid4())
        key: _SessionKey = (scope, app, user, sid)
        with self._lock:
            existing = self._sessions.get(key)
            if existing is not None and session_id is not None:
                self._sessions.move_to_end(key)
                return copy.deepcopy(existing)
            record = _session_dict(
                sid,
                app,
                user,
                events=events[-self._max_events :],
                state=state,
            )
            self._sessions[key] = record
            self._sessions.move_to_end(key)
            self._evict_locked()
            return copy.deepcopy(record)

    def get(
        self, scope: str, app: str, user: str, session_id: str
    ) -> dict[str, Any] | None:
        key: _SessionKey = (scope, app, user, session_id)
        with self._lock:
            record = self._sessions.get(key)
            if record is None:
                return None
            return copy.deepcopy(record)

    def list_sessions(self, scope: str, app: str, user: str) -> list[dict[str, Any]]:
        prefix = (scope, app, user)
        with self._lock:
            matches = [
                copy.deepcopy(record)
                for key, record in self._sessions.items()
                if key[:3] == prefix
            ]
        matches.sort(
            key=lambda item: float(item.get("lastUpdateTime", 0.0)), reverse=True
        )
        return matches

    def patch(
        self,
        scope: str,
        app: str,
        user: str,
        session_id: str,
        state_delta: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        key: _SessionKey = (scope, app, user, session_id)
        with self._lock:
            record = self._sessions.get(key)
            if record is None:
                return None
            if isinstance(state_delta, Mapping):
                state = record.setdefault("state", {})
                if isinstance(state, dict):
                    state.update(copy.deepcopy(dict(state_delta)))
            record["lastUpdateTime"] = time.time()
            self._sessions.move_to_end(key)
            return copy.deepcopy(record)

    def delete(self, scope: str, app: str, user: str, session_id: str) -> bool:
        key: _SessionKey = (scope, app, user, session_id)
        with self._lock:
            return self._sessions.pop(key, None) is not None

    def append_events(
        self,
        scope: str,
        app: str,
        user: str,
        session_id: str,
        new_events: Sequence[Mapping[str, Any]],
    ) -> None:
        if not new_events:
            return
        key: _SessionKey = (scope, app, user, session_id)
        with self._lock:
            record = self._sessions.get(key)
            if record is None:
                record = _session_dict(session_id, app, user)
                self._sessions[key] = record
            events = record.setdefault("events", [])
            events.extend(copy.deepcopy(dict(ev)) for ev in new_events)
            if len(events) > self._max_events:
                del events[: len(events) - self._max_events]
            record["lastUpdateTime"] = time.time()
            self._sessions.move_to_end(key)
            self._evict_locked()

    def _evict_locked(self) -> None:
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)


def handle_a2a_runtime_request(
    *,
    agent: str,
    env: str,
    app_name: str,
    base_url: str,
    headers: Mapping[str, str],
    method: str,
    segments: Sequence[str],
    body: bytes,
    user_id: str,
    scope_context: bool,
    refused_instance: Callable[[], ApiResponse] | None,
    session_store: A2ASessionStore | None = None,
    session_scope: str = "",
) -> ApiResponse | None:
    """Answer an ADK route for an A2A agent, or None to forward the path as is."""
    norm = list(segments)
    while len(norm) > 1 and norm[-1] == "":
        norm.pop()
    route = (method, tuple(norm))
    if route == ("GET", ("list-apps",)):
        return ApiResponse(200, [app_name])
    if route == ("GET", ("version",)):
        return ApiResponse(200, {"version": "a2a"})
    if route == ("GET", ("openapi.json",)):
        return ApiResponse(
            200,
            a2a_openapi_spec(app_name, local_sessions=session_store is not None),
        )
    if route == ("POST", ("run_sse",)):
        return _run_sse(
            agent=agent,
            env=env,
            app_name=app_name,
            base_url=base_url,
            headers=headers,
            body=body,
            default_user=user_id,
            context_owner=user_id if scope_context else None,
            refused_instance=refused_instance,
            session_store=session_store,
            session_scope=session_scope,
        )
    if len(norm) >= 5 and norm[0] == "apps" and norm[2] == "users":
        if norm[4] == "sessions":
            return _session_route(
                method,
                norm,
                body=body,
                session_store=session_store,
                session_scope=session_scope,
            )
    return None


def _parse_optional_json_object(body: bytes) -> Mapping[str, Any]:
    if not body or not body.strip():
        return {}
    try:
        parsed = json.loads(body)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def _session_route(
    method: str,
    segments: Sequence[str],
    *,
    body: bytes,
    session_store: A2ASessionStore | None,
    session_scope: str,
) -> ApiResponse:
    app = name_param(segments[1], "app")
    user = name_param(segments[3], "user")
    if method == "POST" and len(segments) in (5, 6):
        session_id = (
            id_param(segments[5], "session_id")
            if len(segments) == 6
            else str(uuid.uuid4())
        )
        if session_store is None:
            return ApiResponse(200, _session_dict(session_id, app, user))
        payload = _parse_optional_json_object(body)
        raw_events = payload.get("events")
        events = (
            [ev for ev in raw_events if isinstance(ev, Mapping)]
            if isinstance(raw_events, list)
            else ()
        )
        raw_state = payload.get("state")
        state = raw_state if isinstance(raw_state, Mapping) else None
        created = session_store.create(
            session_scope,
            app,
            user,
            session_id=session_id,
            events=[dict(ev) for ev in events],
            state=state,
        )
        return ApiResponse(200, created)

    if session_store is None:
        return error_response(
            404,
            "not_found",
            "Session store reads and mutations are not served for deployed agents; read history via /traces.",
        )

    if method == "GET" and len(segments) == 5:
        return ApiResponse(200, session_store.list_sessions(session_scope, app, user))

    if method == "GET" and len(segments) == 7 and segments[6] == "artifacts":
        id_param(segments[5], "session_id")
        return ApiResponse(200, [])

    if len(segments) == 6:
        session_id = id_param(segments[5], "session_id")
        if method == "GET":
            found = session_store.get(session_scope, app, user, session_id)
            if found is None:
                return error_response(
                    404, "not_found", f"Session '{session_id}' was not found."
                )
            return ApiResponse(200, found)
        if method == "PATCH":
            payload = _parse_optional_json_object(body)
            state_delta = payload.get("stateDelta")
            if not isinstance(state_delta, Mapping):
                state_delta = payload.get("state_delta")
            updated = session_store.patch(
                session_scope,
                app,
                user,
                session_id,
                state_delta if isinstance(state_delta, Mapping) else None,
            )
            if updated is None:
                return error_response(
                    404, "not_found", f"Session '{session_id}' was not found."
                )
            return ApiResponse(200, updated)
        if method == "DELETE":
            if not session_store.delete(session_scope, app, user, session_id):
                return error_response(
                    404, "not_found", f"Session '{session_id}' was not found."
                )
            return ApiResponse(200, {})

    return error_response(
        404,
        "not_found",
        f"Unsupported session route: {method} /{'/'.join(segments)}.",
    )


def _run_sse(
    *,
    agent: str,
    env: str,
    app_name: str,
    base_url: str,
    headers: Mapping[str, str],
    body: bytes,
    default_user: str,
    context_owner: str | None,
    refused_instance: Callable[[], ApiResponse] | None,
    session_store: A2ASessionStore | None,
    session_scope: str,
) -> ApiResponse:
    payload = parse_run_payload(body)
    raw_app = payload.get("appName")
    app = (
        name_param(raw_app, "appName")
        if isinstance(raw_app, str) and raw_app
        else app_name
    )
    raw_user = payload.get("userId")
    req_user = (
        name_param(raw_user, "userId")
        if isinstance(raw_user, str) and raw_user
        else default_user
    )
    raw_sid = payload.get("sessionId")
    session_id = (
        id_param(raw_sid, "sessionId") if isinstance(raw_sid, str) and raw_sid else None
    )
    prompt = extract_prompt(payload.get("newMessage"))
    context_id = session_id
    if session_id and context_owner:
        context_id = f"{context_owner}-{session_id}"
    try:
        a2a_base = find_a2a_base(a2a_card_bases(base_url, app), headers)
    except AgentCardNotFoundError as exc:
        refused = [s for _, s, _ in exc.failures if s in (401, 403)]
        if refused and refused_instance is not None:
            return refused_instance()
        if refused:
            return error_response(
                refused[0],
                "permission_denied",
                f"{agent} ({env}) refused the signed-in user's call to its A2A card "
                f"(HTTP {refused[0]}).",
            )
        tried = ", ".join(f"HTTP {status} from {url}" for url, status, _ in exc.failures)
        return error_response(
            502,
            "command_failed",
            f"{agent} ({env}) serves no A2A agent card: {tried}.",
        )
    except httpx.HTTPError as exc:
        target_desc = (
            f"local runtime for {agent}"
            if env == "local"
            else f"deployed runtime for {agent} ({env})"
        )
        return error_response(
            503,
            "runtime_not_running",
            f"Could not reach {target_desc}: {exc}",
        )

    invocation_id = f"e-{uuid.uuid4()}"
    user_event: dict[str, Any] | None = None
    if session_store is not None and session_id is not None:
        user_event = {
            "id": str(uuid.uuid4()),
            "invocationId": invocation_id,
            "author": "user",
            "timestamp": time.time(),
            "content": {"role": "user", "parts": [{"text": prompt}]},
        }
    chunks = iter_async(
        stream_a2a(a2a_base, [Part(text=prompt)], headers, context_id=context_id)
    )
    events = a2a_events_as_adk(chunks, author=app, invocation_id=invocation_id)
    return stream_response(
        _SSE,
        _sse_frames(
            events,
            agent=agent,
            env=env,
            session_store=session_store,
            session_scope=session_scope,
            app=app,
            user=req_user,
            session_id=session_id,
            user_event=user_event,
        ),
    )


def _sse_frames(
    events: Iterator[dict[str, Any]],
    *,
    agent: str,
    env: str,
    session_store: A2ASessionStore | None = None,
    session_scope: str = "",
    app: str = "",
    user: str = "",
    session_id: str | None = None,
    user_event: Mapping[str, Any] | None = None,
) -> Iterator[bytes]:
    if session_store is not None and session_id is not None and user_event is not None:
        session_store.append_events(session_scope, app, user, session_id, [user_event])
    try:
        for event in events:
            if (
                session_store is not None
                and session_id is not None
                and not event.get("partial")
            ):
                session_store.append_events(session_scope, app, user, session_id, [event])
            yield f"data: {json.dumps(event)}\n\n".encode()
    # The a2a-sdk raises its own client errors as well as httpx's; any of them
    # ends this one reply, and the browser gets it as an ADK error frame.
    except Exception as exc:
        logger.warning("A2A chat to %s (%s) failed: %s", agent, env, exc)
        detail = f"The A2A call to {agent} ({env}) failed: {exc}"
        yield f"data: {json.dumps({'error': detail})}\n\n".encode()
