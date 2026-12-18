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

"""Deployed runtime reverse proxy at `/api/v1/agents/{agent}/envs/{env}/runtime/*`.

Resolves `(agent, env)` through `agents-cli deployments revisions --json` (cached
briefly via `HubCache`), attaches the signed-in person's credentials, and
streams ADK runtime calls to Vertex AI Agent Runtime or IAM-protected Cloud Run:

Which token goes to which host is decided by `_agent_transport.auth_headers`,
the same rules `agents-cli run --url` follows:

- Agent Runtime passthrough (`/reasoningEngines/v1/<resource>/api/*`): uses the
  viewer's OAuth access token plus `x-goog-user-project`.
- Agent Runtime legacy `:streamQuery`-only engines: chat streams `:streamQuery`
  in process through the shared transport (`legacy.py`).
- Cloud Run (`--no-allow-unauthenticated` IAM invoker): uses `creds.id_token`
  from the viewer's user ADC refresh flow, falling back locally to
  `gcloud auth print-identity-token` (cached until JWT `exp` minus skew) when
  user ADC yields no ID token, without invoking VM metadata service accounts. It
  goes in `X-Serverless-Authorization`; Cloud Run
  verifies it and passes it on without its signature (the unsigned claims email,
  sub and aud still reach the agent). On the team instance off Cloud Run it is
  the person's sign-in ID token, sent only to a `*.run.app` service that the
  Cloud Run Admin API reports in one of the team's home projects. Anyone who
  intercepts it can replay it until it expires (1 hour). Its `aud` is the team's
  OAuth client id, which Cloud Run accepts only from a service that lists it as
  a custom audience; otherwise Cloud Run answers 401 and the hub answers
  `403 cloud_run_audience_missing` with the `gcloud` command that adds it.
  Cloud Run services behind Identity-Aware Proxy
  (`x-goog-iap-generated-response: true`) answer `501 not_supported`.

On the team instance running on Cloud Run, both targets are called as the
instance's own service account instead, after IAM confirms with the person's
own access token that they may call the agent (`instance.py`): the same
endpoint rules apply, the agent sees the instance as its caller, and every call
writes an audit line naming the person and the identity used. An agent that
refuses the instance's token answers `502 instance_not_authorized` with the
`gcloud` grant it lacks.

Chat runs over the protocol the deployment serves (`protocols` in its revisions
doc or agents-list row): A2A when it serves A2A and not ADK, else ADK. A
`?protocol=adk|a2a` query picks one explicitly. Over A2A the browser still
speaks the ADK routes: sessions are kept by the hub as A2A context ids and
`POST /run_sse` streams the agent's A2A reply as ADK event JSON, the way
`agents-cli run --mode a2a` reads it (`a2a.py`). Other paths pass through.

On the team instance, whatever the chat protocol, the proxy forwards only an
allowlist: session create bound to the caller's own user id
(`POST /apps/<app>/users/<chat_user_id>/sessions[/<id>]`), the reads `GET /apps`,
`GET /apps/<app>/app-info`, `GET /list-apps`, `GET /version` and
`GET /openapi.json`, `GET` of the agent card (`/.well-known/agent-card.json` or
`/a2a/<app>/.well-known/agent-card.json`) and the chat POSTs. Anything else is
`404`: raw A2A routes such as `/tasks` would serve every person as the same
anonymous caller. `?protocol=adk` there needs a deployment that lists `adk`.

`/dev/*`, `/debug/trace/*`, session-store reads/mutations (`GET`/`PATCH`/`DELETE`
on `.../sessions[/{id}]`, `.../artifacts`, non-create `:query`), and
deploy/rollback writes are never forwarded.

A WebSocket upgrade of `/run_live` goes to `runtime/live.py` with the same
deployment, credentials and endpoint rules, for Cloud Run only: the `wss://`
host of the service's own `uri` with the ID token. An Agent Runtime target is
refused (`4501`) for now. On the team instance its `user_id` must be the
caller's own, a person may have `_MAX_LIVE_SESSIONS_PER_PERSON` open (`4429`),
and every session ends with an audit line.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import math
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit

import click

from google.agents.cli._agent_transport import (
    CLI_USER_ID,
    SERVERLESS_AUTHORIZATION,
    AgentCredentials,
    UntrustedEndpointError,
    auth_headers,
)
from google.agents.cli._credentials import (
    ID_TOKEN_SKEW_SECONDS,
    SIGN_IN_COMMAND,
    NotSignedInError,
    current_person,
)
from google.agents.cli._gcp_client import CLOUD_RUN_API_BASE
from google.agents.cli._json_output import ErrorCode
from google.agents.cli._modes import MODE_A2A, MODE_ADK
from google.agents.cli._remote import (
    CLOUD_RUN_SERVICE_PATTERN,
    REGION_PATTERN,
    build_agent_runtime_passthrough_url,
    http_to_ws_url,
    is_agent_runtime_url,
    is_legacy_agent_runtime_url,
    parse_agent_runtime_service_url,
    validate_agent_runtime_url,
)
from google.agents.cli._runner import run_resolved
from google.agents.cli._targets import target_supports
from google.agents.cli._tools import ToolNotExecutableError, ToolNotFoundError
from google.agents.cli.hub.api import (
    DEPLOYED_RUNTIME_ROUTE,
    ApiResponse,
    HubContext,
    cli_error_code,
    cli_response,
    error_response,
)
from google.agents.cli.hub.executor import AgentsListOp
from google.agents.cli.hub.fleet import REGISTERED_NO_RECORD
from google.agents.cli.hub.host_policy import OPEN_LOCALLY
from google.agents.cli.hub.record_check import (
    PROJECT_ID,
    PROJECT_ID_OR_NUMBER_PATTERN,
    record_protocols,
)
from google.agents.cli.hub.remote import RESOURCE_MANAGER_PROJECTS
from google.agents.cli.hub.row_state import is_unlisted_row
from google.agents.cli.hub.runner import (
    ParamError,
    name_param,
    resource_param,
    seeded_project_ids,
)
from google.agents.cli.hub.runtime.a2a import (
    choose_chat_protocol,
    handle_a2a_runtime_request,
)
from google.agents.cli.hub.runtime.live import (
    LIVE_PATH,
    LiveConnection,
    LiveConnector,
    LiveEnd,
    LiveQuery,
    LiveUpstream,
    LiveUpstreamError,
    connect_upstream,
    is_websocket_upgrade,
    serve_live,
)
from google.agents.cli.hub.runtime.local._probe import (
    ADK_CHAT_REQUIRED_ROUTES,
    build_runtime_info_entry,
    has_adk_chat_routes,
)
from google.agents.cli.hub.runtime.remote.instance import (
    AccessCheck,
    InstanceTokenError,
    InstanceTokens,
    MetadataTokens,
    calls_as_instance,
    instance_refusal,
)
from google.agents.cli.hub.runtime.remote.legacy import (
    handle_legacy_runtime_request,
    is_legacy_passthrough_rejection,
    is_legacy_source_passthrough_rejection,
    is_legacy_stream_query_engine_spec,
)
from google.agents.cli.hub.runtime.remote.transport import (
    BodyTooLargeError,
    RemoteTransport,
    UpstreamResponse,
    requests_transport,
)
from google.agents.cli.hub.server import MAX_BODY_BYTES

if TYPE_CHECKING:
    from google.agents.cli.hub.server import HubServer

logger = logging.getLogger(__name__)

_RESOLVE_CACHE_SECONDS = 300.0
_GCLOUD_ID_TOKEN_TIMEOUT_SECONDS = 10
_GCLOUD_ID_TOKEN_FALLBACK_TTL_SECONDS = 300
_GCLOUD_ID_TOKEN_MAX_TTL_SECONDS = 3600
_SERVICE_ACCOUNT_DOMAIN = ".gserviceaccount.com"
_PROJECT_LOOKUP_MAX_BYTES = 64 * 1024
_ENGINE_SPEC_MAX_BYTES = 256 * 1024
_ENGINE_SPEC_TIMEOUT_SECONDS = 15.0
_ADK_COMPAT_CACHE_SECONDS = 60.0
_ADK_COMPAT_PROBE_TIMEOUT_SECONDS = 10.0
_MAX_ADK_COMPAT_CACHE = 256
# Live sessions one person may have open at once on the team instance.
_MAX_LIVE_SESSIONS_PER_PERSON = 2
_HUB_QUERY_KEYS = frozenset(
    {"project", "region", "catalog_project", "resource", "refresh", "protocol"}
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# A canonical project id or number: nothing a header could carry.
_RESOURCE_COORDS_RE = re.compile(
    rf"^projects/{PROJECT_ID_OR_NUMBER_PATTERN}/locations/({REGION_PATTERN})/"
    rf"(?:reasoningEngines/[0-9]+|services/{CLOUD_RUN_SERVICE_PATTERN})\Z"
)
# Only the Cloud Run Admin API's `uri` for a service in a home project is trusted
# with a person's ID token; a catalog record's free-form `url` is not.
_ENDPOINT_FROM_SERVICE = "service_uri"
# Lowercase only, no userinfo, port, backslash or path: anything else could make
# the URL parser and the HTTP client disagree about the host.
_RUN_APP_ENDPOINT_RE = re.compile(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.run\.app/?")


@dataclass(frozen=True)
class _CachedIdToken:
    generation: int
    token: str
    expires_at: float


@dataclass(frozen=True)
class _JwtClaims:
    exp: float | None
    email: str | None


class _GcloudIdTokenCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entry: _CachedIdToken | None = None

    def get(self, generation: int) -> str | None:
        with self._lock:
            return self._valid_locked(generation)

    def get_or_mint(
        self,
        generation: int,
        *,
        expected_email: str | None,
        force_refresh: bool = False,
    ) -> str | None:
        """Cache hits assume `generation` advances whenever the ADC identity changes."""
        expected = expected_email.strip().lower() if expected_email else None
        if expected and expected.endswith(_SERVICE_ACCOUNT_DOMAIN):
            logger.warning("Refusing service account identity for local Cloud Run proxy")
            return None
        with self._lock:
            if force_refresh:
                self._entry = None
            else:
                cached = self._valid_locked(generation)
                if cached is not None:
                    return cached
            token = _mint_local_gcloud_id_token(account=expected)
            if not token:
                return None
            expires_at = _gcloud_token_expires_at(
                _jwt_claims(token), expected, time.time()
            )
            if expires_at is None:
                return None
            self._entry = _CachedIdToken(
                generation=generation,
                token=token,
                expires_at=expires_at,
            )
            return token

    def _valid_locked(self, generation: int) -> str | None:
        entry = self._entry
        if (
            entry is not None
            and entry.generation == generation
            and entry.expires_at > time.time()
        ):
            return entry.token
        return None


@dataclass(frozen=True)
class _ResolvedTarget:
    agent: str
    env: str
    target: str
    project: str
    region: str
    resource: str
    endpoint: str | None = None
    endpoint_from_service: bool = False
    # What the deployment serves (`adk`, `a2a`); empty when unknown.
    protocols: tuple[str, ...] = ()
    app_name: str | None = None


@dataclass(frozen=True)
class _Upstream:
    """Where a deployment's runtime lives and the headers that reach it as the person."""

    base_url: str
    headers: dict[str, str]
    # The headers carry the team instance's own token, not the person's.
    as_instance: bool = False


