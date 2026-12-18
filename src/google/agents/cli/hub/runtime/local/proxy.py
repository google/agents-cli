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

"""SSE-capable reverse proxy for local agent runtimes (`R1`, `L3`)."""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import posixpath
import re
import time
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from urllib.parse import unquote

from google.agents.cli._modes import MODE_A2A
from google.agents.cli.hub.api import ApiResponse, error_response
from google.agents.cli.hub.runner import ParamError, name_param
from google.agents.cli.hub.runtime.a2a import (
    choose_chat_protocol,
    handle_a2a_runtime_request,
)
from google.agents.cli.hub.runtime.live import (
    LIVE_PATH,
    LiveConnector,
    LiveQuery,
    LiveUpstream,
    connect_upstream,
    is_websocket_upgrade,
    serve_live,
)
from google.agents.cli.hub.runtime.local._probe import tail_log
from google.agents.cli.hub.runtime.local.manager import (
    RUNTIME_TOKEN_HEADER,
    AgentNotFoundError,
    LocalRuntimeManager,
    RuntimeEndpoint,
    RuntimeNotRunningError,
)

logger = logging.getLogger(__name__)

# Matches HubServer.MAX_BODY_BYTES without creating a circular import.
_MAX_PROXY_BODY_BYTES = 1024 * 1024
_MAX_ERROR_BODY_BYTES = 64 * 1024
_MAX_SUMMARY_CHARS = 400
_UPSTREAM_TIMEOUT_SECONDS = 300.0
_SSE_CHUNK_BYTES = 4096
_RESPONSE_CHUNK_BYTES = 64 * 1024
_EXCEPTION_LINE_RE = re.compile(
    r"^(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:Error|Exception|ExceptionGroup|Interrupt|Exit)(?::\s*.*)?$"
)
_LOG_PREFIX_RE = re.compile(r"^(?:INFO|WARNING|WARN|ERROR|DEBUG|CRITICAL):\s")

_STRIPPED_REQUEST_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "cookie",
        "forwarded",
        "host",
        "keep-alive",
        "origin",
        "proxy-authenticate",
        "proxy-authorization",
        "referer",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "x-acc-runtime-token",
        "x-acc-token",
    }
)

_STRIPPED_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "date",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "server",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


def _send_api_or_stream(handler: BaseHTTPRequestHandler, response: ApiResponse) -> None:
    if response.stream is None:
        payload = json.dumps(response.body, indent=2).encode("utf-8")
        try:
            handler.send_response(HTTPStatus(response.status))
            handler.send_header("Content-Type", response.content_type)
            handler.send_header("Content-Length", str(len(payload)))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.end_headers()
            if payload:
                handler.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            handler.close_connection = True
            logger.debug(
                "Client disconnected before response completed: %s", handler.path
            )
        return

    handler.close_connection = True
    try:
        handler.send_response(HTTPStatus(response.status))
        handler.send_header("Content-Type", response.content_type)
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Connection", "close")
        handler.end_headers()
        for chunk in response.stream:
            if not chunk:
                continue
            handler.wfile.write(chunk)
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        logger.debug("SSE client disconnected from local A2A stream.")
    except (OSError, http.client.HTTPException) as exc:
        logger.warning("Local A2A stream ended early: %s", exc)
    finally:
        close = getattr(response.stream, "close", None)
        if callable(close):
            close()


def _send_hub_error(handler: BaseHTTPRequestHandler, response: ApiResponse) -> None:
    payload = json.dumps(response.body, indent=2).encode("utf-8")
    try:
        handler.send_response(HTTPStatus(response.status))
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.end_headers()
        handler.wfile.write(payload)
    except (BrokenPipeError, ConnectionResetError):
        handler.close_connection = True
        logger.debug("Client disconnected before response completed: %s", handler.path)


