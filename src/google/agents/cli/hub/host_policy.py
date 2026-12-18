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

"""Host admission policy (`HostPolicy`) and the local-hub adapter (`LocalHost`).

`HubServer` delegates host-specific decisions through `HostPolicy`. `LocalHost`
serves one person on loopback; optional remote team policies plug in through
the optional internal loader when bundled.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Literal, Protocol, cast

from google.agents.cli import _where
from google.agents.cli.extension._hook_dispatch import HOST_ENV
from google.agents.cli.hub.api import (
    API_PREFIX,
    ApiResponse,
    HubContext,
    Route,
    error_response,
)
from google.agents.cli.hub.instance import IdleTimer
from google.agents.cli.hub.onboarding import read_onboarding_completed

ENV_HOST = HOST_ENV
# What the person runs on their own machine to do what a remote host refuses.
OPEN_LOCALLY = "agents-cli hub serve"

# Answers one request under a mounted path by writing to the handler itself, so
# it can stream (SSE) and forward bodies. Called with the request handler, the
# method, the `{name}` values of the mounted path, and the rest of the path
# after it, query included.
PassthroughHandler = Callable[[BaseHTTPRequestHandler, str, Mapping[str, str], str], None]
PassthroughEntry = tuple[tuple[str, ...], PassthroughHandler]
HeaderInput = Mapping[str, str] | Sequence[tuple[str, str]]

_HEALTH_PATH = f"{API_PREFIX}/health"
# Tells the UI it is served by a hub and where the API is
# (ui/src/services/hub/config.ts reads it).
HUB_META_TAG = f'<meta name="agents-cli-hub" content="{API_PREFIX}">'
# Set on the team instance only: it has no local activity feed, so the UI asks for none.
HUB_REMOTE_META_TAG = '<meta name="agents-cli-hub-host" content="remote">'
SKIP_ONBOARDING_ENV = "ACC_SKIP_ONBOARDING"
HUB_SKIP_ONBOARDING_META_TAG = '<meta name="agents-cli-hub-onboarding" content="skip">'
# A custom header makes a browser preflight a cross-site request, which this hub never
# allows. Sent by the UI's client on local `/api/v1` GETs (a plain `<img>` or link can't).
CLIENT_HEADER = "X-ACC-Client"
# Local `/api/v1` GET routes that run neither a runtime nor extension hooks and must
# stay reachable without a custom header: health probes, bootstrap reads typed in the
# address bar, SSE streams, and job file reads. Every other `/api/v1` GET route and
# non-WebSocket runtime passthrough requires `X-ACC-Client: 1` by default, so a newly
# added hook-bearing route is protected automatically.
CLIENT_HEADER_EXEMPT_GET_ROUTES = frozenset(
    {
        "/health",
        "/info",
        "/session",
        "/stream",
        "/jobs/{job_id}",
        "/jobs/{job_id}/events",
    }
)
NO_FRAMING_POLICY = "frame-ancestors 'none'"
SANDBOX_POLICY = f"sandbox; default-src 'none'; {NO_FRAMING_POLICY}"

# Strict: no userinfo, path or default port; ASCII digits without a leading zero.
_LOOPBACK_HOST = re.compile(r"(localhost|127\.0\.0\.1|\[::1\]):[1-9][0-9]{0,4}", re.ASCII)
_UNSET = object()


@dataclass(frozen=True)
class Admission:
    """Outcome of `HostPolicy.admit`: a short-circuit response, or permission to serve."""

    response: ApiResponse | None = None
    # Who the access log names (the IAP email on the team instance, empty locally).
    who: str = ""


class HostPolicy(Protocol):
    """Host-specific admission, routing, response framing, and HTML metadata."""

    @property
    def host_kind(self) -> Literal["local", "remote"]: ...

    def configure_server(
        self,
        routes: Sequence[Route],
        passthroughs: Sequence[PassthroughEntry],
        *,
        context: HubContext,
        port: int,
    ) -> tuple[tuple[Route, ...], list[PassthroughEntry]]:
        """Adjust routes and passthroughs once after `HubServer` binds `port`."""
        ...

    def admit(
        self,
        method: str,
        path: str,
        query: str,
        headers: HeaderInput,
        *,
        is_passthrough: bool = False,
        matched_route: str | None = None,
    ) -> AbstractContextManager[Admission]:
        """Authorize a request and hold its host request scope around dispatch."""
        ...

    def handle_host_path(
        self,
        context: HubContext,
        method: str,
        path: str,
        query: str,
        headers: Mapping[str, str],
    ) -> ApiResponse | None:
        """Answer a host-owned non-API path after admission, or return None."""
        ...

    def post_process_route(
        self,
        route_pattern: str,
        query: str,
        response: ApiResponse,
    ) -> ApiResponse:
        """Transform an `/api/v1` route response before sending."""
        ...

    def security_headers(
        self,
        *,
        is_bundle: bool,
        is_passthrough: bool,
        has_own_policy: bool,
    ) -> Sequence[tuple[str, str]]:
        """Response security headers (CSP, framing) for this response class."""
        ...

    def decorate_index_html(self, html: bytes) -> bytes:
        """Inject host `<meta>` tags into `index.html`."""
        ...


def _header_pairs(headers: HeaderInput) -> list[tuple[str, str]]:
    """Normalize a header mapping or `(name, value)` sequence to a list of pairs."""
    if isinstance(headers, Mapping):
        return [(str(k), str(v)) for k, v in headers.items()]
    return list(headers)


def header_dict(headers: HeaderInput) -> dict[str, str]:
    """Collapse a header mapping or `(name, value)` sequence to a plain dict."""
    if isinstance(headers, Mapping):
        return {str(k): str(v) for k, v in headers.items()}
    return dict(headers)


def with_hub_meta(
    index_html: bytes,
    *,
    remote: bool = False,
    user_config_dir: Path | None = None,
) -> bytes:
    """`index.html` with the hub's meta tag, plus the remote-host tag on the team instance
    and the skip-onboarding tags when `ACC_SKIP_ONBOARDING=1` or a local onboarding marker exists."""
    page = index_html.decode("utf-8")
    if "</head>" not in page:
        return index_html
    tags = f"  {HUB_META_TAG}\n" + (f"  {HUB_REMOTE_META_TAG}\n" if remote else "")
    completed = (
        False
        if remote or user_config_dir is None
        else read_onboarding_completed(user_config_dir)
    )
    if os.environ.get(SKIP_ONBOARDING_ENV) == "1" or completed:
        tags += f"  {HUB_SKIP_ONBOARDING_META_TAG}\n"
    return page.replace("</head>", f"{tags}  </head>", 1).encode("utf-8")


class LocalHost:
    """`HostPolicy` for one person's local hub on loopback."""

    host_kind: Literal["local"] = "local"

    def __init__(
        self,
        *,
        port: int | None = None,
        workstation_host: str | object | None = _UNSET,
        idle: IdleTimer | Callable[[], IdleTimer] | None = None,
        user_config_dir: Path | None = None,
    ) -> None:
        self._port = port
        self._user_config_dir = user_config_dir
        # Read once, at start: a hub keeps the workstation it began on.
        self.workstation_host: str | None = (
            _where.workstation_host()
            if workstation_host is _UNSET
            else cast(str | None, workstation_host)
        )
        self._idle = idle

    def origin_for_host(self, host: str) -> str | None:
        """The one `Origin` a page served under `host` may send; None when `host` is refused.

        Any port on a loopback name (VS Code and `ssh -L` remap ports), and the Cloud
        Workstations name for this port when `$WEB_HOST` was set at start.
        """
        host = host.lower()
        if _LOOPBACK_HOST.fullmatch(host) and 0 < int(host.rpartition(":")[2]) <= 65535:
            return f"http://{host}"
        if (
            self.workstation_host
            and self._port is not None
            and host == _where.workstation_host_for(self._port, self.workstation_host)
        ):
            return f"https://{host}"
        return None

    def configure_server(
        self,
        routes: Sequence[Route],
        passthroughs: Sequence[PassthroughEntry],
        *,
        context: HubContext,
        port: int,
    ) -> tuple[tuple[Route, ...], list[PassthroughEntry]]:
        self._port = port
        self._user_config_dir = context.user_config_dir
        return tuple(routes), list(passthroughs)

    @contextmanager
    def admit(
        self,
        method: str,
        path: str,
        query: str,
        headers: HeaderInput,
        *,
        is_passthrough: bool = False,
        matched_route: str | None = None,
    ) -> Iterator[Admission]:
        refusal = self._check(
            method,
            path,
            headers,
            is_passthrough=is_passthrough,
            matched_route=matched_route,
        )
        if refusal is not None:
            yield Admission(response=refusal)
            return
        if path.startswith(f"{API_PREFIX}/") and not (
            method == "GET" and path == _HEALTH_PATH
        ):
            self._record_activity()
        yield Admission()

    def _check(
        self,
        method: str,
        path: str,
        headers: HeaderInput,
        *,
        is_passthrough: bool,
        matched_route: str | None,
    ) -> ApiResponse | None:
        pairs = _header_pairs(headers)
        hosts = [value for name, value in pairs if name.lower() == "host"]
        # Two Hosts could be read differently by a proxy and by us.
        if len(hosts) > 1:
            return error_response(400, "bad_request", "Send one Host header.")
        host = hosts[0] if hosts else ""
        expected = self.origin_for_host(host)
        if expected is None:
            return error_response(
                403,
                "forbidden_host",
                f"The hub answers only to localhost, 127.0.0.1 or [::1] on a port, not {host!r}.",
            )
        # First value wins, matching `http.client.HTTPMessage.get` (used by `is_websocket_upgrade`).
        lowered: dict[str, str] = {}
        for name, value in pairs:
            lowered.setdefault(name.lower(), value)
        origin = lowered.get("origin")
        if origin is not None and origin.lower() != expected:
            return error_response(
                403, "forbidden_origin", "Cross-site requests to the hub are refused."
            )
        # A cross-site <img> or link sends no `Origin` on GET, and a GET of a runtime path starts that agent.
        fetch_site = lowered.get("sec-fetch-site")
        if (
            fetch_site is not None
            and fetch_site.lower() not in ("same-origin", "none")
            and (path == API_PREFIX or path.startswith(f"{API_PREFIX}/"))
        ):
            return error_response(
                403, "forbidden_origin", "Cross-site requests to the hub are refused."
            )
        if method == "GET" and _needs_client_header(
            path,
            lowered,
            is_passthrough=is_passthrough,
            matched_route=matched_route,
        ):
            if lowered.get(CLIENT_HEADER.lower()) != "1":
                return error_response(
                    403, "forbidden_origin", f"Send {CLIENT_HEADER}: 1 on this read."
                )
        return None

    def _record_activity(self) -> None:
        if self._idle is None:
            return
        timer = self._idle if isinstance(self._idle, IdleTimer) else self._idle()
        timer.activity()

    def handle_host_path(
        self,
        context: HubContext,
        method: str,
        path: str,
        query: str,
        headers: Mapping[str, str],
    ) -> ApiResponse | None:
        return None

    def post_process_route(
        self,
        route_pattern: str,
        query: str,
        response: ApiResponse,
    ) -> ApiResponse:
        return response

    def security_headers(
        self,
        *,
        is_bundle: bool,
        is_passthrough: bool,
        has_own_policy: bool,
    ) -> Sequence[tuple[str, str]]:
        if is_bundle:
            # A hostile site must not frame the page.
            return (
                ("Content-Security-Policy", NO_FRAMING_POLICY),
                ("X-Frame-Options", "DENY"),
            )
        if has_own_policy:
            return ()
        # Anything but the bundle, an agent's reply or an artifact as a document must run
        # nothing in the hub's origin.
        return (("Content-Security-Policy", SANDBOX_POLICY),)

    def decorate_index_html(self, html: bytes) -> bytes:
        return with_hub_meta(html, remote=False, user_config_dir=self._user_config_dir)


def _needs_client_header(
    path: str,
    lowered_headers: Mapping[str, str],
    *,
    is_passthrough: bool,
    matched_route: str | None,
) -> bool:
    """Whether a local `/api/v1` GET needs `X-ACC-Client: 1`."""
    if not path.startswith(f"{API_PREFIX}/"):
        return False
    if is_passthrough:
        # Browsers cannot attach custom headers to WebSocket handshakes; Origin guards them.
        return lowered_headers.get("upgrade", "").strip().lower() != "websocket"
    return (
        matched_route is not None and matched_route not in CLIENT_HEADER_EXEMPT_GET_ROUTES
    )
