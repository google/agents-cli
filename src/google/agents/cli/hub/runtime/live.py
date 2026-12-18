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

"""ADK's `/run_live` WebSocket, relayed between the browser and an agent runtime.

Both runtime proxies (local and Cloud Run; Agent Runtime is refused for now)
hand a WebSocket upgrade to `serve_live`; they only decide where the agent is
and which headers reach it as the person (`open_upstream`). Everything else is
here, the same for both:

- Only `GET <runtime>/run_live` upgrades; any other upgrade is `404`. A
  browser always sends `Origin` on a WebSocket, so one without it is `403`
  (the server has already checked the value: the hub's own origin locally,
  the instance's public URL on the team instance). The upgrade offers the
  subprotocol `acc.live`, which the hub answers.
- The query is rebuilt from four checked keys (`app_name`, `user_id`,
  `session_id`, `modalities` of `TEXT`, `AUDIO` or `VIDEO`); any other runtime key is
  refused, so options such as `save_live_blob` can't be switched on.
- Browser messages must be JSON text objects whose top-level keys are among
  those ADK's `LiveRequest` reads for a turn (`content`, `blob` of
  `audio/pcm` or an `image/jpeg` camera frame, `close`, `audio_stream_end`, `activity_start`,
  `activity_end`). What sits under `content` (its parts) is forwarded as
  `/run_sse` forwards a message, for ADK to validate. Each message is
  re-encoded before it goes upstream. A message is capped at
  `MAX_CLIENT_MESSAGE_BYTES` and `_MAX_FRAGMENTS` frames; every frame the
  browser sends costs its payload plus `_FRAME_OVERHEAD` against
  `MAX_CLIENT_SESSION_BYTES`; a session lasts at most `MAX_SESSION_SECONDS`;
  an agent message is capped at `MAX_AGENT_MESSAGE_BYTES`.
- A close on either side closes the other with the same code and reason. A
  failure before the relay starts (bad query, no sign-in, the agent refused)
  accepts the socket and closes it at once with `4000 + HTTP status` and the
  message as the reason, so the page can say what went wrong.

IAP checks only the upgrade request and nothing after it
(https://cloud.google.com/iap/docs/sessions-howto#websocket_requests), and
Cloud Run counts a WebSocket as one request under the service's request
timeout (https://cloud.google.com/run/docs/triggering/websockets), so the
session cap is what bounds a socket opened as the person.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import Protocol
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus
from websockets.frames import Frame, Opcode
from websockets.http11 import Request
from websockets.protocol import State
from websockets.server import ServerProtocol
from websockets.sync.client import connect as ws_connect
from websockets.typing import Subprotocol

from google.agents.cli.hub.api import ApiResponse, error_response
from google.agents.cli.hub.runner import ParamError, name_param

logger = logging.getLogger(__name__)
# Pinned at INFO: websockets logs every request header at DEBUG, and some carry credentials.
PROTOCOL_LOGGER = logging.getLogger(f"{__name__}.protocol")
PROTOCOL_LOGGER.setLevel(logging.INFO)

LIVE_PATH = "/run_live"
# What the hub answers in `Sec-WebSocket-Protocol`; the page offers it first.
LIVE_SUBPROTOCOL = "acc.live"

# A 100 ms chunk of 16 kHz PCM is about 4 KiB as base64; a typed turn far less.
MAX_CLIENT_MESSAGE_BYTES = 256 * 1024
# Ten minutes of 16 kHz PCM as base64 JSON is about 26 MiB.
MAX_CLIENT_SESSION_BYTES = 64 * 1024 * 1024
MAX_AGENT_MESSAGE_BYTES = 4 * 1024 * 1024
# IAP and the person's ID token are checked only at the upgrade, so a session is bounded.
MAX_SESSION_SECONDS = 600.0

_OPEN_TIMEOUT_SECONDS = 30.0
_CONNECT_ATTEMPT_SECONDS = 10.0
_MIN_HANDSHAKE_SECONDS = 1.0
_CLOSE_TIMEOUT_SECONDS = 5.0
_READ_BYTES = 65536
# Charged per browser frame on top of its payload, so empty frames still spend the budget.
_FRAME_OVERHEAD = 16
_MAX_FRAGMENTS = 1024

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# VIDEO is ADK's avatar reply: the agent answers as a video (Live Avatar, a Vertex AI feature).
_MODALITIES = frozenset({"TEXT", "AUDIO", "VIDEO"})
_QUERY_KEYS = frozenset({"app_name", "user_id", "session_id", "modalities"})
_MESSAGE_KEYS = frozenset(
    {"content", "blob", "close", "audio_stream_end", "activity_start", "activity_end"}
)
_BLOB_MIME_PREFIX = "audio/pcm"
# A camera frame: ADK sends `image/*` blobs to a Gemini Live model as video input.
_BLOB_FRAME_MIME = "image/jpeg"
_BLOB_MIME_KEYS = ("mime_type", "mimeType")
# Close codes a peer may not send in a close frame (RFC 6455, 7.4.1).
_UNSENDABLE_CODES = frozenset({1005, 1006, 1015})
# What the audit line records for a browser that went away without a close frame.
_ABNORMAL = 1006
_POLICY = 1008
_UNSUPPORTED_DATA = 1003
_INTERNAL_ERROR = 1011
_NORMAL = 1000
# A close reason is at most 123 bytes of UTF-8.
_MAX_REASON_BYTES = 123


@dataclass(frozen=True)
class LiveQuery:
    """The checked `/run_live` query: whose session, and how the agent answers."""

    app_name: str
    user_id: str
    session_id: str
    modalities: tuple[str, ...]

    def upstream_query(self) -> str:
        pairs = [
            ("app_name", self.app_name),
            ("user_id", self.user_id),
            ("session_id", self.session_id),
            *(("modalities", m) for m in self.modalities),
        ]
        return urlencode(pairs)


@dataclass(frozen=True)
class LiveUpstream:
    """Where the agent's `/run_live` is (`ws://` or `wss://`, query included) and the headers that reach it."""

    url: str
    headers: Mapping[str, str]