def _read_request_body(handler: BaseHTTPRequestHandler) -> bytes | ApiResponse:
    raw_len = handler.headers.get("Content-Length")
    if not raw_len:
        return b""
    try:
        length = int(raw_len)
    except ValueError:
        return error_response(400, "bad_request", "Content-Length is not a number.")
    if length < 0:
        return error_response(400, "bad_request", "Content-Length cannot be negative.")
    if length > _MAX_PROXY_BODY_BYTES:
        return error_response(
            413,
            "body_too_large",
            f"Bodies are limited to {_MAX_PROXY_BODY_BYTES} bytes.",
        )
    return handler.rfile.read(length) if length > 0 else b""


def _refuse_dev_or_traversal_path(raw_path: str) -> ApiResponse | None:
    """Refuse `/dev`, `/dev/*`, encoded equivalents, and `..` path traversal."""
    decoded = unquote(raw_path or "/")
    raw_segments = [seg for seg in (raw_path or "/").split("/") if seg]
    decoded_segments = [seg for seg in decoded.split("/") if seg]
    if ".." in raw_segments or ".." in decoded_segments:
        return error_response(404, "not_found", "Path traversal is refused.")

    normalized = posixpath.normpath(decoded if decoded.startswith("/") else f"/{decoded}")
    norm_segments = [seg for seg in normalized.split("/") if seg]
    if (decoded_segments and decoded_segments[0] == "dev") or (
        norm_segments and norm_segments[0] == "dev"
    ):
        return error_response(404, "not_found", "Runtime /dev/* paths are not served.")
    return None


def _split_repo(raw_query: str) -> tuple[str | None, str]:
    """The hub's `repo` (which local repo of this agent name), and the query without it."""
    repo: str | None = None
    kept: list[str] = []
    for part in raw_query.split("&"):
        key, _, value = part.partition("=")
        if unquote(key.replace("+", " ")) == "repo":
            repo = repo or unquote(value.replace("+", " ")) or None
        elif part:
            kept.append(part)
    return repo, "&".join(kept)


def _build_upstream_headers(
    handler: BaseHTTPRequestHandler,
    endpoint: RuntimeEndpoint,
    body_len: int,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in handler.headers.items():
        lower = key.lower()
        if lower in _STRIPPED_REQUEST_HEADERS or lower.startswith("x-forwarded-"):
            continue
        headers[key] = value
    headers["Host"] = f"{endpoint.host}:{endpoint.port}"
    headers["Connection"] = "close"
    if endpoint.token:
        headers[RUNTIME_TOKEN_HEADER] = endpoint.token
    if body_len > 0 or handler.command in ("POST", "PUT", "PATCH"):
        headers["Content-Length"] = str(body_len)
    return headers


def _stream_sse_response(
    handler: BaseHTTPRequestHandler,
    resp: http.client.HTTPResponse,
    content_type: str,
) -> None:
    handler.close_connection = True
    read1 = getattr(resp, "read1", None)
    try:
        handler.send_response(HTTPStatus(resp.status))
        handler.send_header("Content-Type", content_type)
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Connection", "close")
        handler.end_headers()
        while True:
            chunk = read1(_SSE_CHUNK_BYTES) if callable(read1) else resp.read(1024)
            if not chunk:
                break
            handler.wfile.write(chunk)
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        logger.debug("SSE client disconnected from local runtime stream.")
    except (OSError, http.client.HTTPException) as exc:
        # The headers already went to the client: retrying would replay the
        # request and write a second response into this one's body.
        logger.warning("Local runtime stream ended early: %s", exc)


def _is_structured_json_error(raw: bytes) -> bool:
    """Return True when `raw` is a non-empty JSON object (e.g. `{"error": ...}` or `{"detail": ...}`)."""
    if not raw or not raw.strip():
        return False
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(parsed, dict) and bool(parsed)


def _first_line_preview(raw: bytes) -> str:
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:160]
    return ""


