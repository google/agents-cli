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

"""Adapter for legacy `:streamQuery`-only Agent Runtime engines.

Container-based Agent Runtime deployments serve the ADK HTTP API directly under
`/reasoningEngines/v1/<resource>/api/*`. Older pickled `AdkApp` deployments only
expose `:query` and `:streamQuery` class methods and reject `/api/*` passthrough
requests with `400 FAILED_PRECONDITION` (`Reasoning Engine Execution failed`).
Older source-deployed engines without an HTTP server reject `/api/*` with `404`
and the same message, confirmed against the engine's `spec` and `classMethods`.

For those legacy engines the session routes map onto `:query` class methods,
and chat (`POST /run_sse`) streams `:streamQuery` through the same shared
transport as `agents-cli run`, in the hub process and with the caller's own
headers, as SSE `data:` frames of ADK event JSON. Every call uses the user id
the proxy picks: the person's `chat_user_id` on the team instance, else the
one `agents-cli run` uses so `run --session-id` resumes a playground session.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import requests

from google.agents.cli._agent_transport import (
    AgentHttpError,
    create_stream_query_session,
    stream_query_events,
)
from google.agents.cli._remote import is_legacy_agent_runtime_url
from google.agents.cli.hub.api import (
    ApiResponse,
    error_response,
    stream_response,
)
from google.agents.cli.hub.runner import (
    id_param,
    name_param,
)
from google.agents.cli.hub.runtime.a2a import (
    extract_prompt,
    parse_run_payload,
)
from google.agents.cli.hub.runtime.remote.transport import (
    BodyTooLargeError,
    RemoteTransport,
)

logger = logging.getLogger(__name__)

_QUERY_TIMEOUT_SECONDS = 30.0


def is_legacy_passthrough_rejection(status: int, body: bytes) -> bool:
    """True when Vertex AI rejected `/api/*` because the engine has no HTTP server."""
    if status != 400 or not body:
        return False
    text = body.decode("utf-8", errors="replace")
    return "FAILED_PRECONDITION" in text and "Reasoning Engine Execution failed" in text


def is_legacy_source_passthrough_rejection(status: int, body: bytes) -> bool:
    """True when Vertex AI returned a 404 execution failure on `/api/*`."""
    if status != 404 or not body:
        return False
    return "Reasoning Engine Execution failed" in body.decode("utf-8", errors="replace")


def is_legacy_stream_query_engine_spec(engine: Mapping[str, Any]) -> bool:
    """True when a ReasoningEngine resource is a legacy `:streamQuery`-only engine."""
    spec = engine.get("spec")
    if not isinstance(spec, Mapping):
        return False
    # Live container-built engines return `"imageSpec": {}` (or `"containerSpec": {}`),
    # which is falsy, so check key presence rather than truthiness.
    if "containerSpec" in spec and spec["containerSpec"] is not None:
        return False
    source_spec = spec.get("sourceCodeSpec")
    if (
        isinstance(source_spec, Mapping)
        and "imageSpec" in source_spec
        and source_spec["imageSpec"] is not None
    ):
        return False
    if not (
        bool(spec.get("packageSpec"))
        or (isinstance(source_spec, Mapping) and bool(source_spec))
    ):
        return False
    class_methods = spec.get("classMethods")
    if not isinstance(class_methods, list):
        return False
    method_names = {
        method.get("name")
        for method in class_methods
        if isinstance(method, Mapping) and isinstance(method.get("name"), str)
    }
    return {"async_create_session", "async_stream_query"} <= method_names


def handle_legacy_runtime_request(
    transport: RemoteTransport,
    *,
    agent: str,
    env: str,
    region: str,
    resource: str,
    method: str,
    segments: Sequence[str],
    body: bytes,
    auth_headers: Mapping[str, str],
    user_id: str,
) -> ApiResponse:
    """Serve ADK runtime routes for a `:streamQuery`-only Agent Runtime engine."""
    legacy_url = f"https://{region}-aiplatform.googleapis.com/v1/{resource}"
    if not is_legacy_agent_runtime_url(legacy_url):
        return error_response(
            502,
            "command_failed",
            f"Resolved resource '{resource}' is not a valid Agent Runtime resource.",
        )

    norm_segments = (
        tuple(segments[:-1])
        if len(segments) > 1 and segments[-1] == ""
        else tuple(segments)
    )
    route = (method, norm_segments)
    if route == ("GET", ("list-apps",)):
        return ApiResponse(200, [agent])
    if route == ("GET", ("version",)):
        return ApiResponse(200, {"version": "legacy-stream-query", "language": "python"})
    if route == ("GET", ("openapi.json",)):
        return ApiResponse(200, _legacy_openapi(agent))

    if (
        len(norm_segments) >= 5
        and norm_segments[0] == "apps"
        and norm_segments[2] == "users"
        and norm_segments[4] == "sessions"
    ):
        app_seg = name_param(norm_segments[1], "app")
        user_seg = name_param(norm_segments[3], "user")
        if method == "POST" and len(norm_segments) in (5, 6):
            explicit_id = (
                id_param(norm_segments[5], "session_id")
                if len(norm_segments) == 6
                else None
            )
            return _create_legacy_session(
                transport,
                legacy_url,
                auth_headers,
                agent=agent,
                env=env,
                app_name=app_seg,
                user_id=user_seg,
                query_user=user_id,
                session_id=explicit_id,
            )
        return error_response(
            404,
            "not_found",
            "Session store reads and mutations are not served for deployed agents; read history via /traces.",
        )

    if route == ("POST", ("run_sse",)):
        return _run_legacy_sse(
            legacy_url=legacy_url,
            agent=agent,
            env=env,
            body=body,
            auth_headers=auth_headers,
            user_id=user_id,
        )

    return error_response(
        501,
        "not_supported",
        "Legacy :streamQuery Agent Runtime engines support only session create and /run_sse.",
    )


def _legacy_openapi(agent: str) -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {"title": agent, "version": "legacy-stream-query"},
        "paths": {
            "/list-apps": {"get": {}},
            "/version": {"get": {}},
            "/apps/{app}/users/{user}/sessions": {"post": {}},
            "/run_sse": {"post": {}},
        },
    }


def _create_legacy_session(
    transport: RemoteTransport,
    legacy_url: str,
    auth_headers: Mapping[str, str],
    *,
    agent: str,
    env: str,
    app_name: str,
    user_id: str,
    query_user: str,
    session_id: str | None = None,
) -> ApiResponse:
    method_input: dict[str, Any] = {"user_id": query_user}
    if session_id is not None:
        method_input["session_id"] = session_id
    status, payload = _legacy_query(
        transport,
        legacy_url,
        auth_headers,
        agent=agent,
        env=env,
        class_method="async_create_session",
        method_input=method_input,
    )
    if isinstance(payload, ApiResponse):
        return payload
    if status >= 400:
        return ApiResponse(status, payload)
    output = payload.get("output") if isinstance(payload, Mapping) else None
    created_id = output.get("id") if isinstance(output, Mapping) else None
    if not isinstance(created_id, str) or not created_id:
        return error_response(
            502, "command_failed", "Agent Runtime returned a session without an id."
        )
    return ApiResponse(
        200,
        {
            "id": created_id,
            "appName": app_name,
            "userId": user_id,
            "events": [],
            "state": {},
        },
    )


def _legacy_query(
    transport: RemoteTransport,
    legacy_url: str,
    auth_headers: Mapping[str, str],
    *,
    agent: str,
    env: str,
    class_method: str,
    method_input: Mapping[str, Any],
) -> tuple[int, Any]:
    headers = {**auth_headers, "Content-Type": "application/json"}
    raw_body = json.dumps(
        {"class_method": class_method, "input": dict(method_input)}
    ).encode("utf-8")
    try:
        with transport(
            "POST",
            f"{legacy_url}:query",
            headers=headers,
            body=raw_body,
            timeout=_QUERY_TIMEOUT_SECONDS,
        ) as resp:
            data = resp.read()
            status = resp.status
    except BodyTooLargeError as exc:
        return 502, error_response(502, "command_failed", f"Agent Runtime :query: {exc}")
    except OSError as exc:
        return (
            503,
            error_response(
                503,
                "runtime_not_running",
                f"Could not reach deployed runtime for {agent} ({env}): {exc}",
            ),
        )
    try:
        parsed = json.loads(data.decode("utf-8")) if data else {}
    except ValueError:
        return (
            502,
            error_response(
                502,
                "command_failed",
                f"Non-JSON response (HTTP {status}) from Agent Runtime :query.",
            ),
        )
    return status, parsed


def _run_legacy_sse(
    *,
    legacy_url: str,
    agent: str,
    env: str,
    body: bytes,
    auth_headers: Mapping[str, str],
    user_id: str,
) -> ApiResponse:
    payload = parse_run_payload(body)
    raw_app = payload.get("appName")
    if isinstance(raw_app, str) and raw_app:
        name_param(raw_app, "appName")
    raw_sid = payload.get("sessionId")
    session_id = (
        id_param(raw_sid, "sessionId") if isinstance(raw_sid, str) and raw_sid else None
    )
    prompt = extract_prompt(payload.get("newMessage"))
    headers = {**auth_headers, "Content-Type": "application/json"}
    if session_id is None:
        try:
            session_id = create_stream_query_session(legacy_url, headers, user_id=user_id)
        except AgentHttpError as exc:
            if exc.status == 401:
                return error_response(
                    401,
                    "not_signed_in",
                    f"Agent Runtime refused a new session (HTTP {exc.status}): {exc.body}",
                )
            return error_response(
                502,
                "command_failed",
                f"Agent Runtime refused a new session (HTTP {exc.status}): {exc.body}",
            )
        except ValueError as exc:
            return error_response(502, "command_failed", str(exc))
        except requests.RequestException as exc:
            return error_response(
                503,
                "runtime_not_running",
                f"Could not reach deployed runtime for {agent} ({env}): {exc}",
            )
    events = stream_query_events(
        legacy_url, prompt, headers, user_id=user_id, session_id=session_id
    )
    return stream_response(
        "text/event-stream; charset=utf-8", _sse_frames(events, agent=agent, env=env)
    )


def _sse_frames(
    events: Iterator[dict[str, Any]], *, agent: str, env: str
) -> Iterator[bytes]:
    """One SSE frame per event; a failure ends the stream with `{"error": ...}`."""
    try:
        for event in events:
            yield f"data: {json.dumps(event)}\n\n".encode()
    except AgentHttpError as exc:
        detail = f"Agent Runtime answered HTTP {exc.status}: {exc.body}"
        yield f"data: {json.dumps({'error': detail})}\n\n".encode()
    except ValueError as exc:
        yield f"data: {json.dumps({'error': str(exc)})}\n\n".encode()
    except requests.RequestException as exc:
        logger.warning("Legacy chat to %s (%s) failed: %s", agent, env, exc)
        detail = f"Could not reach deployed runtime for {agent} ({env}): {exc}"
        yield f"data: {json.dumps({'error': detail})}\n\n".encode()
