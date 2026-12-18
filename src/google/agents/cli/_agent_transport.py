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

"""How agents-cli talks to a deployed agent: auth headers, endpoints and streams.

`agents-cli run --url`, `agents-cli publish` (card fetch), and the hub's
deployed runtime proxy all go through this module, so an auth rule or a
protocol detail changes in one place. Each caller renders what comes back
itself: `run` prints it, the hub forwards it as ADK event JSON.

Which token goes where (`auth_headers`):

- A loopback URL gets no token.
- An Agent Runtime host (`https://<location>-aiplatform.googleapis.com`) gets
  an OAuth access token in `Authorization`. No other host ever gets one.
- Any other host gets an ID token. `run` sends it in `Authorization`; the hub
  sends it in `X-Serverless-Authorization`, which only a plain
  `https://<name>.run.app` URL may receive. Cloud Run verifies that header and
  strips its signature before the agent sees it.

Where a deployed agent's URL may come from is the caller's rule: `run` takes
the `--url` the person typed, the hub only builds it from deployment
coordinates or reads it from the Cloud Run Admin API.
"""

from __future__ import annotations

import base64
import json
import re
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
import requests
from a2a.client import ClientConfig
from a2a.types import (
    Message,
    Part,
    Role,
    SendMessageRequest,
    StreamResponse,
    TaskState,
    TaskStatus,
)
from a2a.utils.constants import (
    AGENT_CARD_WELL_KNOWN_PATH,
    PROTOCOL_VERSION_1_0,
    VERSION_HEADER,
    TransportProtocol,
)
from google.protobuf.json_format import MessageToDict

from google.agents.cli._remote import (
    build_agent_runtime_passthrough_url,
    is_legacy_agent_runtime_url,
    is_loopback_url,
    parse_agent_runtime_service_url,
)
from google.agents.cli.run._a2a_pinning import (
    OriginPinnedAuth,
    create_pinned_client,
    origin_of,
    pinned_path_root,
)

AUTHORIZATION = "Authorization"
SERVERLESS_AUTHORIZATION = "X-Serverless-Authorization"
# The ADK user id `agents-cli run` uses, so a --session-id from one run
# resolves on the next.
CLI_USER_ID = "cli-user"

# Lowercase hosts only: no userinfo, port or uppercase that the URL parser and
# the HTTP client could read differently.
_AGENT_RUNTIME_HOST = re.compile(r"[a-z0-9-]+-aiplatform\.googleapis\.com")
_RUN_APP_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.run\.app")
_QUERY_TIMEOUT = 30
_STREAM_TIMEOUT = 120
_A2A_CARD_TIMEOUT = 30
_A2A_TIMEOUT = 120
# Size caps on what a deployed agent sends back.
_MAX_LINE_BYTES = 1024 * 1024
_MAX_ERROR_BYTES = 64 * 1024
_MAX_CARD_TEXT = 1024 * 1024
# What one A2A reply (card, or a whole streamed answer) may add up to.
_MAX_A2A_REPLY_BYTES = 16 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024

# Final states that carry no reply. A canceled task is final too, and like a failed
# one usually ends without an artifact, so it would otherwise print nothing.
_A2A_FAILED_STATES = (
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_REJECTED,
    TaskState.TASK_STATE_CANCELED,
)


class AgentCredentials(Protocol):
    """Mints the tokens `auth_headers` hands out."""

    def access_token(self) -> str:
        """An OAuth access token, sent only to Agent Runtime hosts."""
        ...

    def id_token(self, audience: str) -> str:
        """A Google ID token for `audience` (the URL's origin)."""
        ...


class UntrustedEndpointError(ValueError):
    """The URL may not receive the token the caller asked for."""


