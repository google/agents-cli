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

"""The hub HTTP server: the built ACC UI at `/` and JSON routes under `/api/v1`.

Built on the standard library's threading HTTP server so the hub adds no
dependency. Routes never see the server (see `hub/api.py`), so moving to an
ASGI stack later only replaces this module.

Host-specific admission, routing, security headers, and HTML metadata sit
behind `HostPolicy` (`hub/host_policy.py`): `LocalHost` serves one person on
loopback; remote team hosting attaches through `_internal_loader` when bundled.
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import json
import logging
import mimetypes
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, quote, unquote

from google.agents.cli.extension._shared_sets import shared_extension_sets
from google.agents.cli.hub import runtime, timing
from google.agents.cli.hub.api import (
    API_PREFIX,
    MAX_BODY_BYTES,
    ApiRequest,
    ApiResponse,
    HubContext,
    Route,
    error_response,
    split_target,
)
from google.agents.cli.hub.brand import (
    LOGO_PATH,
    SVG_POLICY,
    Logo,
    parse_extension_icon_path,
    parse_extension_logo_path,
    resolve_extension_icon,
    resolve_extension_logo,
)
from google.agents.cli.hub.host_policy import (
    HostPolicy,
    LocalHost,
    PassthroughEntry,
    PassthroughHandler,
)
from google.agents.cli.hub.instance import IdleTimer
from google.agents.cli.hub.routes import discover_routes
from google.agents.cli.hub.runner import ParamError
from google.agents.cli.hub.static_files import (
    _MIN_GZIP_BYTES,
    StaticFile,
    StaticFiles,
    etag_matches,
)
from google.agents.cli.hub.ui_assets import no_ui_hint

logger = logging.getLogger(__name__)

LOOPBACK = "127.0.0.1"
LOOPBACK_V6 = "::1"
INDEX_FILE = "index.html"
# Vite names every file in `assets/` by its content hash, so a name never changes meaning.
HASHED_ASSETS_DIR = "assets"
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
# Fonts, images and vendored scripts keep their names across builds.
STATIC_CACHE = "public, max-age=300"
INDEX_CACHE = "no-cache"
API_CACHE = "private, no-cache"
NO_STORE = "no-store"


class _LoopbackV6(ThreadingHTTPServer):
    """The hub's second listening socket, on `::1`, answered by the same handler.

    `localhost` resolves to `::1` first, so a hub on 127.0.0.1 alone would leave that
    address, and the page's origin with it, to any other local process.
    """

    address_family = socket.AF_INET6
    daemon_threads = True
    # Match Cloud Run's high burst concurrency so simultaneous page reads do not stall on SYN backlog.
    request_queue_size = 128
    # So `handle_request` returns often enough to see the stop flag.
    timeout = 0.25

    def __init__(self, port: int, hub: HubServer) -> None:
        self.hub = hub
        super().__init__((LOOPBACK_V6, port), _HubHandler)

    def server_bind(self) -> None:
        self.allow_reuse_address = sys.platform != "win32"
        super().server_bind()


class HubServer(ThreadingHTTPServer):
    """The hub HTTP server, configured by its `HostPolicy`. `port=0` picks a free port."""

    daemon_threads = True
    # Default TCPServer backlog (5) causes 1s TCP SYN retransmits under 25-100 request page bursts.
    request_queue_size = 128

    def server_bind(self) -> None:
        # On Windows SO_REUSEADDR lets a second socket bind a busy port, so the busy-port fallback never fires.
        self.allow_reuse_address = sys.platform != "win32"
        super().server_bind()

    def __init__(
        self,
        context: HubContext,
        ui_dir: Path | None,
        port: int = 0,
        routes: Sequence[Route] | None = None,
        *,
        host_policy: HostPolicy | None = None,
        bind: str = LOOPBACK,
    ) -> None:
        self._closers: list[Callable[[], None]] = []
        self._v6: _LoopbackV6 | None = None
        self._v6_stop = threading.Event()
        self._v6_thread: threading.Thread | None = None
        # The feed (#915) pokes it; `hub serve` starts its watcher on the local hub only.
        self.idle = IdleTimer(busy=context.jobs.running)
        self.host_policy: HostPolicy = (
            host_policy if host_policy is not None else LocalHost(idle=lambda: self.idle)
        )
        if bind == LOOPBACK and self.host_policy.host_kind == "local":
            self._bind_both_loopbacks(port)
        else:
            super().__init__((bind, port), _HubHandler)
        self.context = context
        self.ui_dir = ui_dir.resolve() if ui_dir is not None else None
        self.routes = tuple(routes) if routes is not None else discover_routes()
        self.passthroughs: list[PassthroughEntry] = []
        self.static_files = StaticFiles()
        self.local_runtimes = runtime.mount(self)
        self.routes, self.passthroughs = self.host_policy.configure_server(
            self.routes, self.passthroughs, context=context, port=self.port
        )

    def _bind_both_loopbacks(self, port: int) -> None:
        """Bind 127.0.0.1 and `::1` on one port. A busy `::1` is a busy port (OSError)."""
        # With port 0 the free port is chosen on one family and may be taken on the other.
        for attempt in range(10 if port == 0 else 1):
            super().__init__((LOOPBACK, port), _HubHandler)
            try:
                self._v6 = _LoopbackV6(self.server_address[1], self)
                return
            except OSError as exc:
                self.server_close()
                if exc.errno != errno.EADDRINUSE:
                    # No IPv6 here (or no `::1`): `localhost` can't resolve to it either.
                    super().__init__((LOOPBACK, port), _HubHandler)
                    return
                if port != 0 or attempt == 9:
                    raise

    def _serve_v6(self) -> None:
        v6 = self._v6
        while v6 is not None and not self._v6_stop.is_set():
            v6.handle_request()

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        if self._v6 is not None:
            self._v6_stop.clear()
            self._v6_thread = threading.Thread(target=self._serve_v6, daemon=True)
            self._v6_thread.start()
        try:
            super().serve_forever(poll_interval)
        finally:
            self._stop_v6()

    def _stop_v6(self) -> None:
        self._v6_stop.set()
        thread, self._v6_thread = self._v6_thread, None
        if thread is not None:
            thread.join(timeout=5)

    def on_close(self, closer: Callable[[], None]) -> None:
        """Register cleanup invoked when `server_close()` tears down the hub."""
        self._closers.append(closer)

    def server_close(self) -> None:
        self._stop_v6()
        if self._v6 is not None:
            self._v6.server_close()
            self._v6 = None
        while self._closers:
            closer = self._closers.pop()
            try:
                closer()
            except Exception:
                logger.exception("Hub close hook failed")
        super().server_close()

    def mount_passthrough(self, path: str, handler: PassthroughHandler) -> None:
        """Send every request at or under `path` to `handler` instead of a route.

        `path` may hold `{name}` segments, as in `RUNTIME_ROUTE`. Host admission
        still runs first. Used by the runtime proxy.
        """
        want = tuple(path.strip("/").split("/"))
        self.passthroughs = [
            (existing, fn) for existing, fn in self.passthroughs if existing != want
        ]
        self.passthroughs.append((want, handler))

    def find_passthrough(
        self, url_path: str
    ) -> tuple[PassthroughHandler, dict[str, str], str] | None:
        """The handler for `url_path`, its `{name}` values and the rest of the path."""
        got = url_path.strip("/").split("/")
        for want, handler in self.passthroughs:
            if len(got) < len(want):
                continue
            params: dict[str, str] = {}
            for pattern, value in zip(want, got, strict=False):
                if pattern.startswith("{") and pattern.endswith("}") and value:
                    params[pattern[1:-1]] = unquote(value)
                elif pattern != value:
                    break
            else:
                # Keep the rest byte for byte (escapes, trailing slash).
                parts = url_path.lstrip("/").split("/", len(want))
                rest = f"/{parts[len(want)]}" if len(parts) > len(want) else ""
                return handler, params, rest
        return None

    def resolve_route(
        self, method: str, path: str
    ) -> tuple[Route | None, dict[str, str] | None, set[str]]:
        """Match `(method, path)` against `self.routes` (literal segments beat params)."""
        allowed_methods: set[str] = set()
        matches = [
            (route, params)
            for route in self.routes
            if (params := route.match(path)) is not None
        ]
        # A literal segment beats a `{param}`: `/traces/series` is not trace `series`.
        matches.sort(key=lambda match: len(match[1]))
        for route, params in matches:
            if route.method != method:
                allowed_methods.add(route.method)
                continue
            return route, params, allowed_methods
        return None, None, allowed_methods

    @property
    def port(self) -> int:
        return self.server_address[1]

    @property
    def url(self) -> str:
        return f"http://localhost:{self.port}/"


class _HubHandler(BaseHTTPRequestHandler):
    server_version = "agents-cli-hub"
    protocol_version = "HTTP/1.1"
    # Avoid Nagle + delayed-ACK ~44 ms stalls on HTTP/1.1 keep-alive responses.
    disable_nagle_algorithm = True

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:
        self._dispatch("OPTIONS")

    # Who the access log names (provided by `HostPolicy.admit`).
    _who = ""

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s %s", self.address_string(), format % args)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # WebSocket upgrades write 101 (or a handshake refusal) straight to the
        # socket without calling `send_response`, so capture the status here for
        # timing logs and Playground usage exit codes.
        if self._status == 0 and isinstance(code, int):
            self._status = int(code)
        # One line per request, without the query: it can hold an auth code or state.
        path = self.path.partition("#")[0].partition("?")[0]
        logger.info(
            "%s %s %s %s", self._who or self.client_address[0], self.command, path, code
        )

    # Set while a passthrough (a runtime proxy reply) answers.
    _sandboxed = False
    # Set while the bundled UI answers: the only local response allowed to run scripts.
    _bundle = False
    # Set while the SVG logo answers, which names its own policy.
    _own_policy = False

    # The timing of the `/api/v1` request being answered, and what the log line names.
    _timing: timing.RequestTiming | None = None
    _route = "-"
    _status = 0
    _hub_error_code = ""
    _has_body_framing = False
    _has_connection_header = False

    def send_response(self, code: int, message: str | None = None) -> None:
        self._status = int(code)
        self._has_body_framing = False
        self._has_connection_header = False
        super().send_response(code, message)

    def send_header(self, keyword: str, value: str) -> None:
        lowered = keyword.lower()
        if lowered in ("content-length", "transfer-encoding"):
            self._has_body_framing = True
        elif lowered == "connection":
            self._has_connection_header = True
        super().send_header(keyword, value)

    def end_headers(self) -> None:
        if (
            self._status not in (204, 304)
            and not (100 <= self._status < 200)
            and not self._has_body_framing
        ):
            self.close_connection = True
        if self.close_connection and not self._has_connection_header:
            self.send_header("Connection", "close")
        if self._timing is not None:
            # Headers are sent once, so a stream gets the time until its first byte.
            value = self._timing.header()
            if value:
                self.send_header("Server-Timing", value)
        for name, value in self.hub.host_policy.security_headers(
            is_bundle=self._bundle,
            is_passthrough=self._sandboxed,
            has_own_policy=self._own_policy,
        ):
            self.send_header(name, value)
        super().end_headers()

    @property
    def hub(self) -> HubServer:
        server = self.server
        return cast(HubServer, server.hub if isinstance(server, _LoopbackV6) else server)

    def _dispatch(self, method: str) -> None:
        target = split_target(self.path)
        self._timing, self._route, self._status, self._who, self._hub_error_code = (
            None,
            "-",
            0,
            "",
            "",
        )
        self._bundle = self._own_policy = self._sandboxed = False
        if target is None or not (
            target[0] == API_PREFIX or target[0].startswith(f"{API_PREFIX}/")
        ):
            self._dispatch_untimed(method)
            return
        with timing.collecting() as request:
            self._timing = request
            try:
                self._dispatch_untimed(method)
            finally:
                self._log_timing(request)

    def _log_timing(self, request: timing.RequestTiming) -> None:
        try:
            logger.info(
                "%s", request.log_line(f"{self.command} {self._route}", self._status)
            )
        except Exception:
            logger.debug("Could not log timing", exc_info=True)

    def _dispatch_untimed(self, method: str) -> None:
        target = split_target(self.path)
        if target is None:
            self._send_api(
                error_response(
                    400,
                    "bad_request",
                    "The request target must be a path starting with /.",
                )
            )
            return
        path, query = target
        found = self.hub.find_passthrough(path)
        matched_route = None
        if found is None and path.startswith(f"{API_PREFIX}/"):
            route, _, _ = self.hub.resolve_route(method, path[len(API_PREFIX) :])
            matched_route = route.path if route is not None else None
        raw_headers = list(self.headers.items())
        with self.hub.host_policy.admit(
            method,
            path,
            query,
            raw_headers,
            is_passthrough=found is not None,
            matched_route=matched_route,
        ) as admission:
            self._who = admission.who
            if admission.response is not None:
                self.close_connection = True
                self._send_api(admission.response)
                return
            self._serve(method, path, query, found, dict(raw_headers))

    def _serve(
        self,
        method: str,
        path: str,
        query: str,
        found: tuple[PassthroughHandler, dict[str, str], str] | None,
        headers: Mapping[str, str],
    ) -> None:
        self._sandboxed = found is not None
        if found is not None:
            self._route = "passthrough"
            passthrough, params, rest = found
            suffix = f"?{query}" if query else ""
            started = time.monotonic()
            passthrough(self, method, params, f"{rest}{suffix}")
            if (usage := self.hub.context.usage) is not None:
                # After the proxy returns: a turn's stream (or a live session) has ended.
                usage.record_playground(
                    method,
                    rest,
                    deployed="env" in params,
                    exit_code=0 if 0 < self._status < 400 else 1,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            return
        if path == API_PREFIX or path.startswith(f"{API_PREFIX}/"):
            body = self._read_body()
            if isinstance(body, ApiResponse):
                self.close_connection = True
                self._send_api(body)
                return
            response = self._call_route(method, path[len(API_PREFIX) :], query, body)
            response = self.hub.host_policy.post_process_route(
                self._route, query, response
            )
            if response.stream is not None:
                self._send_stream(response.content_type, response.stream)
            else:
                self._send_api(response)
        elif (
            host_response := self.hub.host_policy.handle_host_path(
                self.hub.context, method, path, query, headers
            )
        ) is not None:
            self._route = path
            self._send_api(host_response)
        elif method == "GET" and path == LOGO_PATH:
            self._send_logo(query)
        elif (
            method == "GET"
            and (ext_logo_name := parse_extension_logo_path(path)) is not None
        ):
            self._send_extension_logo(ext_logo_name, query)
        elif (
            method == "GET" and (ext_icon := parse_extension_icon_path(path)) is not None
        ):
            self._send_extension_icon(*ext_icon, query)
        elif method == "GET":
            self._send_static(path, query)
        else:
            self.close_connection = True
            self._send_api(
                error_response(
                    405, "method_not_allowed", f"{method} is not allowed here."
                )
            )

    def _read_body(self) -> bytes | ApiResponse:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return error_response(400, "bad_request", "Content-Length is not a number.")
        if length > MAX_BODY_BYTES:
            return error_response(
                413, "body_too_large", f"Bodies are limited to {MAX_BODY_BYTES} bytes."
            )
        return self.rfile.read(length) if length > 0 else b""

    def _call_route(self, method: str, path: str, query: str, body: bytes) -> ApiResponse:
        route, params, allowed_methods = self.hub.resolve_route(method, path)
        if route is not None and params is not None:
            self._route = route.path
            request = ApiRequest(
                self.hub.context,
                params,
                parse_qs(query),
                body,
                self.headers.get("Last-Event-ID", ""),
                records_usage=True,
            )
            try:
                with shared_extension_sets():
                    return route.handler(request)
            except ParamError as e:
                return error_response(400, "bad_param", str(e))
            except Exception:  # a broken route must answer, not drop the connection
                logger.exception("%s %s%s failed", method, API_PREFIX, path)
                return error_response(
                    500, "internal", "The route failed. See the hub log."
                )
        if allowed_methods:
            return error_response(
                405,
                "method_not_allowed",
                f"Use {', '.join(sorted(allowed_methods))} for {API_PREFIX}{path}.",
            )
        return error_response(404, "not_found", f"No route {method} {API_PREFIX}{path}.")

    def _send_api(self, response: ApiResponse) -> None:
        is_json = response.content_type.startswith("application/json")
        if not is_json:
            body = response.body.encode("utf-8")
        else:
            body = json.dumps(response.body, separators=(",", ":")).encode("utf-8")

        headers = list(response.headers)
        lowered = {name.lower(): value for name, value in headers}
        cache_control = NO_STORE
        no_store_header = "no-store" in lowered.get("cache-control", "").lower()

        if (
            self.command == "GET"
            and response.status == 200
            and is_json
            and not no_store_header
        ):
            cache_control = API_CACHE
            etag = lowered.get("etag")
            if etag is None:
                etag = f'"{hashlib.sha256(body).hexdigest()[:16]}"'
                headers.append(("ETag", etag))
            if "vary" not in lowered:
                headers.append(("Vary", "Accept-Encoding"))
                lowered["vary"] = "Accept-Encoding"
            if etag_matches(etag, self.headers.get("If-None-Match", "")):
                self._send(
                    304,
                    response.content_type,
                    b"",
                    cache_control=cache_control,
                    headers=headers,
                )
                return

        if (
            len(body) >= _MIN_GZIP_BYTES
            and is_json
            and "content-encoding" not in lowered
            and "gzip" in self.headers.get("Accept-Encoding", "")
        ):
            body = gzip.compress(body, compresslevel=1, mtime=0)
            headers.append(("Content-Encoding", "gzip"))
            if "vary" not in lowered:
                headers.append(("Vary", "Accept-Encoding"))

        self._send(
            response.status,
            response.content_type,
            body,
            cache_control=cache_control,
            headers=headers,
        )

    def _send_stream(self, content_type: str, chunks: Iterator[bytes]) -> None:
        # No Content-Length: the stream ends when the connection closes.
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for chunk in chunks:
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            logger.info("A stream reader went away.")
        finally:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()

    def _send_static(self, url_path: str, query: str) -> None:
        ui_dir = self.hub.ui_dir
        if ui_dir is None:
            self._send_text(404, f"No UI to serve. {no_ui_hint()}\n")
            return
        relative = unquote(url_path).lstrip("/") or INDEX_FILE
        target = (ui_dir / relative).resolve()
        if not target.is_relative_to(ui_dir):
            self._send_text(404, f"Not found: {url_path}\n")
            return
        if target.is_dir() and (target / INDEX_FILE).is_file():
            # A folder with a page of its own, such as the UI's `sample/`. Its
            # relative URLs resolve against the folder only with the slash.
            if not url_path.endswith("/"):
                suffix = f"?{query}" if query else ""
                location = f"/{quote(relative.strip('/'))}/{suffix}"
                self._send(
                    302,
                    "text/plain; charset=utf-8",
                    b"",
                    headers=[("Location", location)],
                )
                return
            target = target / INDEX_FILE
        if not target.is_file():
            self._send_text(404, f"Not found: {url_path}\n")
            return
        if target.name == INDEX_FILE:
            self._bundle = True
            self._send(
                200,
                "text/html; charset=utf-8",
                self.hub.host_policy.decorate_index_html(target.read_bytes()),
                cache_control=INDEX_CACHE,
            )
            return
        self._bundle = True
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        asset = self.hub.static_files.get(target, content_type)
        hashed = target.parent == ui_dir / HASHED_ASSETS_DIR
        headers = [("ETag", asset.etag), ("Vary", "Accept-Encoding")]
        cache = IMMUTABLE_CACHE if hashed else STATIC_CACHE
        if asset.matches(self.headers.get("If-None-Match", "")):
            self._send(304, content_type, b"", cache_control=cache, headers=headers)
            return
        body = asset.body
        if asset.gzipped is not None and "gzip" in self.headers.get(
            "Accept-Encoding", ""
        ):
            body = asset.gzipped
            headers.append(("Content-Encoding", "gzip"))
        self._send(200, content_type, body, cache_control=cache, headers=headers)

    def _send_logo(self, query: str) -> None:
        logo = self.hub.context.logo
        if logo is None:
            self._send_text(404, f"Not found: {LOGO_PATH}\n")
            return
        self._send_logo_asset(logo, query)

    def _send_extension_logo(self, ext_name: str, query: str) -> None:
        ctx = self.hub.context
        logo = resolve_extension_logo(
            ext_name,
            ctx.user_config_dir,
            ctx.project_dir,
            allow_project=(ctx.host == "local"),
        )
        if logo is None:
            self._send_text(404, f"Not found: {self.path}\n")
            return
        self._send_logo_asset(logo, query)

    def _send_extension_icon(
        self, ext_name: str, icon_id: str, dark: bool, query: str
    ) -> None:
        ctx = self.hub.context
        icon = resolve_extension_icon(
            ext_name,
            icon_id,
            ctx.user_config_dir,
            ctx.project_dir,
            dark=dark,
            allow_project=(ctx.host == "local"),
        )
        if icon is None:
            self._send_text(404, f"Not found: {self.path}\n")
            return
        self._send_logo_asset(icon, query)

    def _send_logo_asset(self, logo: Logo, query: str) -> None:
        # The URL the session or extensions list names carries the hash, so that one is kept for good.
        named = parse_qs(query).get("v") == [logo.digest]
        cache = IMMUTABLE_CACHE if named else STATIC_CACHE
        headers = [("ETag", logo.etag)]
        if logo.content_type == "image/svg+xml":
            # As a page it would run nothing, whatever the file holds.
            headers.append(("Content-Security-Policy", SVG_POLICY))
            self._own_policy = True
        found = StaticFile(logo.data, None, logo.etag)
        if found.matches(self.headers.get("If-None-Match", "")):
            self._send(304, logo.content_type, b"", cache_control=cache, headers=headers)
            return
        self._send(
            200, logo.content_type, logo.data, cache_control=cache, headers=headers
        )

    def _send_text(self, status: int, text: str) -> None:
        self._send(status, "text/plain; charset=utf-8", text.encode("utf-8"))

    def _send(
        self,
        status: int,
        content_type: str,
        body: bytes,
        cache_control: str = NO_STORE,
        headers: Sequence[tuple[str, str]] = (),
    ) -> None:
        try:
            self.send_response(HTTPStatus(status))
            self.send_header("Content-Type", content_type)
            if status not in (204, 304):
                self.send_header("Content-Length", str(len(body)))
            if not any(name.lower() == "cache-control" for name, _ in headers):
                self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("Client disconnected before response completed: %s", self.path)
