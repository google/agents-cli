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

"""Agent runtimes behind the hub: child processes and cloud targets via proxy.

agents-cli picks and starts each agent's runtime API server (`adk api_server`,
a custom runtime module, or a custom FastAPI app), never ADK Web's DevServer.
`HubServer` calls `mount(server)` once while it starts; this module mounts the
local reverse proxy at `RUNTIME_ROUTE` (`/api/v1/agents/{agent}/runtime`),
mounts the deployed reverse proxy at `DEPLOYED_RUNTIME_ROUTE`
(`/api/v1/agents/{agent}/envs/{env}/runtime`), and enriches
`GET /api/v1/info` with `runtimes[]` capability metadata (`X4`). No `/dev/*`
path is ever forwarded.
"""

from __future__ import annotations

import contextlib
import contextvars
import http.client
import io
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl, quote, urlencode
from weakref import WeakKeyDictionary

from google.agents.cli._credentials import current_person
from google.agents.cli.hub import timing
from google.agents.cli.hub.api import (
    DEPLOYED_RUNTIME_ROUTE,
    RUNTIME_ROUTE,
    ApiRequest,
    ApiResponse,
    Route,
)
from google.agents.cli.hub.runner import ParamError, name_param, resource_param
from google.agents.cli.hub.runtime.local import (
    LocalRuntimeManager,
    build_runtime_info_entry,
    make_local_proxy,
)
from google.agents.cli.hub.runtime.local.manager import (
    AgentNotFoundError,
    RuntimeNotRunningError,
    _http_get_json,
)

if TYPE_CHECKING:
    from google.agents.cli.hub.graph import RuntimeAppInfoResult
    from google.agents.cli.hub.runtime import remote
    from google.agents.cli.hub.server import HubServer

_DEPLOYED_HUB_QUERY_KEYS = ("project", "region", "catalog_project")
_MAX_TRACKED_DEPLOYED = 128
_BASE_INFO_HANDLERS: WeakKeyDictionary[Any, Any] = WeakKeyDictionary()
logger = logging.getLogger(__name__)


class _CaptureHandler:
    """Minimal in-memory `BaseHTTPRequestHandler` double for capability probes."""

    def __init__(self) -> None:
        self.headers = Message()
        self.headers["Accept"] = "application/json"
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.status = 500
        self.response_headers: dict[str, str] = {}
        self.close_connection = False

    def send_response(self, code: int | HTTPStatus, _message: str | None = None) -> None:
        self.status = int(code)

    def send_header(self, keyword: str, value: str) -> None:
        self.response_headers[keyword.lower()] = value

    def end_headers(self) -> None:
        return None


def _person_email() -> str:
    """Who this request is for on the team instance, else empty."""
    person = current_person()
    return person.email if person else ""