def _extract_exception_summary(log_tail: str) -> str:
    """Extract the most useful final exception line from a runtime log tail."""
    if not log_tail:
        return ""
    lines = [line.rstrip() for line in log_tail.splitlines() if line.strip()]
    # Ignore entries written before the latest process start banner.
    for idx in range(len(lines) - 1, -1, -1):
        stripped = lines[idx].strip()
        if stripped.startswith("--- [") and stripped.endswith("---"):
            lines = lines[idx + 1 :]
            break
    if not lines:
        return ""
    for line in reversed(lines):
        if line != line.lstrip():
            continue
        if _EXCEPTION_LINE_RE.match(line):
            return line[:_MAX_SUMMARY_CHARS]
    tb_idx = -1
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].strip() == "Traceback (most recent call last):":
            tb_idx = idx
            break
    if tb_idx >= 0:
        for line in reversed(lines[tb_idx + 1 :]):
            if line != line.lstrip():
                continue
            if _LOG_PREFIX_RE.match(line):
                continue
            return line[:_MAX_SUMMARY_CHARS]
    return ""


_LOG_FLUSH_WAIT_STEPS = 5
_LOG_FLUSH_WAIT_SECONDS = 0.01


def _log_file_size(log_path) -> int:
    try:
        return log_path.stat().st_size
    except OSError:
        return 0


def _read_new_log_summary(
    endpoint: RuntimeEndpoint, log_offset: int, body_preview: str
) -> str:
    """Read exception summary from log bytes written after `log_offset`."""
    should_wait = not body_preview or body_preview.lower() == "internal server error"
    attempts = _LOG_FLUSH_WAIT_STEPS if should_wait else 1
    for attempt in range(attempts):
        log_tail = tail_log(
            endpoint.log_path,
            max_lines=40,
            max_chars=4096,
            min_offset=log_offset,
        )
        summary = _extract_exception_summary(log_tail)
        if summary:
            return summary
        if attempt + 1 < attempts:
            time.sleep(_LOG_FLUSH_WAIT_SECONDS)
    return ""