@dataclass
class _Call:
    """What one request's audit line names, filled in while it is served (team instance)."""

    agent: str = ""
    env: str = ""
    target: str = ""
    # The status the browser got, and the hub's error code when the hub answered.
    status: int = 0
    code: str = ""
    # A live session writes its own line when it ends.
    live: bool = False


_current_call: ContextVar[_Call | None] = ContextVar("acc_runtime_call", default=None)


def _note_call(**fields: Any) -> None:
    call = _current_call.get()
    if call is not None:
        for name, value in fields.items():
            setattr(call, name, value)


class _Refused(Exception):
    """The viewer has no credential for this call; carries the hub's answer."""

    def __init__(self, response: ApiResponse) -> None:
        super().__init__(response.status)
        self.response = response


class _ViewerCredentials:
    """The signed-in person's tokens, for one deployment's project."""

    def __init__(
        self,
        proxy: RemoteRuntimeProxy,
        project: str,
        *,
        force_refresh: bool = False,
    ) -> None:
        self._proxy = proxy
        self._project = project
        self._force_refresh = force_refresh

    def access_token(self) -> str:
        return _or_refuse(
            self._proxy._viewer_access_token(
                self._project, force_refresh=self._force_refresh
            )
        )

    def id_token(self, audience: str) -> str:
        # A user's ID token has a fixed audience (their OAuth client), so `audience` goes unused.
        del audience
        return _or_refuse(
            self._proxy._viewer_cloud_run_id_token(
                self._project, force_refresh=self._force_refresh
            )
        )


class _InstanceCredentials:
    """The team instance's own tokens, for a call the person's access was checked for."""

    def __init__(self, tokens: InstanceTokens) -> None:
        self._tokens = tokens

    def access_token(self) -> str:
        return self._mint(self._tokens.access_token)

    def id_token(self, audience: str) -> str:
        return self._mint(lambda: self._tokens.id_token(audience))

    @staticmethod
    def _mint(mint: Callable[[], str]) -> str:
        try:
            return mint()
        except InstanceTokenError as exc:
            logger.warning("The team instance could not mint its own token: %s", exc)
            raise _Refused(
                error_response(
                    503,
                    "instance_token_unavailable",
                    f"The team instance could not get its own token to call the agent: "
                    f"{exc} Try again in a minute.",
                )
            ) from exc


def _or_refuse(token: str | ApiResponse) -> str:
    if isinstance(token, ApiResponse):
        raise _Refused(token)
    return token


def mount(
    server: HubServer,
    *,
    transport: RemoteTransport | None = None,
    live_connect: LiveConnector | None = None,
) -> RemoteRuntimeProxy:
    """Mount the deployed runtime proxy at `DEPLOYED_RUNTIME_ROUTE` on `server`."""
    proxy = RemoteRuntimeProxy(
        server.context, transport=transport, live_connect=live_connect
    )
    server.mount_passthrough(DEPLOYED_RUNTIME_ROUTE, proxy.handle)
    return proxy


