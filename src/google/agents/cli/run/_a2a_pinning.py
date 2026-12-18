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

"""Origin pinning for the A2A client behind ``agents-cli run --mode a2a``.

An agent card is fetched from the user's ``--url``, but the card then declares
*its own* endpoints (``supportedInterfaces[].url``, which the legacy ``url`` /
``additionalInterfaces`` pair maps onto). The a2a-sdk sends to whatever the card
declares and never compares that host against the URL the card came from, so a
hostile — or merely compromised — card can aim the message at a third-party
host. With credentials attached as client-wide httpx default headers, that host
also received the caller's bearer token.

Two independent guards live here so neither is load-bearing on its own:

* :func:`create_pinned_client` rewrites every advertised endpoint back onto the
  origin of ``--url``, so the request goes where the user pointed it. This also
  restores reachability for agents whose card advertises an address the caller
  can't route to (``kubectl port-forward``, Agent Runtime passthrough). The
  card's query is dropped, a path with dot segments is not used, and a
  ``tenant`` (which HTTP+JSON puts in the path) that isn't a plain name is
  cleared. On an Agent Runtime base the card only picks the part after
  ``/reasoningEngines/<id>/api``: that host serves every Google Cloud API, so a
  card must not choose which one the caller's access token reaches.
* :class:`OriginPinnedAuth` attaches the caller's headers per request, and only
  when the outbound request is aimed at that origin and under the base's path
  root (``pinned_path_root``), with no encoded dot, slash or backslash and no
  ``;`` in the raw path. So whatever the first guard misses, a card still can't
  collect the token or aim it at another API on the same host.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Generator, Mapping
from typing import NamedTuple
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx
from a2a.client import A2ACardResolver, Client, ClientConfig, ClientFactory
from a2a.types import AgentCard, AgentInterface
from a2a.utils.constants import TransportProtocol

_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}
# An Agent Runtime passthrough path: (api root, engine id, rest under it).
_AGENT_RUNTIME_API_PATH = re.compile(r"(.*/reasoningEngines/([^/]+)/api)(/.*)?")
# A tenant HTTP+JSON may put in the path: a plain name, nothing else.
_TENANT = re.compile(r"[A-Za-z0-9_-]{1,128}")
# Raw-path spellings a server could decode into a different path than httpx's.
_UNSAFE_RAW_PATH = ("%2e", "%2f", "%5c", "%25", "\\", ";")


class Origin(NamedTuple):
    """A normalized (scheme, host, port) triple — the unit of trust here.

    Two URLs share an origin when all three match, so ``https://h/a`` and
    ``https://h:443/b`` are the same origin while ``http://h`` is not.
    """

    scheme: str
    host: str
    port: int


def origin_of(url: str | httpx.URL) -> Origin:
    """Return the normalized :class:`Origin` of *url*.

    ``httpx.URL`` already lowercases the scheme and host and drops a redundant
    default port, so parsing through it keeps the comparison free of the
    spoofing tricks that trip up raw string matching.
    """
    parsed = url if isinstance(url, httpx.URL) else httpx.URL(url)
    scheme = parsed.scheme.lower()
    return Origin(
        scheme=scheme,
        host=(parsed.host or "").lower(),
        port=parsed.port or _DEFAULT_PORTS.get(scheme, 0),
    )


class OriginPinnedAuth(httpx.Auth):
    """Attach credential headers only to requests aimed at a single origin.

    httpx merges client-level default headers into *every* request regardless
    of destination, which is why credentials must not be set that way on a
    client whose destination is chosen by remote data. As an ``httpx.Auth`` the
    decision is instead made per request, after the target URL is known.
    """

    def __init__(
        self, headers: Mapping[str, str], origin: Origin, path_root: str = ""
    ) -> None:
        self._headers = dict(headers)
        self._origin = origin
        self._path_root = path_root.rstrip("/")

    @property
    def origin(self) -> Origin:
        """The only origin these headers are ever sent to."""
        return self._origin

    @property
    def path_root(self) -> str:
        """The path these headers stay under; empty means any path."""
        return self._path_root

    def auth_flow(
        self, request: httpx.Request
    ) -> Generator[httpx.Request, httpx.Response, None]:
        """Inject the credential headers iff *request* targets ``origin`` and ``path_root``.

        Used for both sync and async clients: httpx's default
        ``async_auth_flow`` delegates here, which is safe because this does no
        I/O.
        """
        if self._allows(request.url):
            request.headers.update(self._headers)
        yield request

    def _allows(self, url: httpx.URL) -> bool:
        if origin_of(url) != self._origin:
            return False
        raw_path = url.raw_path.split(b"?", 1)[0].decode("ascii", "replace").lower()
        if any(unsafe in raw_path for unsafe in _UNSAFE_RAW_PATH):
            return False
        return _under_root(url.path, self._path_root)


def _under_root(path: str, root: str) -> bool:
    root = root.rstrip("/")
    return not root or path == root or path.startswith(f"{root}/")


class EndpointOutsideRootError(ValueError):
    """The card's selected endpoint is outside the path credentials stay under."""


def pinned_path_root(base_url: str) -> str:
    """The path credentials stay under for an A2A agent at ``base_url``.

    On Agent Runtime it is the engine's own ``.../reasoningEngines/<id>/api``;
    anywhere else it is the base's path (the A2A base the card was served from).
    """
    path = urlsplit(base_url).path
    api = _AGENT_RUNTIME_API_PATH.fullmatch(path)
    return api.group(1) if api else path.rstrip("/")