class LiveConnection(Protocol):
    """The agent's side of the relay; `websockets.sync.client.ClientConnection` fits it."""

    def send(self, message: str) -> None: ...

    def recv(self) -> str | bytes: ...

    def close(self, code: int = _NORMAL, reason: str = "") -> None: ...


class LiveUpstreamError(Exception):
    """The agent's runtime refused the live connection or could not be reached."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


LiveConnector = Callable[[LiveUpstream], LiveConnection]


@dataclass(frozen=True)
class LiveEnd:
    """How a relayed session ended, for the team instance's audit line."""

    app_name: str
    outcome: str
    close_code: int
    duration_ms: int
    client_messages: int
    agent_messages: int


def is_websocket_upgrade(headers: Message) -> bool:
    """Whether the request asks to become a WebSocket."""
    return headers.get("Upgrade", "").strip().lower() == "websocket"


def connect_upstream(upstream: LiveUpstream) -> LiveConnection:
    """Open the agent's `/run_live` with the person's headers, which reach only `upstream.url`.

    The hub opens the TCP connection itself and hands it over: websockets 17.1+
    follows redirects in its threading client, but never with a socket it was
    given ("cannot follow redirect ... with a preexisting socket"), and a
    given socket also skips any proxy from the environment.
    """
    for name, value in upstream.headers.items():
        if _CONTROL_CHARS.search(name) or _CONTROL_CHARS.search(value):
            raise LiveUpstreamError(
                500, "The hub refused a header with a control character."
            )
    parts = urlsplit(upstream.url)
    secure = parts.scheme == "wss"
    if parts.scheme not in ("ws", "wss") or not parts.hostname:
        raise LiveUpstreamError(500, "The agent's live address is not a WebSocket URL.")
    deadline = time.monotonic() + _OPEN_TIMEOUT_SECONDS
    try:
        sock = _open_socket(
            parts.hostname, parts.port or (443 if secure else 80), deadline
        )
    except OSError as exc:
        raise LiveUpstreamError(
            502, f"Could not open the agent's live connection ({type(exc).__name__})."
        ) from exc
    try:
        return ws_connect(
            upstream.url,
            sock=sock,
            proxy=None,
            additional_headers=dict(upstream.headers),
            max_size=MAX_AGENT_MESSAGE_BYTES,
            open_timeout=max(deadline - time.monotonic(), _MIN_HANDSHAKE_SECONDS),
            close_timeout=_CLOSE_TIMEOUT_SECONDS,
            # No permessage-deflate: nothing to inflate past the size cap.
            compression=None,
        )
    except (InvalidHandshake, OSError, ValueError) as exc:
        sock.close()
        refused = exc if isinstance(exc, InvalidStatus) else exc.__cause__
        if isinstance(refused, InvalidStatus):
            status = refused.response.status_code
            if 300 <= status < 400:
                raise LiveUpstreamError(
                    502,
                    "The agent answered with a redirect, which the hub doesn't follow.",
                ) from exc
            raise LiveUpstreamError(
                status, f"The agent refused the live connection (HTTP {status})."
            ) from exc
        raise LiveUpstreamError(
            502, f"Could not open the agent's live connection ({type(exc).__name__})."
        ) from exc