class RemoteRuntimeProxy:
    """Reverse proxy for deployed Agent Runtime and Cloud Run environments."""

    def __init__(
        self,
        context: HubContext,
        *,
        transport: RemoteTransport | None = None,
        live_connect: LiveConnector | None = None,
    ) -> None:
        self._context = context
        self._transport = transport or requests_transport
        self._live_connect = live_connect or connect_upstream
        self._lock = threading.Lock()
        self._gcloud_id_tokens = _GcloudIdTokenCache()
        self._legacy_engines: dict[tuple[str, str], bool] = {}
        self._adk_chat_compatible: dict[tuple[str, str], tuple[float, bool]] = {}
        # Open live sessions per `chat_user_id` (team instance only).
        self._live_sessions: dict[str, int] = {}
        self._as_instance = calls_as_instance(context.host)
        self._instance_tokens: InstanceTokens | None = (
            MetadataTokens() if self._as_instance else None
        )
        self._access = AccessCheck(self._transport)

    @property
    def host(self) -> str:
        return self._context.host

    def handle(
        self,
        handler: BaseHTTPRequestHandler,
        method: str,
        params: Mapping[str, str],
        rest_and_query: str,
    ) -> None:
        call = _Call()
        reset = _current_call.set(call)
        try:
            self._dispatch(handler, method, params, rest_and_query)
        except ParamError as exc:
            _send_api(handler, error_response(400, "bad_param", str(exc)))
        except Exception:
            logger.exception(
                "Deployed runtime proxy failed on %s %s", method, rest_and_query
            )
            _send_api(
                handler,
                error_response(
                    500,
                    "internal",
                    "The deployed runtime proxy failed. See the hub log.",
                ),
            )
        finally:
            _current_call.reset(reset)
            if self._context.host == "remote" and not call.live:
                self._audit(method, rest_and_query.partition("?")[0], call)

    def _dispatch(
        self,
        handler: BaseHTTPRequestHandler,
        method: str,
        params: Mapping[str, str],
        rest_and_query: str,
    ) -> None:
        agent = name_param(params.get("agent", ""), "agent")
        env = name_param(params.get("env", ""), "env")
        _note_call(agent=agent, env=env)
        if is_websocket_upgrade(handler.headers):
            _note_call(live=True)
            self._serve_live(handler, agent, env, rest_and_query)
            return

        split = urlsplit(rest_and_query)
        checked = _validate_runtime_path(split.path)
        if isinstance(checked, ApiResponse):
            _send_api(handler, checked)
            return
        segments = checked

        body = _read_body(handler)
        if isinstance(body, ApiResponse):
            _send_api(handler, body)
            return

        session_refusal = _refuse_session_store(method, segments, body)
        if session_refusal is not None:
            _send_api(handler, session_refusal)
            return

        if self._context.host == "remote":
            if not _team_may_forward(method, segments):
                _send_api(
                    handler,
                    error_response(
                        404,
                        "not_found",
                        "The team instance serves only an agent's ADK routes, its "
                        "agent card and chat.",
                    ),
                )
                return
            refusal = _refuse_foreign_user(method, segments, body)
            if refusal is not None:
                _send_api(handler, refusal)
                return

        resolved = self._resolve_deployment(agent, env, split.query)
        if isinstance(resolved, ApiResponse):
            _send_api(handler, resolved)
            return
        _note_call(target=resolved.target)

        forward_query = _strip_hub_query(split.query)
        query_suffix = f"?{forward_query}" if forward_query else ""
        inbound_headers = _forwarded_request_headers(handler)
        # Inject a sampled W3C traceparent on turn POSTs when absent so Cloud Run's
        # GFE preserves sampled=1 even on services deployed without OTEL_TRACES_SAMPLER.
        if (
            _is_sampled_turn_request(method, segments)
            and "traceparent" not in inbound_headers
        ):
            inbound_headers["traceparent"] = _sampled_traceparent()

        protocol = _chat_protocol(resolved, split.query)
        if (
            self._context.host == "remote"
            and protocol == MODE_ADK
            and "protocol" in parse_qs(split.query)
            and MODE_ADK not in resolved.protocols
        ):
            raise ParamError(
                "On the team instance '?protocol=adk' needs a deployment that "
                "lists adk in its protocols."
            )
        upstream = self._upstream(resolved)
        if isinstance(upstream, ApiResponse):
            _send_api(handler, upstream)
            return
        if protocol == MODE_A2A:
            a2a_resp = self._handle_a2a(
                resolved,
                upstream,
                method=method,
                segments=segments,
                inbound_headers=inbound_headers,
                body=body,
            )
            if a2a_resp is not None:
                if a2a_resp.status == 401 and self._can_retry_local_auth(
                    as_instance=upstream.as_instance
                ):
                    refreshed = self._upstream(resolved, force_refresh=True)
                    if isinstance(refreshed, ApiResponse):
                        _send_api(handler, refreshed)
                        return
                    a2a_resp = self._handle_a2a(
                        resolved,
                        refreshed,
                        method=method,
                        segments=segments,
                        inbound_headers=inbound_headers,
                        body=body,
                    )
                if a2a_resp is not None:
                    _send_api_or_stream(handler, a2a_resp)
                    return

        if resolved.target == "agent_runtime":
            self._proxy_agent_runtime(
                handler,
                resolved,
                upstream,
                method=method,
                raw_path=split.path,
                segments=segments,
                query_suffix=query_suffix,
                inbound_headers=inbound_headers,
                body=body,
            )
            return

        if resolved.target == "cloud_run":
            self._proxy_cloud_run(
                handler,
                resolved,
                upstream,
                method=method,
                raw_path=split.path,
                segments=segments,
                query_suffix=query_suffix,
                inbound_headers=inbound_headers,
                body=body,
            )
            return

        _send_api(
            handler,
            error_response(
                501,
                "not_supported",
                f"Deployed runtime proxy is not supported for target '{resolved.target}'.",
            ),
        )

    def _serve_live(
        self,
        handler: BaseHTTPRequestHandler,
        agent: str,
        env: str,
        rest_and_query: str,
    ) -> None:
        """Relay `/run_live` to a Cloud Run deployment as the person; see `runtime/live.py`."""
        raw_query = rest_and_query.partition("?")[2]
        team = self._context.host == "remote"
        held: list[str] = []
        # The deployment called with the instance's own token, for its refusal.
        as_instance: list[_ResolvedTarget] = []

        def open_upstream(query: LiveQuery) -> LiveUpstream | ApiResponse:
            if team:
                scope = ("apps", query.app_name, "users", query.user_id)
                refusal = _refuse_foreign_user("GET", scope, b"")
                if refusal is not None:
                    return refusal
                if not self._hold_live_slot(query.user_id):
                    return error_response(
                        429,
                        "too_many_live_sessions",
                        f"You already have {_MAX_LIVE_SESSIONS_PER_PERSON} live sessions "
                        "open. End one, then try again.",
                    )
                held.append(query.user_id)
            resolved = self._resolve_deployment(agent, env, raw_query)
            if isinstance(resolved, ApiResponse):
                return resolved
            if resolved.target != "cloud_run":
                return error_response(
                    501,
                    "not_supported",
                    "Live chat works with agents on Cloud Run and local agents, "
                    "not Agent Runtime yet.",
                )
            if resolved.protocols and MODE_ADK not in resolved.protocols:
                return error_response(
                    501,
                    "not_supported",
                    f"{agent} ({env}) serves A2A only; a live session needs ADK.",
                )
            upstream = self._upstream(resolved)
            if isinstance(upstream, ApiResponse):
                return upstream
            if upstream.as_instance:
                as_instance.append(resolved)
            url = (
                f"{http_to_ws_url(upstream.base_url)}{LIVE_PATH}?{query.upstream_query()}"
            )
            return LiveUpstream(url, upstream.headers)

        def connect(target: LiveUpstream) -> LiveConnection:
            try:
                return self._live_connect(target)
            except LiveUpstreamError as exc:
                if not as_instance or exc.status not in (401, 403):
                    raise
                refusal = self._instance_refusal(as_instance[-1])
                message = refusal.body["error"]["message"]
                raise LiveUpstreamError(refusal.status, message) from exc

        on_end = None
        if team:
            from google.agents.cli._internal_loader import load_internal

            person = current_person()
            email = person.email if person else ""
            caller = _caller(self._as_instance)
            internal = load_internal()

            def on_end(end: LiveEnd) -> None:
                if internal is not None:
                    internal.team_audit().log_live_session(
                        person=email, agent=agent, env=env, end=end, caller=caller
                    )

        try:
            serve_live(
                handler,
                rest_and_query,
                open_upstream=open_upstream,
                connect=connect,
                ignored_query=_HUB_QUERY_KEYS,
                on_end=on_end,
            )
        finally:
            for user_id in held:
                self._release_live_slot(user_id)

    def _hold_live_slot(self, user_id: str) -> bool:
        with self._lock:
            open_now = self._live_sessions.get(user_id, 0)
            if open_now >= _MAX_LIVE_SESSIONS_PER_PERSON:
                return False
            self._live_sessions[user_id] = open_now + 1
            return True

    def _release_live_slot(self, user_id: str) -> None:
        with self._lock:
            left = self._live_sessions.get(user_id, 0) - 1
            if left > 0:
                self._live_sessions[user_id] = left
            else:
                self._live_sessions.pop(user_id, None)

    def _resolve_deployment(
        self, agent: str, env: str, raw_query: str
    ) -> _ResolvedTarget | ApiResponse:
        parsed_query = parse_qs(raw_query)
        if self._context.host == "remote":
            # The team instance reads only its own catalogs, never one a link names.
            for key in ("project", "region", "catalog_project"):
                if key in parsed_query:
                    raise ParamError(
                        f"'{key}' is not accepted on the team instance; "
                        "it uses its configured projects."
                    )
        flags: list[str] = []
        for key in ("project", "region", "catalog_project"):
            values = parsed_query.get(key)
            if values:
                flags += [f"--{key.replace('_', '-')}", name_param(values[0], key)]
        resource_vals = parsed_query.get("resource")
        explicit_resource: str | None = None
        if resource_vals:
            explicit_resource = resource_param(resource_vals[0], "resource")
            if self._context.host == "remote":
                res_match = _RESOURCE_COORDS_RE.match(explicit_resource)
                if res_match is None or self._home_project_id(res_match.group(1)) is None:
                    raise ParamError(
                        "'resource' must belong to one of the team instance's "
                        "configured projects."
                    )
            flags += ["--resource", explicit_resource]

        refresh = parsed_query.get("refresh", [""])[0] in ("1", "true")
        args = [
            "deployments",
            "revisions",
            "--agent",
            agent,
            "--environment",
            env,
            *flags,
            "--json",
        ]
        result = self._context.cache.get_read(
            self._context.executor.run,
            args,
            self._context.agent_plan(agent),
            _RESOLVE_CACHE_SECONDS,
            refresh=refresh,
        )
        if result.timed_out:
            return cli_response(args, result)
        if result.returncode != 0:
            if cli_error_code(result) == ErrorCode.NOT_SIGNED_IN:
                return cli_response(args, result)
            fallback = self._resolve_from_agents_list(
                agent, env, refresh=refresh, resource=explicit_resource
            )
            if fallback is not None:
                return fallback
            return cli_response(args, result)

        parsed = _parse_revisions_doc(agent, env, result.payload)
        if isinstance(parsed, ApiResponse) and parsed.status in (404, 502):
            fallback = self._resolve_from_agents_list(
                agent, env, refresh=refresh, resource=explicit_resource
            )
            if fallback is not None:
                return fallback
        return parsed

    def _resolve_from_agents_list(
        self,
        agent: str,
        env: str,
        *,
        refresh: bool = False,
        resource: str | None = None,
    ) -> _ResolvedTarget | None:
        """Find the deployment a record row of the agents list names, when revisions did not.

        A row's `url` is never used as an endpoint: it can come from a catalog
        record, so a Cloud Run endpoint is read from the Admin API instead.
        """
        if self._context.host == "remote":
            # The team instance serves only what its own catalogs record.
            return None
        op = AgentsListOp(include_unlisted=True)
        res = self._context.cache.get_read(
            lambda args, plan: self._context.executor.run_op(op, plan),
            op.to_argv(),
            self._context.agent_plan(agent),
            _RESOLVE_CACHE_SECONDS,
            refresh=refresh,
        )
        if res.returncode != 0 or not isinstance(res.payload, Mapping):
            return None
        rows = res.payload.get("rows")
        if not isinstance(rows, list):
            return None
        for row in rows:
            coords = _agents_list_row_coords(row, agent, env, resource=resource)
            if coords is None:
                continue
            target, project, region, resource = coords
            protocols = record_protocols(row)
            if target == "agent_runtime":
                return _ResolvedTarget(
                    agent, env, target, project, region, resource, protocols=protocols
                )
            endpoint = self._cloud_run_service_uri(project, resource)
            if endpoint is not None:
                return _ResolvedTarget(
                    agent,
                    env,
                    target,
                    project,
                    region,
                    resource,
                    endpoint=endpoint,
                    endpoint_from_service=True,
                    protocols=protocols,
                )
        return None

    def _handle_a2a(
        self,
        resolved: _ResolvedTarget,
        upstream: _Upstream,
        *,
        method: str,
        segments: tuple[str, ...],
        inbound_headers: Mapping[str, str],
        body: bytes,
    ) -> ApiResponse | None:
        refused_instance = None
        if upstream.as_instance:

            def refused_instance() -> ApiResponse:
                return self._instance_refusal(resolved)

        a2a_headers = upstream.headers
        if "traceparent" in inbound_headers:
            a2a_headers = {
                **upstream.headers,
                "traceparent": inbound_headers["traceparent"],
            }
        return handle_a2a_runtime_request(
            agent=resolved.agent,
            env=resolved.env,
            app_name=resolved.app_name or resolved.agent,
            base_url=upstream.base_url,
            headers=a2a_headers,
            method=method,
            segments=segments,
            body=body,
            user_id=self._query_user(),
            scope_context=self._context.host == "remote",
            refused_instance=refused_instance,
        )

    def _can_retry_local_auth(self, *, as_instance: bool = False) -> bool:
        """True when an upstream 401 may retry once after forcing local ADC refresh."""
        return (
            not as_instance
            and self._context.host != "remote"
            and not getattr(self._context.credentials, "per_request_auth", False)
        )

    def _cloud_run_service_uri(self, project: str, resource: str) -> str | None:
        """The service's own `uri` from the Cloud Run Admin API, read as the viewer."""
        url = f"{CLOUD_RUN_API_BASE}/{resource}"
        can_retry = self._can_retry_local_auth()
        status = 0
        raw = b""
        for attempt in range(2 if can_retry else 1):
            token = self._viewer_access_token(project, force_refresh=attempt > 0)
            if isinstance(token, ApiResponse):
                return None
            headers = {
                "Authorization": f"Bearer {token}",
                "x-goog-user-project": project,
            }
            try:
                with self._transport("GET", url, headers=headers, timeout=30) as resp:
                    status, raw = resp.status, resp.read()
            except (OSError, BodyTooLargeError) as e:
                logger.warning("Could not read Cloud Run service %s: %s", resource, e)
                return None
            if status != 401 or not can_retry:
                break
        if status != 200:
            logger.warning(
                "Could not read Cloud Run service %s: HTTP %s", resource, status
            )
            return None
        try:
            doc = json.loads(raw)
        except ValueError as e:
            logger.warning("Cloud Run service %s is not JSON: %s", resource, e)
            return None
        uri = doc.get("uri") if isinstance(doc, Mapping) else None
        return uri if isinstance(uri, str) and uri else None

    def _proxy_agent_runtime(
        self,
        handler: BaseHTTPRequestHandler,
        resolved: _ResolvedTarget,
        upstream: _Upstream,
        *,
        method: str,
        raw_path: str,
        segments: tuple[str, ...],
        query_suffix: str,
        inbound_headers: Mapping[str, str],
        body: bytes,
    ) -> None:
        engine_key = (resolved.region, resolved.resource)
        with self._lock:
            known_legacy = self._legacy_engines.get(engine_key)

        if known_legacy is True:
            _send_api_or_stream(
                handler, self._legacy(resolved, upstream, method, segments, body)
            )
            return

        can_retry = self._can_retry_local_auth(as_instance=upstream.as_instance)
        retried = False
        while True:
            upstream_url = f"{upstream.base_url}{raw_path}{query_suffix}"
            req_headers = {**inbound_headers, **upstream.headers}

            try:
                resp = self._transport(
                    method, upstream_url, headers=req_headers, body=body
                )
            except TimeoutError as exc:
                _send_api(
                    handler,
                    error_response(
                        504,
                        "runtime_timeout",
                        f"Timed out waiting for deployed runtime for {resolved.agent} ({resolved.env}): {exc}",
                    ),
                )
                return
            except OSError as exc:
                _send_api(
                    handler,
                    error_response(
                        503,
                        "runtime_not_running",
                        f"Could not reach deployed runtime for {resolved.agent} ({resolved.env}): {exc}",
                    ),
                )
                return

            if resp.status == 401 and can_retry and not retried:
                resp.close()
                retried = True
                refreshed = self._upstream(resolved, force_refresh=True)
                if isinstance(refreshed, ApiResponse):
                    _send_api(handler, refreshed)
                    return
                upstream = refreshed
                continue
            break

        if 300 <= resp.status < 400:
            resp.close()
            _send_api(
                handler,
                error_response(
                    502,
                    "command_failed",
                    f"Refusing HTTP {resp.status} redirect from Agent Runtime endpoint.",
                ),
            )
            return

        if resp.status == 200 and "text/event-stream" in resp.content_type.lower():
            if _is_adk_chat_route(method, segments):
                self._record_adk_compat(engine_key, True)
            _send_stream(handler, resp.content_type, resp.chunks, resp.close)
            return

        raw_bytes = _read_or_refuse(handler, resp)
        if raw_bytes is None:
            return
        if is_legacy_passthrough_rejection(resp.status, raw_bytes):
            with self._lock:
                self._legacy_engines[engine_key] = True
            _send_api_or_stream(
                handler, self._legacy(resolved, upstream, method, segments, body)
            )
            return
        if known_legacy is None and is_legacy_source_passthrough_rejection(
            resp.status, raw_bytes
        ):
            probed = self._probe_legacy_source_engine(resolved, upstream)
            if probed is not None:
                with self._lock:
                    if self._legacy_engines.get(engine_key) is not True:
                        self._legacy_engines[engine_key] = probed
            if probed is True:
                _send_api_or_stream(
                    handler, self._legacy(resolved, upstream, method, segments, body)
                )
                return

        if upstream.as_instance and _refuses_the_caller(
            resolved.target, resp.status, resp.content_type, raw_bytes
        ):
            _send_api(handler, self._instance_refusal(resolved))
            return

        if resp.status in (401, 403) and not _looks_like_json(
            resp.content_type, raw_bytes
        ):
            _send_api(
                handler,
                error_response(
                    resp.status,
                    "permission_denied",
                    f"Access denied invoking Agent Runtime '{resolved.resource}' "
                    "as the signed-in user (grant roles/aiplatform.user).",
                ),
            )
            return

        self._observe_runtime_response(resolved, method, segments, resp.status, raw_bytes)
        if (
            resp.status == 404
            and _is_adk_chat_route(method, segments)
            and _is_route_miss_404(raw_bytes)
        ):
            missing = self._missing_adk_routes_response(resolved, upstream)
            if missing is not None:
                _send_api(handler, missing)
                return

        _send_bytes(handler, resp.status, resp.content_type, raw_bytes)

    def _proxy_cloud_run(
        self,
        handler: BaseHTTPRequestHandler,
        resolved: _ResolvedTarget,
        upstream: _Upstream,
        *,
        method: str,
        raw_path: str,
        segments: tuple[str, ...],
        query_suffix: str,
        inbound_headers: Mapping[str, str],
        body: bytes,
    ) -> None:
        can_retry = self._can_retry_local_auth(as_instance=upstream.as_instance)
        retried = False
        while True:
            upstream_url = f"{upstream.base_url}{raw_path}{query_suffix}"
            req_headers = {**inbound_headers, **upstream.headers}

            try:
                resp = self._transport(
                    method, upstream_url, headers=req_headers, body=body
                )
            except TimeoutError as exc:
                _send_api(
                    handler,
                    error_response(
                        504,
                        "runtime_timeout",
                        f"Timed out waiting for deployed Cloud Run runtime for {resolved.agent} ({resolved.env}): {exc}",
                    ),
                )
                return
            except OSError as exc:
                _send_api(
                    handler,
                    error_response(
                        503,
                        "runtime_not_running",
                        f"Could not reach deployed Cloud Run runtime for {resolved.agent} ({resolved.env}): {exc}",
                    ),
                )
                return

            iap_header = (resp.header("x-goog-iap-generated-response") or "").lower()
            if iap_header == "true" and resp.status in (302, 401, 403):
                resp.close()
                _send_api(
                    handler,
                    error_response(
                        501,
                        "not_supported",
                        f"Cloud Run service '{resolved.resource}' has Identity-Aware Proxy "
                        "(IAP) enabled, which rejects Cloud SDK user ADC ID tokens "
                        "(Invalid JWT audience). Use Cloud Run IAM invoker authentication "
                        "without IAP, configure an OAuth client in the same project as IAP, "
                        "or deploy to Agent Runtime.",
                    ),
                )
                return

            if resp.status == 401 and can_retry and not retried:
                resp.close()
                retried = True
                refreshed = self._upstream(resolved, force_refresh=True)
                if isinstance(refreshed, ApiResponse):
                    _send_api(handler, refreshed)
                    return
                upstream = refreshed
                continue
            break

        if upstream.as_instance and resp.status in (401, 403):
            raw_refusal = _read_or_refuse(handler, resp)
            if raw_refusal is None:
                return
            if _refuses_the_caller(
                resolved.target, resp.status, resp.content_type, raw_refusal
            ):
                _send_api(handler, self._instance_refusal(resolved))
            else:
                _send_bytes(handler, resp.status, resp.content_type, raw_refusal)
            return

        if self._context.host == "remote" and resp.status in (401, 403):
            resp.close()
            _send_api(handler, self._cloud_run_refusal(resolved, resp.status))
            return

        if 300 <= resp.status < 400:
            resp.close()
            _send_api(
                handler,
                error_response(
                    502,
                    "command_failed",
                    f"Refusing HTTP {resp.status} redirect from Cloud Run runtime.",
                ),
            )
            return

        if resp.status == 200 and "text/event-stream" in resp.content_type.lower():
            if _is_adk_chat_route(method, segments):
                self._record_adk_compat((resolved.region, resolved.resource), True)
            _send_stream(handler, resp.content_type, resp.chunks, resp.close)
            return

        raw_bytes = _read_or_refuse(handler, resp)
        if raw_bytes is None:
            return
        if resp.status in (401, 403) and not _looks_like_json(
            resp.content_type, raw_bytes
        ):
            _send_api(
                handler,
                error_response(
                    resp.status,
                    "permission_denied",
                    f"Access denied invoking Cloud Run service '{resolved.resource}' "
                    "as the signed-in user (grant roles/run.invoker).",
                ),
            )
            return

        self._observe_runtime_response(resolved, method, segments, resp.status, raw_bytes)
        if (
            resp.status == 404
            and _is_adk_chat_route(method, segments)
            and _is_route_miss_404(raw_bytes)
        ):
            missing = self._missing_adk_routes_response(resolved, upstream)
            if missing is not None:
                _send_api(handler, missing)
                return

        _send_bytes(handler, resp.status, resp.content_type, raw_bytes)

    def _cloud_run_refusal(self, resolved: _ResolvedTarget, status: int) -> ApiResponse:
        """Why a Cloud Run agent refused the person's sign-in ID token, and the fix.

        The token was unexpired when sent, so a 401 means Cloud Run could not
        verify it: the service does not list the team's OAuth client id (the
        token's `aud`) as a custom audience. A 403 means the person may not invoke.
        """
        service = resolved.resource.rsplit("/", 1)[-1]
        if status == 401:
            fix = (
                f"gcloud run services update {service} --project {resolved.project} "
                f"--region {resolved.region} "
                f"--add-custom-audiences={self._context.sign_in_client_id}"
            )
            return error_response(
                403,
                "cloud_run_audience_missing",
                f"Cloud Run service '{service}' does not accept the team sign-in: "
                "it does not list ACC's OAuth client as a custom audience. Its owner "
                f"can add it with `{fix}`. Until then, open it locally: run "
                f"`{OPEN_LOCALLY}` on your machine and chat there.",
                fix=fix,
                open_locally=OPEN_LOCALLY,
            )
        return error_response(
            403,
            "cloud_run_refused",
            f"Cloud Run service '{service}' refused you: ask its owner for "
            f"roles/run.invoker on it, or open it locally: run `{OPEN_LOCALLY}` on "
            "your machine and chat there.",
            open_locally=OPEN_LOCALLY,
        )

    def _upstream(
        self, resolved: _ResolvedTarget, *, force_refresh: bool = False
    ) -> _Upstream | ApiResponse:
        """The runtime's base URL and the auth headers for it.

        Agent Runtime's URL is built from the deployment's region and resource;
        a Cloud Run URL must be the service's own `uri` and pass
        `_id_token_refusal`. `auth_headers` then sends the access token only to
        an Agent Runtime host and the ID token only to a `*.run.app` service.
        The tokens are the person's, or the instance's own once the person's
        access is checked (`instance.py`).
        """
        if resolved.target == "agent_runtime":
            base_url = build_agent_runtime_passthrough_url(
                resolved.region, resolved.resource
            )
            # The instance's account bills its own project; it holds no Service Usage role.
            extra = {} if self._as_instance else {"x-goog-user-project": resolved.project}
        else:
            if resolved.endpoint is None:
                return error_response(
                    502,
                    "command_failed",
                    f"Cloud Run deployment '{resolved.resource}' has no HTTPS endpoint URL.",
                )
            reason = self._id_token_refusal(resolved)
            if reason is not None:
                return _open_locally(reason, self._as_instance)
            base_url = resolved.endpoint.rstrip("/")
            extra = {}
        creds = self._credentials(resolved, force_refresh=force_refresh)
        if isinstance(creds, ApiResponse):
            return creds
        try:
            headers = auth_headers(
                base_url, creds, id_token_header=SERVERLESS_AUTHORIZATION
            )
        except _Refused as exc:
            return exc.response
        except UntrustedEndpointError:
            if resolved.target == "agent_runtime":
                return _open_locally(
                    "its Agent Runtime address is not "
                    "https://<location>-aiplatform.googleapis.com",
                    self._as_instance,
                )
            return _open_locally(
                "its address is not a plain https://<name>.run.app URL",
                self._as_instance,
            )
        return _Upstream(base_url, {**headers, **extra}, as_instance=self._as_instance)

    def _credentials(
        self, resolved: _ResolvedTarget, *, force_refresh: bool = False
    ) -> AgentCredentials | ApiResponse:
        """The person's tokens, or on Cloud Run the instance's once the person may call."""
        if self._instance_tokens is None:
            return _ViewerCredentials(self, resolved.project, force_refresh=force_refresh)
        person = current_person()
        if person is None:
            return error_response(401, "not_signed_in", "Sign in at /auth/login.")
        if self._home_project_id(resolved.project) is None:
            # Cloud Run endpoints are already held to the home projects (`_id_token_refusal`).
            return _open_locally(
                "its project is not one of the team instance's projects", True
            )
        denied = self._access.check(
            person,
            target=resolved.target,
            project=resolved.project,
            region=resolved.region,
            resource=resolved.resource,
        )
        if denied is not None:
            return denied
        return _InstanceCredentials(self._instance_tokens)

    def _instance_refusal(self, resolved: _ResolvedTarget) -> ApiResponse:
        """The agent refused the instance's own token: name the grant it lacks."""
        email = "SERVICE_ACCOUNT_EMAIL"
        if self._instance_tokens is not None:
            try:
                email = self._instance_tokens.email()
            except InstanceTokenError as exc:
                logger.warning("Could not read the instance's account: %s", exc)
        project = self._home_project_id(resolved.project) or resolved.project
        refusal = instance_refusal(resolved.target, project, email)
        logger.warning(
            "%s refused the team instance's token: %s",
            resolved.resource,
            refusal.body["error"]["fix"],
        )
        return refusal

    def _home_project_id(self, project: str) -> str | None:
        """`project` as a home project's id, else None.

        An engine's resource often names its project by number (every engine
        `agents-cli deploy` records does), which maps to an id only through the
        person's own Resource Manager answers: the ones kept for them, else one
        looked up now. A record's own `project` field is never trusted.
        """
        homes = self._context.home_projects
        if project in homes:
            return project
        person = current_person()
        if not project.isdigit() or person is None:
            return None
        known = {**self._context.project_ids.known(person.email), **seeded_project_ids()}
        mapped = known.get(project) or self._look_up_project_id(person.email, project)
        return mapped if mapped in homes else None

    def _look_up_project_id(self, email: str, number: str) -> str | None:
        """Project `number`'s id from Resource Manager as the person, kept for them; None on any doubt."""
        billing = self._context.home_projects[0] if self._context.home_projects else ""
        can_retry = self._can_retry_local_auth()
        status = 0
        raw = b""
        for attempt in range(2 if can_retry else 1):
            token = self._viewer_access_token(billing, force_refresh=attempt > 0)
            if isinstance(token, ApiResponse):
                return None
            headers = {
                "Authorization": f"Bearer {token}",
                "x-goog-user-project": billing,
            }
            try:
                with self._transport(
                    "GET",
                    f"{RESOURCE_MANAGER_PROJECTS}/{number}",
                    headers=headers,
                    timeout=15,
                ) as resp:
                    status, raw = resp.status, resp.read(_PROJECT_LOOKUP_MAX_BYTES)
            except (OSError, BodyTooLargeError) as exc:
                logger.warning("Could not look up project %s: %s", number, exc)
                return None
            if status != 401 or not can_retry:
                break
        if status != 200:
            logger.warning("Could not look up project %s: HTTP %s", number, status)
            return None
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        project = doc.get("projectId") if isinstance(doc, Mapping) else None
        if (
            not isinstance(doc, Mapping)
            or doc.get("name") != f"projects/{number}"
            or not (isinstance(project, str) and PROJECT_ID.fullmatch(project))
        ):
            logger.warning("Resource Manager sent no project id for project %s.", number)
            return None
        self._context.project_ids.learn(email, {"project_ids": {number: project}})
        return project

    def _audit(self, method: str, route: str, call: _Call) -> None:
        """Who called which agent, as whom, and the status they got (team instance)."""
        from google.agents.cli._internal_loader import load_internal

        internal = load_internal()
        if internal is None:
            return
        person = current_person()
        if call.code:
            outcome = call.code
        elif 0 < call.status < 400:
            outcome = "ok"
        else:
            outcome = "agent_error" if call.status else "no_response"
        internal.team_audit().log_runtime_call(
            person=person.email if person else "",
            agent=call.agent,
            env=call.env,
            target=call.target,
            method=method,
            route=route,
            caller=_caller(self._as_instance),
            status=call.status,
            outcome=outcome,
        )

    def _record_adk_compat(self, engine_key: tuple[str, str], compatible: bool) -> None:
        now = time.monotonic()
        with self._lock:
            if (
                len(self._adk_chat_compatible) >= _MAX_ADK_COMPAT_CACHE
                and engine_key not in self._adk_chat_compatible
            ):
                oldest = next(iter(self._adk_chat_compatible))
                self._adk_chat_compatible.pop(oldest, None)
            self._adk_chat_compatible[engine_key] = (now, compatible)

    def _observe_runtime_response(
        self,
        resolved: _ResolvedTarget,
        method: str,
        segments: tuple[str, ...],
        status: int,
        raw_bytes: bytes,
    ) -> None:
        engine_key = (resolved.region, resolved.resource)
        if status == 200 and _is_openapi_get(method, segments):
            try:
                doc = json.loads(raw_bytes)
            except (UnicodeDecodeError, ValueError):
                return
            if not isinstance(doc, dict):
                return
            routes = build_runtime_info_entry(
                resolved.agent,
                env=resolved.env,
                openapi=doc,
                allow_debug_trace=False,
            )["routes"]
            # Only cache positive OpenAPI hits: a mounted ADK sub-app can serve
            # `/list-apps` even when the parent `/openapi.json` omits ADK routes.
            if routes and has_adk_chat_routes(routes):
                self._record_adk_compat(engine_key, True)
        elif (200 <= status < 300 and _is_adk_chat_route(method, segments)) or (
            status == 200 and _is_list_apps_get(method, segments)
        ):
            self._record_adk_compat(engine_key, True)

    def _missing_adk_routes_response(
        self, resolved: _ResolvedTarget, upstream: _Upstream
    ) -> ApiResponse | None:
        """Return an actionable 404 when a reachable engine lacks ADK chat routes."""
        engine_key = (resolved.region, resolved.resource)
        now = time.monotonic()
        with self._lock:
            cached = self._adk_chat_compatible.get(engine_key)
        compatible: bool | None = (
            cached[1]
            if cached is not None and (now - cached[0]) < _ADK_COMPAT_CACHE_SECONDS
            else None
        )
        if compatible is None:
            compatible = self._probe_adk_chat_compatibility(resolved, upstream)
            if compatible is None:
                return None
            self._record_adk_compat(engine_key, compatible)
        if compatible:
            return None
        required = ", ".join(ADK_CHAT_REQUIRED_ROUTES)
        return error_response(
            404,
            "not_found",
            f"Deployed runtime for {resolved.agent} ({resolved.env}) does not "
            f"expose the ADK chat routes required by Playground ({required}). "
            "Implement those routes or serve an ADK runtime to enable chat.",
            required_routes=list(ADK_CHAT_REQUIRED_ROUTES),
        )

    def _probe_adk_chat_compatibility(
        self, resolved: _ResolvedTarget, upstream: _Upstream
    ) -> bool | None:
        """Probe `/openapi.json` (and `/list-apps` if needed) to detect custom non-ADK servers."""
        headers = {**upstream.headers, "Accept": "application/json"}
        try:
            with self._transport(
                "GET",
                f"{upstream.base_url}/openapi.json",
                headers=headers,
                timeout=_ADK_COMPAT_PROBE_TIMEOUT_SECONDS,
            ) as resp:
                status = resp.status
                raw = resp.read(_ENGINE_SPEC_MAX_BYTES) if status == 200 else b""
        except (OSError, BodyTooLargeError):
            return None
        if status == 200:
            try:
                doc = json.loads(raw)
            except (UnicodeDecodeError, ValueError):
                return None
            if not isinstance(doc, dict):
                return None
            routes = build_runtime_info_entry(
                resolved.agent,
                env=resolved.env,
                openapi=doc,
                allow_debug_trace=False,
            )["routes"]
            if has_adk_chat_routes(routes):
                return True
        elif status != 404:
            return None
        try:
            with self._transport(
                "GET",
                f"{upstream.base_url}/list-apps",
                headers=headers,
                timeout=_ADK_COMPAT_PROBE_TIMEOUT_SECONDS,
            ) as list_resp:
                list_status = list_resp.status
        except OSError:
            return None
        if list_status == 200:
            return True
        if list_status == 404:
            return False
        return None

    def _probe_legacy_source_engine(
        self, resolved: _ResolvedTarget, upstream: _Upstream
    ) -> bool | None:
        """Read the ReasoningEngine spec to tell an older source engine from a real 404."""
        engine_url = (
            f"https://{resolved.region}-aiplatform.googleapis.com/v1/{resolved.resource}"
        )
        if not is_legacy_agent_runtime_url(engine_url):
            return None
        can_retry = self._can_retry_local_auth(as_instance=upstream.as_instance)
        status = 0
        raw = b""
        for attempt in range(2 if can_retry else 1):
            if upstream.as_instance:
                # The instance SA holds only reasoningEngines.query, not reasoningEngines.get.
                billing = self._home_project_id(resolved.project) or resolved.project
                token = self._viewer_access_token(billing)
                if isinstance(token, ApiResponse):
                    logger.warning(
                        "Could not probe Agent Runtime engine %s: viewer token unavailable",
                        resolved.resource,
                    )
                    return None
                headers = {
                    "Authorization": f"Bearer {token}",
                    "x-goog-user-project": billing,
                }
            elif attempt == 0:
                headers = dict(upstream.headers)
            else:
                refreshed = self._upstream(resolved, force_refresh=True)
                if isinstance(refreshed, ApiResponse):
                    logger.warning(
                        "Could not probe Agent Runtime engine %s: viewer token refresh failed",
                        resolved.resource,
                    )
                    return None
                headers = dict(refreshed.headers)
            try:
                with self._transport(
                    "GET",
                    engine_url,
                    headers=headers,
                    timeout=_ENGINE_SPEC_TIMEOUT_SECONDS,
                ) as resp:
                    status, raw = resp.status, resp.read(_ENGINE_SPEC_MAX_BYTES)
            except (OSError, BodyTooLargeError) as exc:
                logger.warning(
                    "Could not probe Agent Runtime engine %s: %s",
                    resolved.resource,
                    exc,
                )
                return None
            if status != 401 or not can_retry:
                break
        if status != 200:
            logger.warning(
                "Could not probe Agent Runtime engine %s: HTTP %s",
                resolved.resource,
                status,
            )
            return None
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            logger.warning(
                "Agent Runtime engine %s returned non-JSON spec: %s",
                resolved.resource,
                exc,
            )
            return None
        if not isinstance(doc, Mapping):
            logger.warning(
                "Agent Runtime engine %s returned non-object spec.",
                resolved.resource,
            )
            return None
        return is_legacy_stream_query_engine_spec(doc)

    def _legacy(
        self,
        resolved: _ResolvedTarget,
        upstream: _Upstream,
        method: str,
        segments: tuple[str, ...],
        body: bytes,
    ) -> ApiResponse:
        resp = handle_legacy_runtime_request(
            self._transport,
            agent=resolved.agent,
            env=resolved.env,
            region=resolved.region,
            resource=resolved.resource,
            method=method,
            segments=segments,
            body=body,
            auth_headers=upstream.headers,
            user_id=self._query_user(),
        )
        if resp.status == 401 and self._can_retry_local_auth(
            as_instance=upstream.as_instance
        ):
            refreshed = self._upstream(resolved, force_refresh=True)
            if isinstance(refreshed, ApiResponse):
                return refreshed
            return handle_legacy_runtime_request(
                self._transport,
                agent=resolved.agent,
                env=resolved.env,
                region=resolved.region,
                resource=resolved.resource,
                method=method,
                segments=segments,
                body=body,
                auth_headers=refreshed.headers,
                user_id=self._query_user(),
            )
        return resp

    def _query_user(self) -> str:
        """The ADK user id hub-made calls use: the person's own on the team instance."""
        if self._context.host == "remote":
            person = current_person()
            if person is None or not person.chat_user_id:
                raise ParamError("Sign in at /auth/login.")
            return person.chat_user_id
        return CLI_USER_ID

    def _viewer_access_token(
        self, project: str, *, force_refresh: bool = False
    ) -> str | ApiResponse:
        creds = self._project_credentials(project, force_refresh=force_refresh)
        if isinstance(creds, ApiResponse):
            return creds
        if not getattr(creds, "valid", False) or not getattr(creds, "token", None):
            err = _refresh_viewer_credentials(creds)
            if err is not None:
                return err
        token = getattr(creds, "token", None)
        if not isinstance(token, str) or not token:
            return error_response(
                401,
                "not_signed_in",
                f"No active Google Cloud access token. Run `{SIGN_IN_COMMAND}`.",
            )
        return token

    def _id_token_refusal(self, resolved: _ResolvedTarget) -> str | None:
        """Why the person's ID token must not go to this endpoint, or None."""
        if not resolved.endpoint_from_service:
            return "its address does not come from the Cloud Run service itself"
        if not re.fullmatch(_RUN_APP_ENDPOINT_RE, resolved.endpoint or ""):
            return "its address is not a plain https://<name>.run.app URL"
        if (
            self._context.host == "remote"
            and resolved.project not in self._context.home_projects
        ):
            return "its project is not one of the team instance's projects"
        return None

    def _viewer_cloud_run_id_token(
        self, project: str, *, force_refresh: bool = False
    ) -> str | ApiResponse:
        if self._context.host == "remote":
            person = current_person()
            token = person.cloud_run_token() if person else None
            if token:
                return token
            return error_response(
                501,
                "not_supported",
                "The team instance has no valid sign-in ID token for Cloud Run agents. "
                f"Sign in again, or open locally: run `{OPEN_LOCALLY}` on your "
                "machine and chat there.",
                open_locally=OPEN_LOCALLY,
            )
        creds = self._project_credentials(project, force_refresh=force_refresh)
        if isinstance(creds, ApiResponse):
            return creds
        generation = self._context.credentials.generation
        id_token = getattr(creds, "id_token", None)
        if (
            not force_refresh
            and getattr(creds, "valid", False)
            and (not isinstance(id_token, str) or not id_token)
        ):
            cached = self._gcloud_id_tokens.get(generation)
            if cached is not None:
                return cached
        if not getattr(creds, "valid", False) or (not force_refresh and not id_token):
            err = _refresh_viewer_credentials(creds)
            if err is not None:
                return err
        id_token = getattr(creds, "id_token", None)
        if not isinstance(id_token, str) or not id_token:
            expected_email = self._context.credentials.identity().email
            generation = self._context.credentials.generation
            id_token = self._gcloud_id_tokens.get_or_mint(
                generation,
                expected_email=expected_email,
                force_refresh=force_refresh,
            )
        if not id_token:
            return error_response(
                501,
                "not_supported",
                "Current credentials did not yield a user Google ID token for Cloud Run. "
                f"Sign in with `{SIGN_IN_COMMAND}` and `gcloud auth login`, or deploy "
                "to Agent Runtime.",
            )
        return id_token

    def _project_credentials(self, project: str, *, force_refresh: bool = False) -> Any:
        try:
            if force_refresh:
                try:
                    return self._context.credentials.for_project(
                        project, force_refresh=True
                    )
                except TypeError:
                    creds = self._context.credentials.for_project(project)
                    err = _refresh_viewer_credentials(creds)
                    if err is not None:
                        return err
                    return creds
            return self._context.credentials.for_project(project)
        except NotSignedInError as exc:
            return error_response(401, "not_signed_in", str(exc))