class AgentHttpError(Exception):
    """A deployed agent answered with an HTTP error."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class ReplyTooLargeError(ValueError):
    """A deployed agent sent a reply or event line over the size cap."""


class AgentCardNotFoundError(Exception):
    """No candidate base served an A2A agent card."""

    def __init__(self, failures: Sequence[tuple[str, int, str]]) -> None:
        super().__init__("Failed to fetch agent card")
        # (card URL, HTTP status, body) for each base tried, in order.
        self.failures = list(failures)


def is_agent_runtime_host(url: str) -> bool:
    """True for `https://<location>-aiplatform.googleapis.com/...` exactly."""
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and "\\" not in url
        and bool(_AGENT_RUNTIME_HOST.fullmatch(parts.netloc))
    )


def is_run_app_url(url: str) -> bool:
    """True for `https://<name>.run.app/...` with nothing else in the authority."""
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and "\\" not in url
        and bool(_RUN_APP_HOST.fullmatch(parts.netloc))
    )


def auth_headers(
    url: str, credentials: AgentCredentials, *, id_token_header: str = AUTHORIZATION
) -> dict[str, str]:
    """The auth header for a request to `url`, following the module's rules."""
    if is_loopback_url(url):
        return {}
    if is_agent_runtime_host(url):
        return {AUTHORIZATION: f"Bearer {credentials.access_token()}"}
    if id_token_header == SERVERLESS_AUTHORIZATION and not is_run_app_url(url):
        raise UntrustedEndpointError(
            f"{SERVERLESS_AUTHORIZATION} goes only to https://<name>.run.app URLs."
        )
    parts = urlsplit(url)
    audience = f"{parts.scheme}://{parts.netloc}"
    return {id_token_header: f"Bearer {credentials.id_token(audience)}"}


def a2a_card_bases(service_url: str, app_name: str) -> list[str]:
    """Where to look for an agent's A2A card, in order.

    A bare Agent Runtime resource URL becomes its `/api` passthrough base (A2A
    on the legacy Reasoning Engine API is not supported). The card's location
    can't be known from a URL alone, so three layouts are tried in order:
    `/a2a/{app_name}` (when `app_name` is set, for Python ADK apps named after
    the agent or directory), `/a2a/app` (the default template `A2A_NAME="app"`,
    skipped when `app_name` is already `"app"`), then the root (Go and the A2A
    spec's canonical location).
    """
    if is_legacy_agent_runtime_url(service_url):
        location, runtime_resource = parse_agent_runtime_service_url(service_url)
        service_url = build_agent_runtime_passthrough_url(location, runtime_resource)
    bases: list[str] = []
    if app_name:
        bases.append(f"{service_url}/a2a/{app_name}")
    if app_name != "app":
        bases.append(f"{service_url}/a2a/app")
    bases.append(service_url)
    return bases


def find_a2a_base(bases: Sequence[str], headers: Mapping[str, str]) -> str:
    """The first base that serves an agent card; raises `AgentCardNotFoundError`.

    The body is streamed and asked for uncompressed: a found card isn't read
    here, and at most 1 MiB of a failed probe is read and kept.
    """
    failures: list[tuple[str, int, str]] = []
    probe_headers = {**headers, "Accept-Encoding": "identity"}
    for base in bases:
        card_url = f"{base}{AGENT_CARD_WELL_KNOWN_PATH}"
        with httpx.stream(
            "GET", card_url, headers=probe_headers, timeout=_A2A_CARD_TIMEOUT
        ) as resp:
            if resp.status_code == 200:
                return base
            text = _httpx_text_upto(resp, _MAX_CARD_TEXT)
        failures.append((card_url, resp.status_code, text))
    raise AgentCardNotFoundError(failures)


def _httpx_text_upto(resp: httpx.Response, limit: int) -> str:
    """Up to `limit` raw bytes of the body as text; a compressed body isn't read."""
    if not _uncompressed(resp):
        return "(compressed body not read)"
    data = bytearray()
    for chunk in resp.iter_raw():
        data += chunk
        if len(data) >= limit:
            break
    return bytes(data[:limit]).decode("utf-8", errors="replace")