def select_interface(card: AgentCard, config: ClientConfig) -> AgentInterface | None:
    """Find the interface ``ClientFactory.create`` will choose for *card*."""
    client_set = config.supported_protocol_bindings or [TransportProtocol.JSONRPC]
    interfaces = list(card.supported_interfaces)
    find_best = getattr(ClientFactory, "_find_best_interface", None)

    def _best(proto: str) -> AgentInterface | None:
        if find_best is not None:
            return find_best(interfaces, protocol_bindings=[proto])
        return next((i for i in interfaces if i.protocol_binding == proto), None)

    if config.use_client_preference:
        for proto in client_set:
            selected = _best(proto)
            if selected:
                return selected
    else:
        for iface in interfaces:
            if iface.protocol_binding in client_set:
                selected = _best(iface.protocol_binding)
                if selected:
                    return selected
    return None


async def create_pinned_client(
    base_url: str, config: ClientConfig, *, refuse_outside_root: bool = False
) -> tuple[Client, list[str]]:
    """Resolve the agent at ``base_url`` into a client that can only talk to it.

    Returns the client and the off-origin URL of the selected transport if it
    was rewritten onto ``base_url``'s origin, or an empty list if the selected
    transport was already same-origin.

    When the selected endpoint, once pinned, is outside ``pinned_path_root``,
    ``OriginPinnedAuth`` won't send credentials to it, so the agent will likely
    refuse the call. That is logged as a warning, or raised as
    ``EndpointOutsideRootError`` with ``refuse_outside_root``.

    This exists as one function because the ordering is a security invariant,
    not a style choice: ``ClientFactory.create`` reads its transport endpoint
    straight out of the card and never compares it to ``base_url``, so the card
    must be pinned in between. Keeping resolve/pin/create together means a
    caller cannot accidentally build an unpinned client.
    """
    if config.httpx_client is None:
        raise ValueError("config.httpx_client is required")
    card = await A2ACardResolver(config.httpx_client, base_url).get_agent_card()
    selected = select_interface(card, config)
    redirected = (
        [selected.url]
        if selected and origin_of(selected.url) != origin_of(base_url)
        else []
    )
    pin_card_to_origin(card, base_url)
    root = pinned_path_root(base_url)
    if selected and not _under_root(urlsplit(selected.url).path, root):
        message = (
            f"The agent card's endpoint {selected.url} is outside {root or '/'}, "
            "so no credentials are sent to it."
        )
        if refuse_outside_root:
            raise EndpointOutsideRootError(message)
        logging.warning(message)
    return ClientFactory(config).create(card), redirected


def pin_card_to_origin(card: AgentCard, base_url: str) -> list[str]:
    """Rewrite *card*'s advertised endpoints onto the origin of ``base_url``.

    Mutates every entry of ``card.supported_interfaces`` in place, same-origin
    ones included. Scheme, host and port become ``base_url``'s and the query is
    dropped; the path is the card's when it is safe (see ``_pinned_path``), so
    an agent that serves its card at one path and its RPC endpoint at another
    keeps working, while the destination stays the one the user asked for.

    Returns the distinct off-origin URLs that were rewritten, in the order
    encountered.
    """
    target = origin_of(base_url)
    rewritten: list[str] = []
    for interface in card.supported_interfaces:
        if origin_of(interface.url) != target and interface.url not in rewritten:
            rewritten.append(interface.url)
        interface.url = _with_origin(interface.url, base_url)
        # HTTP+JSON sends to `{url}/{tenant}{method}`, so a tenant is path too.
        if interface.tenant and not _TENANT.fullmatch(interface.tenant):
            interface.tenant = ""
    return rewritten


def _with_origin(url: str, base_url: str) -> str:
    """Return *url*'s safe path re-hosted on ``base_url``'s origin, with no query."""
    base = urlsplit(base_url)
    return urlunsplit((base.scheme, base.netloc, _pinned_path(url, base.path), "", ""))


def _pinned_path(url: str, base_path: str) -> str:
    """The path a card URL may send to, else ``base_path``.

    ``base_path`` is the endpoint the card was just served from, one the caller
    already trusts. It is used when the card's path is empty or has a dot
    segment, and, on an Agent Runtime base, when the card's path is not under
    the same engine's ``/api``. A template card may name the project by id
    where the base uses its number, so only the part after
    ``/reasoningEngines/<id>/api`` is taken from the card.
    """
    path = urlsplit(url).path
    if not path or _has_dot_segment(path):
        return base_path
    base_api = _AGENT_RUNTIME_API_PATH.fullmatch(base_path)
    if base_api is None:
        return path
    card_api = _AGENT_RUNTIME_API_PATH.fullmatch(path)
    if card_api is None or card_api.group(2) != base_api.group(2):
        return base_path
    return base_api.group(1) + (card_api.group(3) or "")


def _has_dot_segment(path: str) -> bool:
    """True when ``path``, percent-decoded (twice over), has a ``.`` or ``..`` segment."""
    decoded = unquote(unquote(path))
    return "\\" in decoded or any(seg in (".", "..") for seg in decoded.split("/"))
