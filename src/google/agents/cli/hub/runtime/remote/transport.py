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

"""HTTP transport boundary for the deployed runtime proxy."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

# Matches local proxy and Cloud Run's default 300 s request timeout.
DEFAULT_TIMEOUT_SECONDS = 300.0
_STREAM_CHUNK_BYTES = 4096
# The most the hub reads of one buffered (non-SSE) upstream reply.
MAX_BUFFERED_BYTES = 8 * 1024 * 1024


class BodyTooLargeError(ValueError):
    """An upstream reply was larger than the hub buffers."""


@dataclass(frozen=True)
class UpstreamResponse:
    """One upstream HTTP response, buffered or streamed chunk by chunk."""

    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    chunks: Iterator[bytes] = field(default_factory=lambda: iter(()))
    close_fn: Callable[[], None] | None = None

    @property
    def content_type(self) -> str:
        for key, value in self.headers.items():
            if key.lower() == "content-type":
                return value
        return "application/octet-stream"

    def header(self, name: str) -> str | None:
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return None

    def read(self, limit: int = MAX_BUFFERED_BYTES) -> bytes:
        """The whole body; raises `BodyTooLargeError` past `limit` bytes."""
        data = bytearray()
        try:
            for chunk in self.chunks:
                data += chunk
                if len(data) > limit:
                    raise BodyTooLargeError(f"The reply is over {limit} bytes.")
            return bytes(data)
        finally:
            self.close()

    def close(self) -> None:
        if self.close_fn is not None:
            self.close_fn()

    def __enter__(self) -> UpstreamResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class RemoteTransport(Protocol):
    """Callable boundary for outbound HTTP calls; tests inject recorded replies."""

    def __call__(
        self,
        method: str,
        url: str,
        /,
        *,
        headers: Mapping[str, str],
        body: bytes = b"",
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> UpstreamResponse: ...


def requests_transport(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    body: bytes = b"",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> UpstreamResponse:
    """Send one outbound HTTP request without following redirects."""
    # Lazy import keeps `requests` off CLI cold start.
    import requests

    outbound_headers = dict(headers)
    accept = next((v for k, v in outbound_headers.items() if k.lower() == "accept"), "")
    has_accept_encoding = any(k.lower() == "accept-encoding" for k in outbound_headers)
    # Prevent intermediate proxies from gzip-buffering SSE frames.
    if "text/event-stream" in accept.lower() and not has_accept_encoding:
        outbound_headers["Accept-Encoding"] = "identity"

    try:
        response = requests.request(
            method,
            url,
            headers=outbound_headers,
            data=body if body else None,
            stream=True,
            allow_redirects=False,
            timeout=timeout,
        )
    except requests.Timeout as exc:
        raise TimeoutError(str(exc)) from exc
    except requests.RequestException as exc:
        raise ConnectionError(str(exc)) from exc

    normalized_headers = {k.lower(): v for k, v in response.headers.items()}
    if (
        int(response.status_code) == 200
        and "text/event-stream" in normalized_headers.get("content-type", "").lower()
    ):
        _clear_stream_timeout(response)
    return UpstreamResponse(
        status=int(response.status_code),
        headers=normalized_headers,
        chunks=_iter_response_chunks(response),
        close_fn=response.close,
    )


def _clear_stream_timeout(response: Any) -> None:
    """Clear the socket read timeout once SSE headers arrive (matching local proxy)."""
    raw = getattr(response, "raw", None)
    if raw is None:
        return
    candidates = (
        getattr(getattr(raw, "_connection", None), "sock", None),
        getattr(
            getattr(getattr(getattr(raw, "_fp", None), "fp", None), "raw", None),
            "_sock",
            None,
        ),
    )
    for sock in candidates:
        settimeout = getattr(sock, "settimeout", None)
        if callable(settimeout):
            settimeout(None)
            return


def _iter_response_chunks(response: Any) -> Iterator[bytes]:
    # Lazy import keeps `requests` off CLI cold start.
    import requests

    try:
        for chunk in response.iter_content(chunk_size=_STREAM_CHUNK_BYTES):
            if chunk:
                yield bytes(chunk)
    except requests.Timeout as exc:
        raise TimeoutError(str(exc)) from exc
    except requests.RequestException as exc:
        raise ConnectionError(str(exc)) from exc
    finally:
        response.close()