def _uncompressed(resp: httpx.Response) -> bool:
    encoding = resp.headers.get("content-encoding", "").strip().lower()
    return encoding in ("", "identity")


def a2a_http_client(base_url: str, headers: Mapping[str, str]) -> httpx.AsyncClient:
    """An httpx client that sends `headers` only under `base_url`'s origin and path root.

    Headers ride on an origin-pinned auth rather than as client-wide defaults,
    which httpx would attach to every request no matter which host the agent
    card sends us to. Every request asks for an uncompressed reply and each
    response body is capped at 16 MiB in total, so the cap counts what is
    decoded; a compressed reply is refused. Both are event hooks rather than a
    custom transport, which would turn off httpx's proxy settings from the
    environment (`HTTPS_PROXY`, `NO_PROXY`).
    """
    req_headers = dict(headers)
    # On the 0.3 compatibility path this header gets overwritten, so it is safe
    # to send to older agents.
    req_headers.setdefault(VERSION_HEADER, PROTOCOL_VERSION_1_0)
    auth = OriginPinnedAuth(req_headers, origin_of(base_url), pinned_path_root(base_url))
    return httpx.AsyncClient(
        auth=auth,
        timeout=_A2A_TIMEOUT,
        event_hooks={
            "request": [_ask_uncompressed],
            "response": [_reply_cap(_MAX_A2A_REPLY_BYTES)],
        },
    )


async def _ask_uncompressed(request: httpx.Request) -> None:  # noqa: RUF029 (httpx awaits async-client hooks)
    request.headers["Accept-Encoding"] = "identity"


def _reply_cap(limit: int) -> Callable[[httpx.Response], Awaitable[None]]:
    async def cap(response: httpx.Response) -> None:
        if not _uncompressed(response):
            await response.aclose()
            raise ReplyTooLargeError(
                "The agent sent a compressed reply "
                f"({response.headers['content-encoding']}); only uncompressed "
                "replies are read."
            )
        response.stream = _CappedStream(response.stream, limit)

    return cap


class _CappedStream(httpx.AsyncByteStream):
    def __init__(self, inner: Any, limit: int) -> None:
        self._inner = inner
        self._limit = limit

    async def __aiter__(self) -> AsyncIterator[bytes]:
        total = 0
        async for chunk in self._inner:
            total += len(chunk)
            if total > self._limit:
                raise ReplyTooLargeError(
                    f"The agent's reply is over {self._limit} bytes."
                )
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


def a2a_client_config(http_client: httpx.AsyncClient) -> ClientConfig:
    """The a2a-sdk client config both callers use."""
    return ClientConfig(
        httpx_client=http_client,
        # INVARIANT: keep JSONRPC here. The a2a-sdk v0.3 compat transport is
        # JSON-RPC only; dropping it silently breaks consuming v0.3 agents.
        supported_protocol_bindings=[
            TransportProtocol.JSONRPC,
            TransportProtocol.HTTP_JSON,
        ],
    )


def a2a_message(parts: Sequence[Part], context_id: str | None) -> Message:
    """A user message; `context_id` continues an A2A conversation."""
    return Message(
        message_id=str(uuid.uuid4()),
        role=Role.ROLE_USER,
        parts=list(parts),
        context_id=context_id or "",
    )


def a2a_failure_reason(status: TaskStatus) -> str | None:
    """The agent's reason when an A2A task ended failed, rejected or canceled."""
    if status.state not in _A2A_FAILED_STATES:
        return None
    reason = " ".join(p.text for p in status.message.parts if p.text)
    state = TaskState.Name(status.state).removeprefix("TASK_STATE_").lower()
    return reason or f"task {state}"