def _mint_local_gcloud_id_token(*, account: str | None) -> str | None:
    args = ["gcloud", "auth", "print-identity-token"]
    if account:
        if account.startswith("-") or any(ch.isspace() for ch in account):
            logger.warning("Refusing malformed account name for local Cloud Run proxy")
            return None
        args.append(account)
    try:
        result = run_resolved(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_GCLOUD_ID_TOKEN_TIMEOUT_SECONDS,
        )
    except (
        ToolNotFoundError,
        ToolNotExecutableError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        logger.warning(
            "Could not mint local gcloud identity token for Cloud Run: %s",
            type(exc).__name__,
        )
        return None
    if result.returncode != 0:
        logger.warning("gcloud auth print-identity-token exited %d", result.returncode)
        return None
    token = result.stdout.strip()
    if not token or any(ch.isspace() for ch in token):
        return None
    return token


def _gcloud_token_expires_at(
    claims: _JwtClaims, expected_email: str | None, now: float
) -> float | None:
    """Cache expiry epoch (fallback TTL if `exp` is absent), or None to reject the token.

    Expects `expected_email` already stripped and lowercased.
    """
    if claims.email and claims.email.endswith(_SERVICE_ACCOUNT_DOMAIN):
        logger.warning(
            "Refusing service account gcloud identity token for local Cloud Run proxy"
        )
        return None
    if expected_email and claims.email and claims.email != expected_email:
        logger.warning(
            "Refusing gcloud identity token for %s; ADC is signed in as %s",
            claims.email,
            expected_email,
        )
        return None
    if claims.exp is None:
        return now + _GCLOUD_ID_TOKEN_FALLBACK_TTL_SECONDS
    if claims.exp - ID_TOKEN_SKEW_SECONDS <= now:
        return None
    return min(
        claims.exp - ID_TOKEN_SKEW_SECONDS,
        now + _GCLOUD_ID_TOKEN_MAX_TTL_SECONDS,
    )


def _jwt_claims(token: str) -> _JwtClaims:
    """Read unverified `exp` and lowercased `email` from a JWT (no signature check)."""
    parts = token.split(".")
    if len(parts) != 3:
        return _JwtClaims(exp=None, email=None)
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, OSError):
        return _JwtClaims(exp=None, email=None)
    if not isinstance(payload, dict):
        return _JwtClaims(exp=None, email=None)
    exp: float | None = None
    raw_exp = payload.get("exp")
    if not isinstance(raw_exp, bool) and isinstance(raw_exp, (int, float)):
        try:
            parsed_exp = float(raw_exp)
        except OverflowError:
            parsed_exp = math.inf
        if math.isfinite(parsed_exp):
            exp = parsed_exp
    raw_email = payload.get("email")
    email = (
        raw_email.strip().lower()
        if isinstance(raw_email, str) and raw_email.strip()
        else None
    )
    return _JwtClaims(exp=exp, email=email)