class _DeployedRuntimeCapabilities:
    """Tracks accessed deployed `(agent, env)` targets and probes capabilities (`X4`)."""

    def __init__(
        self,
        proxy: remote.RemoteRuntimeProxy,
        *,
        cache_seconds: float = 30.0,
        on_settled: Callable[[str], None] | None = None,
    ) -> None:
        self._proxy = proxy
        self._cache_seconds = cache_seconds
        self._on_settled = on_settled
        self._lock = threading.Lock()
        # Keyed by person too: on the team instance a probe result is theirs alone.
        self._targets: dict[tuple[str, str, str], str] = {}
        self._cache: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
        self._refreshing: set[tuple[str, str, str]] = set()

    def handle(
        self,
        handler: BaseHTTPRequestHandler,
        method: str,
        params: Mapping[str, str],
        rest_and_query: str,
    ) -> None:
        self._proxy.handle(handler, method, params, rest_and_query)
        # Skip tracking only when the proxy itself answered `not_deployed` (e.g. ?env=nonexistent);
        # legitimate upstream 404s from a reachable deployment still register the target.
        if getattr(handler, "_hub_error_code", None) == "not_deployed":
            return
        rejected_param = getattr(handler, "_hub_error_code", None) == "bad_param"
        with contextlib.suppress(ParamError):
            agent = name_param(params.get("agent", ""), "agent")
            env = name_param(params.get("env", ""), "env")
            _, _, raw_query = rest_and_query.partition("?")
            kept = [
                (k, v)
                for k, v in parse_qsl(raw_query, keep_blank_values=True)
                if v
                and not rejected_param
                and (
                    k == "resource"
                    or (k in _DEPLOYED_HUB_QUERY_KEYS and self._proxy.host != "remote")
                )
            ]
            hub_query = urlencode(kept)
            key = (_person_email(), agent, env)
            with self._lock:
                if (
                    len(self._targets) >= _MAX_TRACKED_DEPLOYED
                    and key not in self._targets
                ):
                    oldest = next(iter(self._targets))
                    self._targets.pop(oldest, None)
                    self._cache.pop(oldest, None)
                self._targets[key] = hub_query

    def _call_json(
        self,
        agent: str,
        env: str,
        path: str,
        hub_query: str,
        *,
        refresh: bool,
    ) -> tuple[int, Any]:
        query_parts = [hub_query] if hub_query else []
        if refresh:
            query_parts.append("refresh=1")
        suffix = f"?{'&'.join(query_parts)}" if query_parts else ""
        capture = _CaptureHandler()

        def invoke() -> None:
            timing.stop_collecting()
            self._proxy.handle(
                cast("BaseHTTPRequestHandler", capture),
                "GET",
                {"agent": agent, "env": env},
                f"{path}{suffix}",
            )

        contextvars.copy_context().run(invoke)
        raw = capture.wfile.getvalue()
        if not raw:
            return capture.status, None
        try:
            return capture.status, json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return capture.status, None

    def _fetch_entry(
        self,
        key: tuple[str, str, str],
        agent: str,
        env: str,
        hub_query: str,
        *,
        refresh: bool,
    ) -> dict[str, Any]:
        status, openapi = self._call_json(
            agent, env, "/openapi.json", hub_query, refresh=refresh
        )
        if status != 200 or not isinstance(openapi, dict):
            reachable_no_openapi = False
            if 400 <= status < 500:
                list_status, _ = self._call_json(
                    agent, env, "/list-apps", hub_query, refresh=False
                )
                reachable_no_openapi = list_status == 200
            entry = build_runtime_info_entry(
                agent,
                env=env,
                openapi=None,
                allow_debug_trace=False,
                reachable_without_openapi=reachable_no_openapi,
            )
        else:
            v_status, version_payload = self._call_json(
                agent, env, "/version", hub_query, refresh=False
            )
            if v_status != 200:
                version_payload = None
            entry = build_runtime_info_entry(
                agent,
                env=env,
                openapi=openapi,
                version_payload=version_payload,
                allow_debug_trace=False,
            )
        now = time.monotonic()
        with self._lock:
            # Never re-insert a cache entry for a target evicted while this probe was in flight.
            if key in self._targets:
                self._cache[key] = (now, dict(entry))
        return entry

    def _refresh_background(
        self,
        key: tuple[str, str, str],
        agent: str,
        env: str,
        hub_query: str,
    ) -> None:
        with self._lock:
            if key in self._refreshing:
                return
            self._refreshing.add(key)
        ctx = contextvars.copy_context()

        def run() -> None:
            settled = False
            try:
                ctx.run(self._fetch_entry, key, agent, env, hub_query, refresh=False)
                settled = True
            except Exception:
                logger.debug(
                    "Background deployed runtime probe failed for %s (%s)",
                    agent,
                    env,
                    exc_info=True,
                )
            finally:
                with self._lock:
                    self._refreshing.discard(key)
            if settled and self._on_settled is not None:
                self._on_settled(agent)

        threading.Thread(target=run, daemon=True, name="deployed-info-probe").start()

    def _probe_one(
        self, agent: str, env: str, hub_query: str, *, refresh: bool
    ) -> dict[str, Any]:
        key = (_person_email(), agent, env)
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
        if not refresh:
            if cached is not None:
                if (now - cached[0]) >= self._cache_seconds:
                    self._refresh_background(key, agent, env, hub_query)
                return dict(cached[1])
            # Never block a cached `GET /api/v1/info` on cold remote HTTP probes:
            # kick off one deduplicated background probe and return a pending placeholder now.
            self._refresh_background(key, agent, env, hub_query)
            entry = build_runtime_info_entry(
                agent, env=env, openapi=None, allow_debug_trace=False
            )
            entry["pending"] = True
            return entry
        return self._fetch_entry(key, agent, env, hub_query, refresh=refresh)

    def list_runtime_info(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            targets = sorted(self._targets.items())
        email = _person_email()
        owned = [
            (agent, env, hub_query)
            for (owner, agent, env), hub_query in targets
            if owner == email
        ]
        if not owned:
            return []
        if not refresh or len(owned) == 1:
            return [
                self._probe_one(agent, env, hub_query, refresh=refresh)
                for agent, env, hub_query in owned
            ]
        with ThreadPoolExecutor(max_workers=min(4, len(owned))) as pool:
            futures = [
                pool.submit(
                    lambda ctx, a, e, q: ctx.run(self._probe_one, a, e, q, refresh=True),
                    contextvars.copy_context(),
                    agent,
                    env,
                    hub_query,
                )
                for agent, env, hub_query in owned
            ]
            return [f.result() for f in futures]


def _wrap_info_route(
    route: Route,
    manager: LocalRuntimeManager,
    deployed: _DeployedRuntimeCapabilities,
) -> Route:
    base_handler = _BASE_INFO_HANDLERS.get(route.handler, route.handler)

    def get_info_with_runtimes(request: ApiRequest) -> ApiResponse:
        response = base_handler(request)
        if response.status != 200 or not isinstance(response.body, dict):
            return response
        refresh = request.query.get("refresh", [""])[0] in ("1", "true")
        local_entries = manager.list_runtime_info(refresh=refresh)
        deployed_entries = deployed.list_runtime_info(refresh=refresh)
        seen_deployed = {(e.get("agent"), e.get("env")) for e in deployed_entries}
        prior = [
            entry
            for entry in (response.body.get("runtimes") or ())
            if isinstance(entry, dict)
            and "env" in entry
            and (entry.get("agent"), entry.get("env")) not in seen_deployed
        ]
        body = {
            **response.body,
            "runtimes": [*local_entries, *deployed_entries, *prior],
        }
        return ApiResponse(200, body)

    _BASE_INFO_HANDLERS[get_info_with_runtimes] = base_handler
    return Route(route.method, route.path, get_info_with_runtimes)


def _pick_runtime_app_name(apps: Any, agent: str) -> str:
    if isinstance(apps, list):
        names = [a for a in apps if isinstance(a, str) and a]
        if agent in names:
            return agent
        if names:
            return names[0]
    return agent


def _call_remote_runtime_json(
    remote_proxy: remote.RemoteRuntimeProxy,
    agent: str,
    env: str,
    path: str,
    query_pairs: list[tuple[str, str]],
) -> RuntimeAppInfoResult:
    suffix = f"?{urlencode(query_pairs)}" if query_pairs else ""
    capture = _CaptureHandler()

    def invoke() -> None:
        timing.stop_collecting()
        remote_proxy.handle(
            cast("BaseHTTPRequestHandler", capture),
            "GET",
            {"agent": agent, "env": env},
            f"{path}{suffix}",
        )

    contextvars.copy_context().run(invoke)
    err_code = str(getattr(capture, "_hub_error_code", "") or "")
    raw = capture.wfile.getvalue()
    if not raw:
        return capture.status, None, err_code
    try:
        return capture.status, json.loads(raw.decode("utf-8")), err_code
    except (UnicodeDecodeError, ValueError):
        return capture.status, raw.decode("utf-8", errors="replace"), err_code


def _make_runtime_app_info_fetcher(
    manager: LocalRuntimeManager,
    remote_proxy: remote.RemoteRuntimeProxy,
):
    def fetch_app_info(
        agent: str,
        *,
        env: str | None = None,
        repo: str | None = None,
        project: str | None = None,
        region: str | None = None,
        catalog_project: str | None = None,
        resource: str | None = None,
        refresh: bool = False,
    ) -> RuntimeAppInfoResult:
        if env is None or env.lower() == "local":
            try:
                with manager.lease(agent, repo) as endpoint:
                    apps_status, apps_body = _http_get_json(
                        endpoint.port, "/list-apps", endpoint.token, timeout=5.0
                    )
                    app_name = (
                        _pick_runtime_app_name(apps_body, agent)
                        if apps_status == 200
                        else agent
                    )
                    app_path = f"/apps/{quote(app_name, safe='')}/app-info"
                    status, body = _http_get_json(
                        endpoint.port, app_path, endpoint.token, timeout=10.0
                    )
                    return status, body, ""
            except AgentNotFoundError as exc:
                return (
                    404,
                    {"error": {"code": "not_deployed", "message": str(exc)}},
                    "not_deployed",
                )
            except (RuntimeNotRunningError, OSError, http.client.HTTPException) as exc:
                return (
                    503,
                    {"error": {"code": "runtime_not_running", "message": str(exc)}},
                    "runtime_not_running",
                )

        query_pairs: list[tuple[str, str]] = []
        if project:
            query_pairs.append(("project", project))
        if region:
            query_pairs.append(("region", region))
        if catalog_project:
            query_pairs.append(("catalog_project", catalog_project))
        if resource:
            query_pairs.append(("resource", resource))
        if refresh:
            query_pairs.append(("refresh", "1"))

        apps_status, apps_body, apps_err = _call_remote_runtime_json(
            remote_proxy, agent, env, "/list-apps", query_pairs
        )
        if apps_status in (401, 403, 501, 502, 503) or apps_err == "not_deployed":
            return apps_status, apps_body, apps_err
        app_name = (
            _pick_runtime_app_name(apps_body, agent) if apps_status == 200 else agent
        )
        app_path = f"/apps/{quote(app_name, safe='')}/app-info"
        return _call_remote_runtime_json(remote_proxy, agent, env, app_path, query_pairs)

    return fetch_app_info


def _wrap_graph_route(
    route: Route,
    manager: LocalRuntimeManager,
    remote_proxy: remote.RemoteRuntimeProxy,
) -> Route:
    fetcher = _make_runtime_app_info_fetcher(manager, remote_proxy)

    def get_graph_with_runtimes(request: ApiRequest) -> ApiResponse:
        from google.agents.cli.hub.graph import resolve_agent_graph

        agent = name_param(request.params["agent"], "agent")
        resource_vals = request.query.get("resource")
        parsed_resource = (
            resource_param(resource_vals[0], "resource") if resource_vals else None
        )
        return resolve_agent_graph(
            request.context,
            agent,
            env=request.query_name("env"),
            repo=request.repo,
            project=request.query_name("project"),
            region=request.query_name("region"),
            catalog_project=request.query_name("catalog_project"),
            resource=parsed_resource,
            refresh=request.is_refresh,
            runtime_fetcher=fetcher,
        )

    return Route(route.method, route.path, get_graph_with_runtimes)


def mount(
    server: HubServer,
    *,
    remote_transport: remote.RemoteTransport | None = None,
) -> LocalRuntimeManager:
    """Attach local (`R1`) and deployed (`R2`) runtime proxies and `/info` hook."""
    # Lazy import avoids an import cycle (`hub.server` -> `hub.runtime` -> `remote` -> `hub.server`).
    from google.agents.cli.hub.runtime import remote

    manager = LocalRuntimeManager(server.context)
    server.mount_passthrough(RUNTIME_ROUTE, make_local_proxy(manager))
    server.on_close(manager.close)

    remote_proxy = remote.mount(server, transport=remote_transport)
    activity = server.context.activity
    deployed = _DeployedRuntimeCapabilities(
        remote_proxy,
        cache_seconds=manager.config.probe_cache_seconds,
        on_settled=(
            (
                lambda agent, feed=activity: feed.emit_invalidated(
                    ("info",), agents=(agent,)
                )
            )
            if activity is not None
            else None
        ),
    )
    server.mount_passthrough(DEPLOYED_RUNTIME_ROUTE, deployed.handle)

    server.routes = tuple(
        _wrap_info_route(route, manager, deployed)
        if (route.method == "GET" and route.path == "/info")
        else _wrap_graph_route(route, manager, remote_proxy)
        if (route.method == "GET" and route.path == "/agents/{agent}/graph")
        else route
        for route in server.routes
    )
    return manager