async def stream_a2a(
    base_url: str,
    parts: Sequence[Part],
    headers: Mapping[str, str],
    *,
    context_id: str | None,
) -> AsyncIterator[StreamResponse]:
    """Send one message to the A2A agent at `base_url` and yield its replies.

    `base_url`, not the agent card, decides where the message goes: see
    `run/_a2a_pinning.py` for why a card's own endpoints are not trusted with
    the caller's credentials.

    The a2a-sdk reads the card and each SSE event whole, with no size limit of
    its own; `a2a_http_client` caps each response body at 16 MiB. httpx's
    timeout applies to each phase (connect, every read, write), not to the
    whole reply, so an agent that keeps sending slowly is bounded by the byte
    cap, not by time.
    """
    async with a2a_http_client(base_url, headers) as http_client:
        client, _ = await create_pinned_client(
            base_url, a2a_client_config(http_client), refuse_outside_root=True
        )
        request = SendMessageRequest(message=a2a_message(parts, context_id))
        async for chunk in client.send_message(request):
            yield chunk


_A2A_FLUSH_STATES = frozenset(
    {
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_INPUT_REQUIRED,
        TaskState.TASK_STATE_AUTH_REQUIRED,
    }
)


def a2a_reply_parts(chunk: StreamResponse) -> list[Part]:
    """The parts of a reply chunk, in order."""
    if chunk.HasField("artifact_update"):
        return list(chunk.artifact_update.artifact.parts)
    if chunk.HasField("task"):
        return [p for artifact in chunk.task.artifacts for p in artifact.parts]
    if chunk.HasField("message"):
        return list(chunk.message.parts)
    return []


def a2a_chunk_status(chunk: StreamResponse) -> TaskStatus | None:
    """The task status a chunk reports, if any."""
    if chunk.HasField("task"):
        return chunk.task.status
    if chunk.HasField("status_update"):
        return chunk.status_update.status
    return None


def a2a_chunk_context_id(chunk: StreamResponse) -> str:
    """The A2A context id a chunk carries, or empty."""
    for field in ("artifact_update", "task", "status_update"):
        if chunk.HasField(field):
            return getattr(chunk, field).context_id
    return ""


class A2aReplyDeltaReader:
    """Extract only newly added A2A reply parts across streamed chunks.

    A2A streaming servers emit token deltas and may close with a replacing
    ``TaskArtifactUpdateEvent`` (`append=False`, `last_chunk=True`) or a final
    ``Task`` snapshot carrying the same artifact id. Tracking rendered text per
    artifact id ensures terminal `run --mode a2a` prints each reply once.
    """

    def __init__(self) -> None:
        self._printed: dict[str, str] = {}
        self._seen_artifacts: set[str] = set()

    def parts_for_chunk(self, chunk: StreamResponse) -> list[Part]:
        if chunk.HasField("artifact_update"):
            update = chunk.artifact_update
            render_parts = list(update.artifact.parts)
            artifact_id = update.artifact.artifact_id
            if artifact_id:
                self._seen_artifacts.add(artifact_id)
            shown = self._printed.get(artifact_id, "")
            text = "".join(part.text for part in render_parts)
            full = shown + text if update.append else text
            self._printed[artifact_id] = full
            if (
                not update.append
                and shown
                and render_parts
                and all(part.text for part in render_parts)
            ):
                if full.startswith(shown):
                    suffix = full[len(shown) :]
                    return [Part(text=suffix)] if suffix else []
                if shown.endswith(full):
                    # The whole reply can leave out what streamed before a tool call.
                    return []
            return render_parts
        if chunk.HasField("task"):
            parts: list[Part] = []
            for artifact in chunk.task.artifacts:
                artifact_id = artifact.artifact_id
                if artifact_id and artifact_id in self._seen_artifacts:
                    continue
                if artifact_id:
                    self._seen_artifacts.add(artifact_id)
                parts.extend(artifact.parts)
            return parts
        if chunk.HasField("message"):
            return list(chunk.message.parts)
        return []