def _open_socket(host: str, port: int, deadline: float) -> socket.socket:
    """A TCP connection to the first address of `host` that answers, all before `deadline`.

    Each address gets at most `_CONNECT_ATTEMPT_SECONDS`, so one that never
    answers can't spend the whole budget the others need.
    """
    last: OSError = TimeoutError("timed out opening the agent's connection")
    for _family, _kind, _proto, _name, address in socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    ):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            sock = socket.create_connection(
                (str(address[0]), int(address[1])),
                timeout=min(left, _CONNECT_ATTEMPT_SECONDS),
            )
        except OSError as exc:
            last = exc
            continue
        # websockets keeps a given socket's timeout on ws://, which would end a quiet session.
        sock.settimeout(None)
        return sock
    raise last


def parse_live_query(
    raw_query: str, *, ignored: frozenset[str] = frozenset()
) -> LiveQuery:
    """Check a `/run_live` query; `ignored` keys belong to the hub and are dropped."""
    values: dict[str, list[str]] = {}
    for key, value in parse_qsl(raw_query, keep_blank_values=True):
        if key in ignored:
            continue
        if key not in _QUERY_KEYS:
            raise ParamError(
                f"'{key}' is not accepted on a live session; use app_name, user_id, "
                "session_id and modalities."
            )
        values.setdefault(key, []).append(value)

    def single(key: str) -> str:
        got = values.get(key, [])
        if len(got) != 1:
            raise ParamError(f"Give '{key}' exactly once.")
        return name_param(got[0], key)

    modalities = tuple(dict.fromkeys(values.get("modalities") or ["AUDIO"]))
    for modality in modalities:
        if modality not in _MODALITIES:
            raise ParamError("'modalities' must be TEXT, AUDIO or VIDEO.")
    return LiveQuery(
        single("app_name"), single("user_id"), single("session_id"), modalities
    )