def _caller(as_instance: bool) -> str:
    return "instance" if as_instance else "person"


def _refuses_the_caller(target: str, status: int, content_type: str, body: bytes) -> bool:
    """A 401 or 403 from Google's front end, not the agent's own answer.

    Cloud Run's front end refuses with HTML, so any JSON is the agent's. Agent
    Runtime's front end refuses with a Google API error.
    """
    if status not in (401, 403):
        return False
    if not _looks_like_json(content_type, body):
        return True
    if target == "cloud_run":
        return False
    try:
        doc = json.loads(body)
    except ValueError:
        return True
    error = doc.get("error") if isinstance(doc, dict) else None
    return isinstance(error, dict) and error.get("status") in (
        "PERMISSION_DENIED",
        "UNAUTHENTICATED",
    )


def _open_locally(reason: str, as_instance: bool) -> ApiResponse:
    what = "call" if as_instance else "send your sign-in token to"
    return error_response(
        501,
        "not_supported",
        f"The team instance does not {what} this agent: {reason}. "
        f"Open it locally: run `{OPEN_LOCALLY}` on your machine and chat there.",
        open_locally=OPEN_LOCALLY,
    )


def _validate_runtime_path(raw_path: str) -> tuple[str, ...] | ApiResponse:
    if (
        not raw_path
        or raw_path == "/"
        or not raw_path.startswith("/")
        or raw_path.startswith("//")
    ):
        return error_response(
            404, "not_found", "Specify a runtime route under /runtime/."
        )
    segments = tuple(unquote(part) for part in raw_path.split("/")[1:])
    decoded_parts = (
        *segments,
        *unquote(raw_path).split("/")[1:],
        *unquote(unquote(raw_path)).split("/")[1:],
    )
    for seg in decoded_parts:
        if seg in (".", "..") or _CONTROL_CHARS.search(seg):
            raise ParamError(
                "Runtime path must not contain '.' or '..' segments or control characters."
            )

    first = unquote(raw_path).split("/")[1]
    if first == "dev" or segments[0] == "dev":
        return error_response(404, "not_found", "ADK Web /dev routes are never proxied.")
    decoded_segments = tuple(unquote(raw_path).split("/")[1:])
    if decoded_segments[0] == "debug" and (
        len(decoded_segments) == 1 or decoded_segments[1] == "trace"
    ):
        return error_response(
            404,
            "not_found",
            "Live /debug/trace routes are not served for deployed agents; read Cloud Trace via /traces.",
        )
    if decoded_segments[0] in ("deploy", "rollback") or segments[0] in (
        "deploy",
        "rollback",
    ):
        return error_response(
            403,
            "writes_refused",
            "Deploy and rollback run as jobs and are never proxied through a runtime.",
        )
    return segments