def _handle_upstream_5xx(
    handler: BaseHTTPRequestHandler,
    resp: http.client.HTTPResponse,
    endpoint: RuntimeEndpoint,
    *,
    log_offset: int = 0,
) -> None:
    orig_content_length = (
        None if getattr(resp, "chunked", False) else getattr(resp, "length", None)
    )
    try:
        raw = resp.read(_MAX_ERROR_BODY_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        # Upstream already produced a 5xx response: do not bubble out and replay POST requests.
        logger.warning(
            "Local runtime '%s' error body read failed after HTTP %d: %s",
            endpoint.agent,
            resp.status,
            exc,
        )
        raw = b""
    if len(raw) > _MAX_ERROR_BODY_BYTES or _is_structured_json_error(raw):
        _forward_streamed_response(
            handler,
            resp,
            initial_chunk=raw,
            content_length=orig_content_length,
        )
        return

    body_preview = _first_line_preview(raw)
    summary = _read_new_log_summary(endpoint, log_offset, body_preview)
    logger.warning(
        "Local runtime '%s' returned HTTP %d (%s); see %s",
        endpoint.agent,
        resp.status,
        summary or body_preview or "no error detail",
        endpoint.log_path,
    )
    if summary:
        first_line = summary
    elif body_preview:
        first_line = (
            f"Local runtime '{endpoint.agent}' returned HTTP {resp.status}"
            f" ({body_preview})."
        )
    else:
        first_line = f"Local runtime '{endpoint.agent}' returned HTTP {resp.status}."
    message = f"{first_line}\nSee runtime log: {endpoint.log_path}"
    _send_hub_error(
        handler,
        error_response(
            resp.status,
            "runtime_error",
            message,
            log_path=str(endpoint.log_path),
        ),
    )


def _forward_streamed_response(
    handler: BaseHTTPRequestHandler,
    resp: http.client.HTTPResponse,
    *,
    initial_chunk: bytes = b"",
    content_length: int | None = None,
) -> None:
    if content_length is None and not initial_chunk:
        content_length = (
            None if getattr(resp, "chunked", False) else getattr(resp, "length", None)
        )
    no_body = handler.command == "HEAD" or resp.status in (
        HTTPStatus.NO_CONTENT,
        HTTPStatus.NOT_MODIFIED,
    )
    try:
        handler.send_response(HTTPStatus(resp.status))
        sent_cache_control = False
        sent_nosniff = False
        for key, value in resp.getheaders():
            lower = key.lower()
            if lower in _STRIPPED_RESPONSE_HEADERS or lower.startswith("access-control-"):
                continue
            if lower == "cache-control":
                sent_cache_control = True
            elif lower == "x-content-type-options":
                sent_nosniff = True
            handler.send_header(key, value)
        if content_length is not None:
            handler.send_header("Content-Length", str(content_length))
        elif not no_body:
            # No known Content-Length (e.g. upstream chunked transfer): close so the client frames EOF cleanly.
            handler.close_connection = True
            handler.send_header("Connection", "close")
        if not sent_cache_control:
            handler.send_header("Cache-Control", "no-store")
        if not sent_nosniff:
            handler.send_header("X-Content-Type-Options", "nosniff")
        handler.end_headers()
        if no_body:
            return
        written = 0
        if initial_chunk:
            handler.wfile.write(initial_chunk)
            written += len(initial_chunk)
        while True:
            chunk = resp.read(_RESPONSE_CHUNK_BYTES)
            if not chunk:
                break
            handler.wfile.write(chunk)
            written += len(chunk)
        if content_length is not None and written < content_length:
            # http.client.HTTPResponse.read(amt) returns b"" on early EOF without raising;
            # closing the client socket prevents a misframed keep-alive connection.
            handler.close_connection = True
            logger.warning(
                "Local runtime response truncated (%d of %d bytes): %s",
                written,
                content_length,
                handler.path,
            )
    except (BrokenPipeError, ConnectionResetError):
        # Client went away while waiting for the runtime (e.g. cold start); do not
        # let this bubble up as an upstream failure and restart the runtime.
        handler.close_connection = True
        logger.debug("Client disconnected before response completed: %s", handler.path)
    except (OSError, http.client.HTTPException) as exc:
        # Headers were already sent; close so the client sees a truncated body rather than a retry replay.
        handler.close_connection = True
        logger.warning("Local runtime response ended early: %s", exc)


def _proxy_once(
    handler: BaseHTTPRequestHandler,
    method: str,
    target_path: str,
    body: bytes,
    endpoint: RuntimeEndpoint,
) -> None:
    log_offset = _log_file_size(endpoint.log_path)
    conn = http.client.HTTPConnection(
        endpoint.host,
        endpoint.port,
        timeout=_UPSTREAM_TIMEOUT_SECONDS,
    )
    try:
        headers = _build_upstream_headers(handler, endpoint, len(body))
        conn.request(method, target_path, body=body if body else None, headers=headers)
        # getresponse() hands the socket to the response and clears conn.sock.
        upstream = conn.sock
        resp = conn.getresponse()
        # An agent's redirect would send the page to a URL the agent picked, from ACC's origin.
        if 300 <= resp.status < 400 and resp.status != HTTPStatus.NOT_MODIFIED:
            _send_hub_error(
                handler,
                error_response(
                    502,
                    "command_failed",
                    f"Refusing HTTP {resp.status} redirect from the local runtime.",
                ),
            )
            return
        content_type = resp.getheader("Content-Type") or "application/octet-stream"
        if content_type.lower().startswith("text/event-stream"):
            # The timeout covers connecting and waiting for the headers. A turn
            # can go longer than that between events (a slow tool or model
            # call), so the stream itself has none.
            if upstream is not None:
                upstream.settimeout(None)
            _stream_sse_response(handler, resp, content_type)
        elif resp.status >= 500 and method != "HEAD":
            _handle_upstream_5xx(handler, resp, endpoint, log_offset=log_offset)
        else:
            _forward_streamed_response(handler, resp)
    finally:
        conn.close()


def make_local_proxy(
    manager: LocalRuntimeManager, *, live_connect: LiveConnector | None = None
):
    """Build the `PassthroughHandler` mounted at `/api/v1/agents/{agent}/runtime`."""
    connect = live_connect or connect_upstream

    def handle_runtime_proxy(
        handler: BaseHTTPRequestHandler,
        method: str,
        params: Mapping[str, str],
        rest: str,
    ) -> None:
        try:
            agent = name_param(params.get("agent", ""), "agent")
        except ParamError as exc:
            _send_hub_error(handler, error_response(400, "bad_param", str(exc)))
            return
        if is_websocket_upgrade(handler.headers):
            _serve_local_live(handler, manager, agent, rest, connect)
            return

        raw_part, _, raw_query = (rest or "/").partition("?")
        repo, query_part = _split_repo(raw_query)
        has_query = bool(query_part)
        raw_path = raw_part if raw_part.startswith("/") else f"/{raw_part}"
        refusal = _refuse_dev_or_traversal_path(raw_path)
        if refusal is not None:
            _send_hub_error(handler, refusal)
            return

        body = _read_request_body(handler)
        if isinstance(body, ApiResponse):
            _send_hub_error(handler, body)
            return

        # Collapse leading multiple slashes so http.client never sees `//host`
        clean_path = "/" + raw_path.lstrip("/")
        target_path = f"{clean_path}?{query_part}" if has_query else clean_path

        for attempt in range(2):
            try:
                with manager.lease(agent, repo, force_restart=(attempt > 0)) as endpoint:
                    try:
                        protocol = choose_chat_protocol(endpoint.protocols, query_part)
                    except ParamError as exc:
                        _send_hub_error(
                            handler, error_response(400, "bad_param", str(exc))
                        )
                        return
                    if protocol == MODE_A2A:
                        segments = tuple(seg for seg in clean_path.split("/") if seg)
                        headers = (
                            {RUNTIME_TOKEN_HEADER: endpoint.token}
                            if endpoint.token
                            else {}
                        )
                        try:
                            a2a_resp = handle_a2a_runtime_request(
                                agent=agent,
                                env="local",
                                app_name=endpoint.app_name or agent,
                                base_url=f"http://{endpoint.host}:{endpoint.port}",
                                headers=headers,
                                method=method,
                                segments=segments,
                                body=body,
                                user_id="user",
                                scope_context=False,
                                refused_instance=None,
                                session_store=manager.a2a_sessions,
                                session_scope=f"{agent}\x00{repo or ''}",
                            )
                        except ParamError as exc:
                            _send_hub_error(
                                handler, error_response(400, "bad_param", str(exc))
                            )
                            return
                        if a2a_resp is not None:
                            _send_api_or_stream(handler, a2a_resp)
                            return
                    _proxy_once(handler, method, target_path, body, endpoint)
                return
            except AgentNotFoundError as exc:
                _send_hub_error(handler, error_response(404, "not_found", str(exc)))
                return
            except RuntimeNotRunningError as exc:
                _send_hub_error(
                    handler, error_response(503, "runtime_not_running", str(exc))
                )
                return
            except (OSError, http.client.HTTPException) as exc:
                if attempt == 0:
                    logger.warning(
                        "Local runtime '%s' dropped connection (%s); restarting once.",
                        agent,
                        exc,
                    )
                    continue
                _send_hub_error(
                    handler,
                    error_response(
                        503,
                        "runtime_not_running",
                        f"Runtime '{agent}' did not answer: {exc}",
                    ),
                )
                return

    return handle_runtime_proxy


def _serve_local_live(
    handler: BaseHTTPRequestHandler,
    manager: LocalRuntimeManager,
    agent: str,
    rest: str,
    connect: LiveConnector,
) -> None:
    """Relay `/run_live` to the agent's runtime, holding a lease for the whole session."""
    repo, _ = _split_repo(rest.partition("?")[2])
    with contextlib.ExitStack() as stack:

        def open_upstream(query: LiveQuery) -> LiveUpstream | ApiResponse:
            try:
                endpoint = stack.enter_context(manager.lease(agent, repo))
            except AgentNotFoundError as exc:
                return error_response(404, "not_found", str(exc))
            except RuntimeNotRunningError as exc:
                return error_response(503, "runtime_not_running", str(exc))
            url = f"ws://{endpoint.host}:{endpoint.port}{LIVE_PATH}?{query.upstream_query()}"
            headers = {RUNTIME_TOKEN_HEADER: endpoint.token} if endpoint.token else {}
            return LiveUpstream(url, headers)

        serve_live(
            handler,
            rest,
            open_upstream=open_upstream,
            connect=connect,
            ignored_query=frozenset({"repo"}),
        )