def serve_live(
    handler: BaseHTTPRequestHandler,
    rest_and_query: str,
    *,
    open_upstream: Callable[[LiveQuery], LiveUpstream | ApiResponse],
    connect: LiveConnector,
    ignored_query: frozenset[str] = frozenset(),
    on_end: Callable[[LiveEnd], None] | None = None,
) -> None:
    """Answer one WebSocket upgrade on a runtime route, relaying until either side closes.

    Once the upgrade is accepted nothing escapes: a failure closes the socket
    with 1011, and `on_end` runs for every accepted session.
    """
    handler.close_connection = True
    path, _, raw_query = rest_and_query.partition("?")
    if unquote(path) != LIVE_PATH:
        send_refusal(
            handler,
            error_response(404, "not_found", f"Only {LIVE_PATH} accepts a WebSocket."),
        )
        return
    if handler.headers.get("Origin") is None:
        send_refusal(
            handler,
            error_response(
                403, "forbidden_origin", "Open live sessions from the page ACC served."
            ),
        )
        return

    protocol = ServerProtocol(
        subprotocols=[Subprotocol(LIVE_SUBPROTOCOL)],
        max_size=MAX_CLIENT_MESSAGE_BYTES,
        logger=PROTOCOL_LOGGER,
    )
    # The handler has read the request; replay it so the protocol's parser moves on to frames.
    lines = [handler.requestline, *(f"{k}: {v}" for k, v in handler.headers.items())]
    protocol.receive_data(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
    requests = [e for e in protocol.events_received() if isinstance(e, Request)]
    if not requests:
        send_refusal(
            handler, error_response(400, "bad_request", "Not a WebSocket upgrade.")
        )
        return
    response = protocol.accept(requests[0])
    if response.status_code != HTTPStatus.SWITCHING_PROTOCOLS:
        protocol.send_response(response)
        write_chunks(handler.connection, protocol.data_to_send())
        handler.log_request(response.status_code)
        return

    started = time.monotonic()
    query: LiveQuery | None = None
    relay: _Relay | None = None
    try:
        query, upstream, failure = _open(raw_query, ignored_query, open_upstream, connect)
        protocol.send_response(response)
        write_chunks(handler.connection, protocol.data_to_send())
        handler.log_request(HTTPStatus.SWITCHING_PROTOCOLS)
        relay = _Relay(handler, protocol, upstream)
        if failure is not None or upstream is None:
            status, message = failure or (
                502,
                "The agent's live connection did not open.",
            )
            relay.finish(4000 + status, message, outcome=f"refused_{status}")
            relay.drain()
        else:
            relay.run()
    except Exception:
        logger.exception("The live relay failed.")
        if relay is not None:
            relay.finish(
                _INTERNAL_ERROR,
                "The hub's live relay failed. See the hub log.",
                outcome="hub_error",
            )
    finally:
        if relay is not None:
            relay.disarm()
        if on_end is not None:
            end = LiveEnd(
                app_name=query.app_name if query else "",
                outcome=relay.outcome if relay else "hub_error",
                close_code=relay.close_code if relay else 0,
                duration_ms=round((time.monotonic() - started) * 1000),
                client_messages=relay.client_messages if relay else 0,
                agent_messages=relay.agent_messages if relay else 0,
            )
            # The socket is upgraded: a failure here must not reach the proxy's HTTP error page.
            try:
                on_end(end)
            except Exception:
                logger.exception("Writing the live session's audit line failed.")


def _open(
    raw_query: str,
    ignored_query: frozenset[str],
    open_upstream: Callable[[LiveQuery], LiveUpstream | ApiResponse],
    connect: LiveConnector,
) -> tuple[LiveQuery | None, LiveConnection | None, tuple[int, str] | None]:
    """The checked query and the agent's socket, or why there is none (`(status, message)`)."""
    query: LiveQuery | None = None
    try:
        query = parse_live_query(raw_query, ignored=ignored_query)
        target = open_upstream(query)
        if isinstance(target, ApiResponse):
            return query, None, (target.status, _error_message(target))
        return query, connect(target), None
    except ParamError as exc:
        return query, None, (400, str(exc))
    except LiveUpstreamError as exc:
        return query, None, (exc.status, exc.message)
    except Exception:
        logger.exception("Opening the agent's live connection failed.")
        return (
            query,
            None,
            (500, "The hub could not open the live session. See the hub log."),
        )


class _Relay:
    """Both directions of one accepted socket; the handler thread reads the browser."""

    def __init__(
        self,
        handler: BaseHTTPRequestHandler,
        protocol: ServerProtocol,
        upstream: LiveConnection | None,
    ) -> None:
        self._handler = handler
        self._sock: socket.socket = handler.connection
        self._protocol = protocol
        self._upstream = upstream
        self._lock = threading.Lock()
        self._finished = False
        self._fragments = bytearray()
        self._fragment_count = 0
        self._client_bytes = 0
        self._abort_timer: threading.Timer | None = None
        self.outcome = "open"
        self.close_code = 0
        self.client_messages = 0
        self.agent_messages = 0

    def run(self) -> None:
        deadline = threading.Timer(MAX_SESSION_SECONDS, self._expire)
        deadline.daemon = True
        deadline.start()
        pump = threading.Thread(target=self._pump_agent, daemon=True)
        pump.start()
        try:
            self.drain()
        finally:
            deadline.cancel()
            self._close_upstream(_NORMAL, "")
            pump.join(timeout=_CLOSE_TIMEOUT_SECONDS * 2)

    def drain(self) -> None:
        """Read the browser until its socket closes, forwarding each finished message."""
        protocol = self._protocol
        while True:
            try:
                data = self._handler.rfile.read1(_READ_BYTES)
            except OSError:
                data = b""
            with self._lock:
                if data:
                    protocol.receive_data(data)
                else:
                    protocol.receive_eof()
                frames = [e for e in protocol.events_received() if isinstance(e, Frame)]
                self._flush()
                sent = protocol.close_sent
            for frame in frames:
                if self._count(frame):
                    self._on_frame(frame)
            if sent is not None and not self._finished:
                # The protocol refused the browser's data (too big, bad UTF-8, a broken frame).
                self._mark_finished(sent.code, "client_error")
                self._close_upstream(_NORMAL, "")
                self._arm_abort()
            if not data and not self._finished:
                self._mark_finished(_ABNORMAL, "client_gone")
                self._close_upstream(_NORMAL, "")
            if not data or protocol.state is State.CLOSED:
                return

    def finish(self, code: int, reason: str, *, outcome: str) -> None:
        """Close the browser's socket with `code` and the agent's side after it."""
        if not self._lock.acquire(timeout=_CLOSE_TIMEOUT_SECONDS):
            # A send to a browser that stopped reading holds the lock: cut the socket.
            if not self._finished:
                self._mark_finished(code, outcome)
            self._abort()
            self._close_upstream(_NORMAL, "")
            return
        try:
            if self._finished:
                return
            self._mark_finished(code, outcome)
            if self._protocol.state is State.OPEN:
                self._protocol.send_close(code, _clip(reason))
                self._flush()
        finally:
            self._lock.release()
        self._close_upstream(_NORMAL, "")

    def _expire(self) -> None:
        if self._finished:
            # Closing already, and the browser hasn't finished the handshake.
            self._abort()
            return
        minutes = round(MAX_SESSION_SECONDS / 60)
        self.finish(
            _POLICY,
            f"The live session reached its {minutes}-minute limit.",
            outcome="session_limit",
        )

    def _arm_abort(self) -> None:
        """A browser or agent that never finishes the close must not hold the thread."""
        if self._abort_timer is not None:
            return
        self._abort_timer = threading.Timer(_CLOSE_TIMEOUT_SECONDS, self._abort)
        self._abort_timer.daemon = True
        self._abort_timer.start()

    def disarm(self) -> None:
        """The session is over: nothing is left to cut."""
        if self._abort_timer is not None:
            self._abort_timer.cancel()

    def _mark_finished(self, code: int, outcome: str) -> None:
        self._finished = True
        self.close_code = code
        self.outcome = outcome

    def _count(self, frame: Frame) -> bool:
        """Charge a frame to the session's budget; False once it is spent."""
        if self._finished:
            return frame.opcode is Opcode.CLOSE
        self._client_bytes += len(frame.data) + _FRAME_OVERHEAD
        if self._client_bytes <= MAX_CLIENT_SESSION_BYTES:
            return True
        self.finish(
            _POLICY,
            "The live session sent more than the hub allows.",
            outcome="client_error",
        )
        return False

    def _on_frame(self, frame: Frame) -> None:
        opcode = frame.opcode
        if opcode is Opcode.CLOSE:
            rcvd = self._protocol.close_rcvd
            code = rcvd.code if rcvd is not None else _NORMAL
            with self._lock:
                if not self._finished:
                    self._mark_finished(code, "client_closed")
            sendable = (
                code if 1000 <= code < 5000 and code not in _UNSENDABLE_CODES else _NORMAL
            )
            self._close_upstream(sendable, rcvd.reason if rcvd is not None else "")
            self._arm_abort()
            return
        if opcode is Opcode.BINARY:
            self.finish(
                _UNSUPPORTED_DATA, "Send JSON text messages.", outcome="client_error"
            )
            return
        if opcode not in (Opcode.TEXT, Opcode.CONT):
            return
        self._fragments += frame.data
        self._fragment_count += 1
        if self._fragment_count > _MAX_FRAGMENTS:
            self.finish(
                _POLICY, "A live message has too many fragments.", outcome="client_error"
            )
            return
        if not frame.fin:
            return
        raw = bytes(self._fragments)
        self._fragments = bytearray()
        self._fragment_count = 0
        try:
            message = _checked_message(raw)
        except _RefusedMessage as exc:
            self.finish(_POLICY, str(exc), outcome="client_error")
            return
        if self._finished or self._upstream is None:
            return
        self.client_messages += 1
        try:
            self._upstream.send(message)
        except Exception:  # the agent went away; its pump reports how
            logger.info("The agent's live connection was closed while sending.")

    def _pump_agent(self) -> None:
        upstream = self._upstream
        assert upstream is not None
        while True:
            try:
                message = upstream.recv()
            except ConnectionClosed as exc:
                rcvd = exc.rcvd
                code = rcvd.code if rcvd is not None else _INTERNAL_ERROR
                reason = rcvd.reason if rcvd is not None else ""
                if code in _UNSENDABLE_CODES or not 1000 <= code < 5000:
                    code, reason = _INTERNAL_ERROR, "The agent closed the connection."
                self.finish(code, reason, outcome="agent_closed")
                return
            except Exception:
                logger.exception("The agent's live connection failed.")
                self.finish(
                    _INTERNAL_ERROR,
                    "The agent's live connection failed.",
                    outcome="agent_error",
                )
                return
            if not isinstance(message, str):
                continue  # ADK sends JSON text; binary has no meaning here.
            with self._lock:
                if self._finished or self._protocol.state is not State.OPEN:
                    return
                self._protocol.send_text(message.encode("utf-8"))
                self._flush()
            self.agent_messages += 1

    def _flush(self) -> None:
        write_chunks(self._sock, self._protocol.data_to_send())

    def _close_upstream(self, code: int, reason: str) -> None:
        upstream = self._upstream
        if upstream is None:
            return
        # Closing waits on the agent; one that stopped reading is cut by the abort.
        self._arm_abort()
        try:
            upstream.close(code, _clip(reason))
        except Exception:  # closing an already broken socket
            logger.debug("Closing the agent's live connection failed.", exc_info=True)

    def _abort(self) -> None:
        # The agent's socket too: a send to an agent that stopped reading blocks until it goes.
        agent_sock = getattr(self._upstream, "socket", None)
        for sock in (self._sock, agent_sock):
            if sock is None:
                continue
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _blob_kind(mime: object) -> str | None:
    """`audio` for PCM audio, `frame` for a JPEG camera frame, else None."""
    if not isinstance(mime, str):
        return None
    if mime == _BLOB_MIME_PREFIX or mime.startswith(f"{_BLOB_MIME_PREFIX};"):
        return "audio"
    if mime == _BLOB_FRAME_MIME:
        return "frame"
    return None


class _RefusedMessage(ValueError):
    """A browser message the relay won't pass on; the text says why."""


def _checked_message(raw: bytes) -> str:
    """The browser message re-encoded for ADK, so ADK parses what the hub checked."""
    try:
        message = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _RefusedMessage("Send each message as a JSON object.") from exc
    if not isinstance(message, dict) or not message:
        raise _RefusedMessage("Send each message as a JSON object.")
    extra = sorted(set(message) - _MESSAGE_KEYS)
    if extra:
        raise _RefusedMessage(f"'{extra[0]}' is not accepted in a live message.")
    blob = message.get("blob")
    if blob is not None:
        # Both spellings are read (pydantic aliases), so every one given must name the
        # same allowed kind: PCM audio, or a JPEG camera frame.
        mimes = (
            [blob[k] for k in _BLOB_MIME_KEYS if k in blob]
            if isinstance(blob, dict)
            else []
        )
        kinds = {_blob_kind(m) for m in mimes}
        if len(kinds) != 1 or None in kinds:
            raise _RefusedMessage(
                f"A live blob must be {_BLOB_MIME_PREFIX} audio or a {_BLOB_FRAME_MIME} frame."
            )
    try:
        return json.dumps(message, separators=(",", ":"))
    except RecursionError as exc:
        raise _RefusedMessage("A live message is nested too deeply.") from exc


def _clip(reason: str) -> str:
    encoded = reason.encode("utf-8")[:_MAX_REASON_BYTES]
    return encoded.decode("utf-8", errors="ignore")


def _error_message(response: ApiResponse) -> str:
    body = response.body
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return message if isinstance(message, str) else f"HTTP {response.status}"


def write_chunks(sock: socket.socket, chunks: list[bytes]) -> None:
    for chunk in chunks:
        try:
            if chunk:
                sock.sendall(chunk)
            else:
                # The protocol is done writing: half-close, as RFC 6455 asks of a server.
                sock.shutdown(socket.SHUT_WR)
        except OSError:
            return


def send_refusal(handler: BaseHTTPRequestHandler, response: ApiResponse) -> None:
    body = json.dumps(response.body, indent=2).encode("utf-8")
    try:
        handler.send_response(HTTPStatus(response.status))
        handler.send_header("Content-Type", response.content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        logger.debug("Client disconnected before the refusal was sent.")