def _refuse_session_store(
    method: str, segments: tuple[str, ...], body: bytes
) -> ApiResponse | None:
    """Refuse session-store reads, mutations, and artifacts on R2 (#259, #476)."""
    while len(segments) > 1 and segments[-1] == "":
        segments = segments[:-1]
    if (
        len(segments) >= 5
        and segments[0] == "apps"
        and segments[2] == "users"
        and segments[4] == "sessions"
    ):
        if method == "POST" and len(segments) in (5, 6):
            return None
        return error_response(
            404,
            "not_found",
            "Session store reads and mutations are not served for deployed agents; "
            "read history via /traces.",
        )
    if segments == (":query",):
        if method != "POST":
            return error_response(404, "not_found", "Use POST for :query.")
        try:
            payload = json.loads(body or b"{}")
        except ValueError as e:
            raise ParamError("The chat body must be valid JSON.") from e
        if not isinstance(payload, dict):
            raise ParamError("The chat body must be a JSON object.")
        if payload.get("class_method") != "async_create_session":
            return error_response(
                404,
                "not_found",
                "Deployed :query supports only async_create_session; "
                "read history via /traces.",
            )
    return None


def _refuse_foreign_user(
    method: str, segments: tuple[str, ...], body: bytes
) -> ApiResponse | None:
    """On the team instance, every call is for the caller's own ADK user id.

    The team host derives the id from the IAP email with a keyed hash, so a
    person cannot read or continue another person's sessions through ACC.
    """
    person = current_person()
    if person is None or not person.chat_user_id:
        return error_response(401, "not_signed_in", "Sign in at /auth/login.")
    expected = person.chat_user_id
    mismatch = error_response(
        403,
        "user_mismatch",
        "On the team instance chat runs as your own user id, "
        "`chat_user_id` in /api/v1/session.",
    )
    # A trailing slash must not hide the last route name.
    while len(segments) > 1 and segments[-1] == "":
        segments = segments[:-1]
    if len(segments) >= 4 and segments[0] == "apps" and segments[2] == "users":
        return None if segments[3] == expected else mismatch
    if method != "POST" or segments[-1] not in (
        "run",
        "run_sse",
        ":query",
        ":streamQuery",
    ):
        return None
    try:
        payload = json.loads(body or b"{}")
    except ValueError as e:
        raise ParamError("The chat body must be valid JSON.") from e
    if not isinstance(payload, dict):
        raise ParamError("The chat body must be a JSON object.")
    for scope in (payload, payload.get("input")):
        if not isinstance(scope, dict):
            continue
        for key in ("userId", "user_id"):
            if key in scope and scope[key] != expected:
                return mismatch
    return None