def _merge_adk_parts(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Copy and merge parts, coalescing adjacent plain-text parts."""
    merged = [dict(part) for part in existing]
    for part in incoming:
        copied = dict(part)
        if (
            merged
            and set(merged[-1].keys()) == {"text"}
            and set(copied.keys()) == {"text"}
        ):
            merged[-1]["text"] += copied["text"]
        else:
            merged.append(copied)
    return merged


def _adk_event(
    parts: list[dict[str, Any]],
    *,
    author: str,
    invocation_id: str,
    partial: bool = False,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "invocationId": invocation_id,
        "author": author,
        "timestamp": time.time(),
        "content": {"role": "model", "parts": parts},
    }
    if partial:
        event["partial"] = True
    return event


def a2a_events_as_adk(
    chunks: Iterator[StreamResponse], *, author: str, invocation_id: str
) -> Iterator[dict[str, Any]]:
    """ADK event JSON for an A2A reply, folding streamed deltas into one reply.

    Streamed ``artifact_update`` deltas with ``last_chunk=False`` emit
    ``partial=True`` ADK events and are replaced by one complete non-partial
    event when ``last_chunk=True`` arrives or when the task completes/ends. A
    failed, rejected, or canceled task ends the stream with ``{"error": ...}``.
    """
    open_artifacts: dict[str, list[dict[str, Any]]] = {}
    finalized_artifacts: set[str] = set()

    def flush_open() -> Iterator[dict[str, Any]]:
        for art_id, acc_parts in list(open_artifacts.items()):
            if acc_parts:
                yield _adk_event(acc_parts, author=author, invocation_id=invocation_id)
            if art_id:
                finalized_artifacts.add(art_id)
        open_artifacts.clear()

    for chunk in chunks:
        if chunk.HasField("artifact_update"):
            update = chunk.artifact_update
            art_id = update.artifact.artifact_id
            parts = [p for p in map(_adk_part, update.artifact.parts) if p]
            if update.last_chunk:
                if update.append:
                    final_parts = _merge_adk_parts(open_artifacts.pop(art_id, []), parts)
                else:
                    open_artifacts.pop(art_id, None)
                    final_parts = _merge_adk_parts([], parts)
                if final_parts:
                    yield _adk_event(
                        final_parts, author=author, invocation_id=invocation_id
                    )
                if art_id:
                    finalized_artifacts.add(art_id)
            else:
                stream_parts = [dict(p) for p in parts if "text" in p]
                if update.append:
                    open_artifacts[art_id] = _merge_adk_parts(
                        open_artifacts.get(art_id, []), parts
                    )
                    if stream_parts:
                        yield _adk_event(
                            stream_parts,
                            author=author,
                            invocation_id=invocation_id,
                            partial=True,
                        )
                else:
                    was_open = art_id in open_artifacts
                    open_artifacts[art_id] = _merge_adk_parts([], parts)
                    if not was_open and stream_parts:
                        yield _adk_event(
                            stream_parts,
                            author=author,
                            invocation_id=invocation_id,
                            partial=True,
                        )
        elif chunk.HasField("task"):
            for artifact in chunk.task.artifacts:
                art_id = artifact.artifact_id
                if art_id and art_id in finalized_artifacts:
                    continue
                open_artifacts.pop(art_id, None)
                parts = [p for p in map(_adk_part, artifact.parts) if p]
                if parts:
                    yield _adk_event(
                        _merge_adk_parts([], parts),
                        author=author,
                        invocation_id=invocation_id,
                    )
                if art_id:
                    finalized_artifacts.add(art_id)
        elif chunk.HasField("message"):
            yield from flush_open()
            parts = [p for p in map(_adk_part, chunk.message.parts) if p]
            if parts:
                yield _adk_event(parts, author=author, invocation_id=invocation_id)

        status = a2a_chunk_status(chunk)
        if status is not None:
            reason = a2a_failure_reason(status)
            if reason:
                open_artifacts.clear()
                yield {"error": reason}
                return
            if status.state in _A2A_FLUSH_STATES:
                yield from flush_open()

    yield from flush_open()


def _adk_part(part: Part) -> dict[str, Any] | None:
    if part.text:
        return {"text": part.text}
    if part.url:
        return {"fileData": {"fileUri": part.url, "mimeType": part.media_type}}
    if part.raw:
        data = base64.urlsafe_b64encode(part.raw).decode("ascii")
        return {"inlineData": {"data": data, "mimeType": part.media_type}}
    if part.HasField("data"):
        return {"text": json.dumps(MessageToDict(part.data), indent=2)}
    return None


def create_stream_query_session(
    service_url: str, headers: Mapping[str, str], *, user_id: str
) -> str:
    """Create a session on a legacy Agent Runtime engine through `:query`."""
    with requests.post(
        f"{service_url}:query",
        headers=dict(headers),
        json={"class_method": "async_create_session", "input": {"user_id": user_id}},
        stream=True,
        timeout=_QUERY_TIMEOUT,
        allow_redirects=False,
    ) as resp:
        # Redirects are not followed, so a 3xx is a failure too.
        if not 200 <= resp.status_code < 300:
            raise AgentHttpError(resp.status_code, _error_text(resp))
        body = _read_capped(resp, _MAX_LINE_BYTES)
    try:
        output = json.loads(body).get("output")
    except (ValueError, AttributeError):
        output = None
    session_id = output.get("id") if isinstance(output, dict) else None
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("Agent Runtime returned a session with no ID.")
    return session_id


def stream_query_events(
    service_url: str,
    message: str | dict[str, Any],
    headers: Mapping[str, str],
    *,
    user_id: str,
    session_id: str,
) -> Iterator[dict[str, Any]]:
    """ADK events from a legacy Agent Runtime engine's `:streamQuery`.

    The engine answers newline-delimited JSON, one ADK event per line; lines
    that aren't JSON objects are skipped. Some engines wrap each event as
    `{"output": <event>}`; the event is unwrapped.
    """
    payload = {
        "class_method": "async_stream_query",
        "input": {"user_id": user_id, "session_id": session_id, "message": message},
    }
    with requests.post(
        f"{service_url}:streamQuery",
        headers=dict(headers),
        json=payload,
        stream=True,
        timeout=_STREAM_TIMEOUT,
        allow_redirects=False,
    ) as resp:
        if not 200 <= resp.status_code < 300:
            raise AgentHttpError(resp.status_code, _error_text(resp))
        for line in _capped_lines(resp, _MAX_LINE_BYTES):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and set(event) == {"output"}:
                event = event["output"]
            if isinstance(event, dict):
                yield event


def _read_capped(resp: requests.Response, limit: int) -> bytes:
    """Up to `limit` bytes of a streamed body; raises `ReplyTooLargeError` past it."""
    data = bytearray()
    for chunk in resp.iter_content(chunk_size=_READ_CHUNK_BYTES):
        data += chunk
        if len(data) > limit:
            raise ReplyTooLargeError(f"The agent's reply is over {limit} bytes.")
    return bytes(data)


def _error_text(resp: requests.Response) -> str:
    """The start of an error body, at most `_MAX_ERROR_BYTES`."""
    data = bytearray()
    for chunk in resp.iter_content(chunk_size=_READ_CHUNK_BYTES):
        data += chunk
        if len(data) >= _MAX_ERROR_BYTES:
            break
    return bytes(data[:_MAX_ERROR_BYTES]).decode("utf-8", errors="replace")


def _capped_lines(resp: requests.Response, limit: int) -> Iterator[bytes]:
    """The body's lines; raises `ReplyTooLargeError` for a line over `limit` bytes."""
    pending = b""
    for chunk in resp.iter_content(chunk_size=_READ_CHUNK_BYTES):
        pending += chunk
        *lines, pending = pending.split(b"\n")
        for line in lines:
            if len(line) > limit:
                raise ReplyTooLargeError(f"An event line is over {limit} bytes.")
            yield line
        if len(pending) > limit:
            raise ReplyTooLargeError(f"An event line is over {limit} bytes.")
    if pending:
        yield pending