def _read_body(handler: BaseHTTPRequestHandler) -> bytes | ApiResponse:
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        return error_response(400, "bad_request", "Content-Length is not a number.")
    if length < 0:
        return error_response(400, "bad_request", "Content-Length must not be negative.")
    if length > MAX_BODY_BYTES:
        return error_response(
            413, "body_too_large", f"Bodies are limited to {MAX_BODY_BYTES} bytes."
        )
    return handler.rfile.read(length) if length > 0 else b""


def _strip_hub_query(raw_query: str) -> str:
    if not raw_query:
        return ""
    kept = [
        (k, v)
        for k, v in parse_qsl(raw_query, keep_blank_values=True)
        if k not in _HUB_QUERY_KEYS
    ]
    return urlencode(kept)


def _forwarded_request_headers(handler: BaseHTTPRequestHandler) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name in ("Accept", "Content-Type"):
        val = handler.headers.get(name)
        if val:
            headers[name] = val
    traceparent = (handler.headers.get("traceparent") or "").strip()
    if traceparent:
        headers["traceparent"] = traceparent
    return headers


def _is_openapi_get(method: str, segments: tuple[str, ...]) -> bool:
    if method != "GET":
        return False
    while len(segments) > 1 and segments[-1] == "":
        segments = segments[:-1]
    return segments == ("openapi.json",)


def _is_list_apps_get(method: str, segments: tuple[str, ...]) -> bool:
    if method != "GET":
        return False
    while len(segments) > 1 and segments[-1] == "":
        segments = segments[:-1]
    return segments == ("list-apps",)


def _is_route_miss_404(raw_bytes: bytes) -> bool:
    """True when a 404 body is a route-miss, not a structured ADK domain error."""
    stripped = raw_bytes.strip()
    if not stripped:
        return True
    try:
        doc = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return True
    if not isinstance(doc, Mapping):
        return True
    detail = doc.get("detail")
    if len(doc) == 1 and isinstance(detail, str):
        return detail.strip().lower() == "not found"
    return False


def _is_adk_chat_route(method: str, segments: tuple[str, ...]) -> bool:
    """True for ADK chat routes (`POST /apps/.../sessions[/{id}]`, `POST /run_sse`)."""
    if method != "POST":
        return False
    while len(segments) > 1 and segments[-1] == "":
        segments = segments[:-1]
    if segments == ("run_sse",):
        return True
    return (
        len(segments) in (5, 6)
        and segments[0] == "apps"
        and segments[2] == "users"
        and segments[4] == "sessions"
    )


def _is_sampled_turn_request(method: str, segments: tuple[str, ...]) -> bool:
    """True for agent turn POSTs (`/run_sse`, `/a2a/...`) that need trace sampling."""
    if method != "POST":
        return False
    while len(segments) > 1 and segments[-1] == "":
        segments = segments[:-1]
    return segments == ("run_sse",) or (bool(segments) and segments[0] == "a2a")


def _random_non_zero_hex(nbytes: int) -> str:
    """Return `2 * nbytes` lowercase hex digits guaranteed not to be all zero."""
    while True:
        token = secrets.token_hex(nbytes)
        if any(ch != "0" for ch in token):
            return token


def _sampled_traceparent() -> str:
    """Build a valid sampled W3C traceparent (`00-<32hex>-<16hex>-01`)."""
    return f"00-{_random_non_zero_hex(16)}-{_random_non_zero_hex(8)}-01"


def _parse_revisions_doc(
    agent: str, env: str, payload: Any
) -> _ResolvedTarget | ApiResponse:
    if not isinstance(payload, Mapping):
        return error_response(
            502,
            "command_failed",
            "deployments revisions did not return a JSON object.",
        )
    target = payload.get("target")
    resource = payload.get("resource")
    endpoint_raw = payload.get("endpoint")
    endpoint = endpoint_raw if isinstance(endpoint_raw, str) and endpoint_raw else None
    if target is None and resource is None and payload.get("revisions") == []:
        # The empty form `deployments revisions` prints for an agent with no deployment.
        return error_response(404, "not_deployed", f"{agent} ({env}) has no deployment.")
    if not isinstance(target, str) or not isinstance(resource, str) or not resource:
        return error_response(
            502,
            "command_failed",
            "deployments revisions returned incomplete deployment coordinates.",
        )

    if not target_supports(target, "runtime_proxy"):
        return error_response(
            501,
            "not_supported",
            f"Deployed runtime proxy is not supported for target '{target}'.",
        )

    coords = _extract_resource_coords(target, resource, endpoint)
    if isinstance(coords, ApiResponse):
        return coords
    project, region, canonical_resource = coords

    if target == "cloud_run":
        if endpoint is None or not _is_https_url(endpoint):
            return error_response(
                502,
                "command_failed",
                f"Cloud Run deployment '{canonical_resource}' has no HTTPS endpoint URL.",
            )

    return _ResolvedTarget(
        agent=agent,
        env=env,
        target=target,
        project=project,
        region=region,
        resource=canonical_resource,
        endpoint=endpoint,
        endpoint_from_service=payload.get("endpoint_source") == _ENDPOINT_FROM_SERVICE,
        protocols=record_protocols(payload),
        app_name=_app_name(payload.get("app_name")),
    )


_ADK_READ_ROUTES = frozenset({"list-apps", "version", "openapi.json"})
_CHAT_POSTS = frozenset({"run", "run_sse", ":query", ":streamQuery"})


def _team_may_forward(method: str, segments: tuple[str, ...]) -> bool:
    """The team instance's allowlist of runtime routes, the same for every deployment."""
    while len(segments) > 1 and segments[-1] == "":
        segments = segments[:-1]
    if segments[0] == "apps":
        return _team_may_forward_app_route(method, segments)
    if len(segments) == 1 and segments[0] in _ADK_READ_ROUTES:
        return method == "GET"
    if len(segments) == 1 and segments[0] in _CHAT_POSTS:
        return method == "POST"
    return _is_agent_card_get(method, segments)


def _team_may_forward_app_route(method: str, segments: tuple[str, ...]) -> bool:
    """Only session create bound to a user id, plus two reads.

    `POST /apps/<app>/users/<id>/sessions[/<sid>]` is checked against the caller's
    own id by `_refuse_foreign_user`. Session reads/mutations are refused on R2
    (#259), and other ADK routes under `apps/` (eval sets, triggers, custom)
    take a user id in the body or none at all, and an A2A agent would read
    `/apps/...` as a tenant named `apps`, so they are refused.
    """
    if len(segments) == 1:
        return method == "GET"
    if not _is_name(segments[1]):
        return False
    if (
        method == "POST"
        and len(segments) in (5, 6)
        and segments[2] == "users"
        and segments[4] == "sessions"
    ):
        return True
    return method == "GET" and segments[2:] == ("app-info",)


def _is_name(value: str) -> bool:
    try:
        name_param(value, "app")
    except ParamError:
        return False
    return True


def _is_agent_card_get(method: str, segments: tuple[str, ...]) -> bool:
    """`GET /.well-known/agent-card.json` or `GET /a2a/<app>/.well-known/agent-card.json`."""
    card = (".well-known", "agent-card.json")
    if method != "GET":
        return False
    if segments == card:
        return True
    if len(segments) != 4 or segments[0] != "a2a" or segments[2:] != card:
        return False
    return _is_name(segments[1])


def _read_or_refuse(
    handler: BaseHTTPRequestHandler, resp: UpstreamResponse
) -> bytes | None:
    """The upstream body, or None after answering 502 for one too large to buffer."""
    try:
        return resp.read()
    except BodyTooLargeError as exc:
        _send_api(
            handler,
            error_response(502, "command_failed", f"The deployed runtime: {exc}"),
        )
        return None


def _app_name(value: Any) -> str | None:
    """A revisions doc's `app_name` when it is a valid name, else None."""
    if not isinstance(value, str):
        return None
    try:
        return name_param(value, "app_name")
    except ParamError:
        return None


def _chat_protocol(resolved: _ResolvedTarget, raw_query: str) -> str:
    """`?protocol=` when given, else A2A for a deployment that serves A2A and not ADK."""
    return choose_chat_protocol(resolved.protocols, raw_query)


def _agents_list_row_coords(
    row: Any, agent: str, env: str, *, resource: str | None = None
) -> tuple[str, str, str, str] | None:
    """`(target, project, region, resource)` of an agents-list row for `agent` in `env`.

    Only a row that names its env and offers chat, unless the caller explicitly
    named the unlisted row's canonical `resource`: an unlisted row without an
    explicit resource must never hijack a registered agent's env.
    """
    if not isinstance(row, Mapping) or row.get("agent") != agent:
        return None
    # An extension's row names its own fleet, never a runtime core calls.
    if "extension" in row:
        return None
    target = row.get("target")
    if not target_supports(target, "runtime_proxy"):
        return None
    if row.get("state") == REGISTERED_NO_RECORD:
        return None
    you_can = row.get("you_can")
    if not isinstance(you_can, list) or "chat" not in you_can:
        return None
    if is_unlisted_row(row):
        # Unlisted rows require an explicit matching resource from the caller.
        if not resource or row.get("url") != resource:
            return None
        row_resource = resource
    else:
        if not row.get("env") or row.get("env") != env:
            return None
        row_resource = row.get("where")
    match = (
        _RESOURCE_COORDS_RE.match(row_resource) if isinstance(row_resource, str) else None
    )
    if match is None:
        return None
    project, region = match.groups()
    return target, project, region, row_resource


def _extract_resource_coords(
    target: str, resource: str, endpoint: str | None
) -> tuple[str, str, str] | ApiResponse:
    match = _RESOURCE_COORDS_RE.match(resource)
    if match:
        project, region = match.groups()
        return project, region, resource

    if target == "agent_runtime" and endpoint and is_agent_runtime_url(endpoint):
        try:
            validate_agent_runtime_url(endpoint)
        except click.UsageError as exc:
            return error_response(502, "command_failed", str(exc))
        region, parsed_res = parse_agent_runtime_service_url(endpoint)
        if not re.fullmatch(REGION_PATTERN, region):
            return error_response(
                502, "command_failed", "Agent Runtime endpoint has an invalid location."
            )
        clean_res = parsed_res.removesuffix("/api")
        rematch = _RESOURCE_COORDS_RE.match(clean_res)
        if rematch:
            return rematch.group(1), region, clean_res

    return error_response(
        502,
        "command_failed",
        f"Could not parse project and region from resource '{resource}'.",
    )


def _is_https_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and bool(parts.netloc)


def _refresh_viewer_credentials(creds: Any) -> ApiResponse | None:
    refresh = getattr(creds, "refresh", None)
    if not callable(refresh):
        return None
    # Lazy import keeps `google.auth` off CLI cold start.
    import google.auth.exceptions
    from google.auth.transport.requests import Request

    try:
        refresh(Request())
    except google.auth.exceptions.GoogleAuthError as exc:
        logger.warning("Could not refresh viewer credentials: %s", type(exc).__name__)
        return error_response(
            401,
            "not_signed_in",
            f"Could not refresh Google Cloud sign-in ({type(exc).__name__}). "
            f"Run `{SIGN_IN_COMMAND}`.",
        )
    return None


def _looks_like_json(content_type: str, body: bytes) -> bool:
    if "json" in content_type.lower():
        return True
    stripped = body.lstrip()
    return stripped.startswith((b"{", b"["))


def _send_api_or_stream(handler: BaseHTTPRequestHandler, response: ApiResponse) -> None:
    if response.stream is not None:
        _send_stream(
            handler,
            response.content_type,
            response.stream,
            getattr(response.stream, "close", None),
        )
        return
    _send_api(handler, response)


def _send_api(handler: BaseHTTPRequestHandler, response: ApiResponse) -> None:
    if response.hub_error:
        # An agent's own error body passes through too; only the hub's names the outcome.
        code = response.body["error"]["code"]
        _note_call(code=code)
        cast(Any, handler)._hub_error_code = code
    encoded = json.dumps(response.body, indent=2).encode("utf-8")
    _send_bytes(handler, response.status, response.content_type, encoded)


def _send_bytes(
    handler: BaseHTTPRequestHandler,
    status: int,
    content_type: str,
    body: bytes,
) -> None:
    _note_call(status=status)
    try:
        handler.send_response(HTTPStatus(status))
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.end_headers()
        if body:
            handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        logger.debug("Client disconnected before response completed: %s", handler.path)


def _send_stream(
    handler: BaseHTTPRequestHandler,
    content_type: str,
    chunks: Iterator[bytes],
    close_fn: Callable[[], None] | None = None,
) -> None:
    handler.close_connection = True
    _note_call(status=HTTPStatus.OK.value)
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Connection", "close")
    handler.end_headers()
    try:
        for chunk in chunks:
            handler.wfile.write(chunk)
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        logger.info("Deployed runtime stream client disconnected.")
    except OSError as exc:
        logger.warning("Deployed runtime stream interrupted: %s", exc)
        if "text/event-stream" in content_type.lower():
            frame = (
                f"data: {json.dumps({'error': f'Deployed runtime stream interrupted: {exc}'})}\n\n"
            ).encode()
            with contextlib.suppress(OSError):
                handler.wfile.write(frame)
                handler.wfile.flush()
    finally:
        if close_fn is not None:
            close_fn()
