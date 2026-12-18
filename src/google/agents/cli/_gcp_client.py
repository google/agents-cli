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

"""Pure viewer-credential Google Cloud REST and Cloud Storage transport.

Lives strictly below `hub/`, `deployments/`, and `eval/` so every package
shares one authenticated HTTP client and GCS object reader without import
cycles.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import click

from google.agents.cli._credentials import LocalCredentials, NotSignedInError
from google.agents.cli._json_output import CommandError, ErrorCode

STORAGE_API_BASE = "https://storage.googleapis.com/storage/v1"
CLOUD_RUN_API_BASE = "https://run.googleapis.com/v2"
LOGGING_API_BASE = "https://logging.googleapis.com/v2"
CLOUD_TRACE_API_BASE = "https://cloudtrace.googleapis.com/v1"
BIGQUERY_API_BASE = "https://bigquery.googleapis.com/bigquery/v2"

# Parallel calls one client may make at once; its session keeps a connection for each.
HTTP_POOL_SIZE = 16
HTTP_CLIENT_POOL_CONNECTIONS = 32
HTTP_CLIENT_POOL_MAXSIZE = 64

HttpTransport = Callable[
    [str, str, str, Mapping[str, Any] | None, Any, int], tuple[int, bytes]
]


_SERVICE_DISABLED_REASONS = frozenset({"SERVICE_DISABLED", "accessNotConfigured"})


class GcpHttpError(RuntimeError):
    """Structured HTTP error returned by a Google Cloud REST endpoint."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        reason: str | None = None,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.reason = reason
        self.payload = payload

    @property
    def is_not_found(self) -> bool:
        return self.status_code == 404

    @property
    def is_forbidden(self) -> bool:
        return self.status_code == 403

    @property
    def is_service_disabled(self) -> bool:
        """True when the structured GCP error payload reports a disabled API."""
        if self.status_code != 403:
            return False
        if self.reason in _SERVICE_DISABLED_REASONS:
            return True
        if isinstance(self.payload, Mapping):
            err = self.payload.get("error")
            if isinstance(err, Mapping):
                for key in ("details", "errors"):
                    items = err.get(key)
                    if isinstance(items, list) and any(
                        isinstance(item, Mapping)
                        and item.get("reason") in _SERVICE_DISABLED_REASONS
                        for item in items
                    ):
                        return True
        return False


class GcpClient:
    """Authenticated Google Cloud REST client bound to viewer ADC.

    Every request to a target or billing project binds that project as the
    quota project via `LocalCredentials.for_project(project)`.
    """

    def __init__(
        self,
        credentials: LocalCredentials | None = None,
        transport: HttpTransport | None = None,
    ) -> None:
        self._credentials = credentials or LocalCredentials()
        self._credentials_generation: int = getattr(self._credentials, "generation", 0)
        self._transport = transport
        self._sessions: dict[str, Any] = {}
        self._shared_adapter: Any = None
        self._session_lock = threading.Lock()

    def account(self) -> str | None:
        """The signed-in account's email, or None when not signed in or unknown."""
        identity = self._credentials.identity()
        return identity.email if identity.signed_in else None

    def get_json(
        self,
        project: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        timeout: int = 30,
    ) -> Any:
        status, body = self._request("GET", project, url, params=params, timeout=timeout)
        return _decode_json_or_raise(status, body, url)

    def get_bytes(
        self,
        project: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        timeout: int = 30,
        max_bytes: int | None = None,
    ) -> bytes:
        status, body = self._request("GET", project, url, params=params, timeout=timeout)
        if status >= 400:
            _decode_json_or_raise(status, body, url)
        if max_bytes is not None and len(body) > max_bytes:
            raise click.ClickException(
                f"Object from {url} exceeds size limit ({len(body)} > {max_bytes} bytes)."
            )
        return body

    def post_json(
        self,
        project: str,
        url: str,
        *,
        json_body: Any = None,
        params: Mapping[str, Any] | None = None,
        timeout: int = 30,
    ) -> Any:
        status, body = self._request(
            "POST",
            project,
            url,
            params=params,
            json_body=json_body,
            timeout=timeout,
        )
        return _decode_json_or_raise(status, body, url)

    def post_bytes(
        self,
        project: str,
        url: str,
        *,
        body: bytes,
        content_type: str,
        params: Mapping[str, Any] | None = None,
        timeout: int = 30,
    ) -> Any:
        status, response_body = self._request(
            "POST",
            project,
            url,
            params=params,
            raw_body=body,
            content_type=content_type,
            timeout=timeout,
        )
        return _decode_json_or_raise(status, response_body, url)

    def patch_json(
        self,
        project: str,
        url: str,
        *,
        json_body: Any,
        params: Mapping[str, Any] | None = None,
        timeout: int = 30,
    ) -> Any:
        status, body = self._request(
            "PATCH", project, url, params=params, json_body=json_body, timeout=timeout
        )
        return _decode_json_or_raise(status, body, url)

    def delete(self, project: str, url: str, *, timeout: int = 30) -> None:
        status, body = self._request("DELETE", project, url, timeout=timeout)
        _decode_json_or_raise(status, body, url)

    def _request(
        self,
        method: str,
        project: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        timeout: int = 30,
    ) -> tuple[int, bytes]:
        if raw_body is not None and json_body is not None:
            raise ValueError("Pass either json_body or raw_body, not both.")
        try:
            creds = self._credentials.for_project(project)
        except NotSignedInError as exc:
            raise CommandError(ErrorCode.NOT_SIGNED_IN, str(exc)) from exc

        if self._transport is not None:
            payload = raw_body if raw_body is not None else json_body
            return self._transport(method, project, url, params, payload, timeout)

        # Fail closed: only reuse cached AuthorizedSessions when credentials explicitly opt in
        # (`per_request_auth is False`, i.e. single-user LocalCredentials).
        per_request = getattr(self._credentials, "per_request_auth", True) is not False
        with self._session_lock:
            gen = getattr(self._credentials, "generation", 0)
            if gen != self._credentials_generation:
                self._sessions.clear()
                self._credentials_generation = gen
            if self._shared_adapter is None:
                # Lazy import so CLI startup and recorded-transport tests avoid loading requests.
                from requests.adapters import HTTPAdapter

                # Share one credential-less urllib3 connection pool (pure TCP/TLS, no auth/cookies)
                # across projects and across per-request sessions on the team instance.
                self._shared_adapter = HTTPAdapter(
                    pool_connections=HTTP_CLIENT_POOL_CONNECTIONS,
                    pool_maxsize=HTTP_CLIENT_POOL_MAXSIZE,
                )
            adapter = self._shared_adapter
            session = None if per_request else self._sessions.get(project)
            if session is None:
                from google.auth.transport.requests import AuthorizedSession

                session = AuthorizedSession(creds)
                session.mount("https://", adapter)
                if not per_request:
                    self._sessions[project] = session

        headers = {"x-goog-user-project": project}
        if content_type is not None:
            headers["Content-Type"] = content_type
        kwargs: dict[str, Any] = {
            "params": dict(params) if params else None,
            "headers": headers,
            "timeout": timeout,
        }
        if raw_body is not None:
            kwargs["data"] = raw_body
        else:
            kwargs["json"] = json_body
        response = session.request(method, url, **kwargs)
        return int(response.status_code), bytes(response.content)


def _decode_json_or_raise(status: int, body: bytes, url: str) -> Any:
    text = body.decode("utf-8", errors="replace") if body else ""
    parsed: Any = None
    if text.strip():
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None

    if status >= 400:
        message = f"HTTP {status} from {url}"
        reason: str | None = None
        if isinstance(parsed, Mapping):
            err = parsed.get("error")
            if isinstance(err, Mapping):
                msg = err.get("message")
                if isinstance(msg, str) and msg:
                    message = msg
                status_str = err.get("status")
                if isinstance(status_str, str) and status_str:
                    reason = status_str
                for key in ("details", "errors"):
                    items = err.get(key)
                    if isinstance(items, list):
                        found_reason = next(
                            (
                                item["reason"]
                                for item in items
                                if isinstance(item, Mapping)
                                and isinstance(item.get("reason"), str)
                                and item.get("reason")
                            ),
                            None,
                        )
                        if found_reason is not None:
                            reason = found_reason
                            break
            elif isinstance(err, str) and err:
                message = err
        elif text.strip():
            message = text.strip().splitlines()[0][:240]
        raise GcpHttpError(status, message, reason=reason, payload=parsed)

    if parsed is None:
        return {}
    return parsed


def catalog_bucket_name(home_project: str) -> str:
    """The catalog bucket name for `home_project`."""
    return f"{home_project}-agents-cli"


def list_gcs_objects(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    prefix: str,
    max_objects: int = 2000,
    fields: str | None = None,
) -> list[dict[str, Any]]:
    """List objects in `gs://<bucket>/<prefix>` up to `max_objects`."""
    encoded_bucket = urllib.parse.quote(bucket, safe="")
    url = f"{STORAGE_API_BASE}/b/{encoded_bucket}/o"
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    while len(items) < max_objects:
        params: dict[str, Any] = {
            "prefix": prefix,
            "maxResults": min(1000, max_objects - len(items)),
        }
        if fields:
            params["fields"] = fields
        if page_token:
            params["pageToken"] = page_token
        payload = client.get_json(billing_project, url, params=params)
        batch = payload.get("items") if isinstance(payload, Mapping) else None
        if isinstance(batch, list):
            items.extend(obj for obj in batch if isinstance(obj, dict))
        next_tok = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
        if not isinstance(next_tok, str) or not next_tok:
            break
        page_token = next_tok
    return items


@dataclass(frozen=True)
class GcsObject:
    """An object entry returned by a Cloud Storage level listing."""

    name: str
    size: int


def _parse_object_size(obj: Mapping[str, Any]) -> int:
    raw = obj.get("size", 0)
    if isinstance(raw, bool):
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def list_gcs_level(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    prefix: str,
) -> tuple[list[GcsObject], list[str]]:
    """List one level under `gs://<bucket>/<prefix>` using `delimiter="/"`."""
    encoded_bucket = urllib.parse.quote(bucket, safe="")
    url = f"{STORAGE_API_BASE}/b/{encoded_bucket}/o"
    items: list[GcsObject] = []
    prefixes: list[str] = []
    seen_prefixes: set[str] = set()
    page_token: str | None = None
    while True:
        params: dict[str, Any] = {
            "prefix": prefix,
            "delimiter": "/",
            "maxResults": 1000,
        }
        if page_token:
            params["pageToken"] = page_token
        payload = client.get_json(billing_project, url, params=params)
        if not isinstance(payload, Mapping):
            break
        raw_items = payload.get("items")
        if isinstance(raw_items, list):
            for obj in raw_items:
                if not isinstance(obj, Mapping):
                    continue
                name = obj.get("name")
                if (
                    not isinstance(name, str)
                    or not name
                    or name == prefix
                    or name.endswith("/")
                ):
                    continue
                items.append(GcsObject(name=name, size=_parse_object_size(obj)))
        raw_prefixes = payload.get("prefixes")
        if isinstance(raw_prefixes, list):
            for child in raw_prefixes:
                if isinstance(child, str) and child and child not in seen_prefixes:
                    seen_prefixes.add(child)
                    prefixes.append(child)
        next_tok = payload.get("nextPageToken")
        if not isinstance(next_tok, str) or not next_tok:
            break
        page_token = next_tok
    return items, prefixes


def read_gcs_bytes(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    object_name: str,
    max_bytes: int | None = None,
    generation: str | None = None,
) -> bytes:
    """Download raw bytes of an object from Google Cloud Storage."""
    encoded_bucket = urllib.parse.quote(bucket, safe="")
    encoded_object = urllib.parse.quote(object_name, safe="")
    url = f"{STORAGE_API_BASE}/b/{encoded_bucket}/o/{encoded_object}"
    params: dict[str, str] = {"alt": "media"}
    if generation:
        params["generation"] = generation
    return client.get_bytes(billing_project, url, params=params, max_bytes=max_bytes)


def read_gcs_json(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    object_name: str,
    max_bytes: int | None = None,
    generation: str | None = None,
) -> Any:
    """Download and parse a JSON object from Google Cloud Storage."""
    raw = read_gcs_bytes(
        client,
        billing_project=billing_project,
        bucket=bucket,
        object_name=object_name,
        max_bytes=max_bytes,
        generation=generation,
    )
    try:
        return json.loads(raw.decode("utf-8"))
    except (
        ValueError,
        RecursionError,
    ) as exc:  # RecursionError: nested too deep to parse
        raise click.ClickException(
            f"gs://{bucket}/{object_name} is not valid JSON: {type(exc).__name__}"
            if isinstance(exc, RecursionError)
            else f"gs://{bucket}/{object_name} is not valid JSON: {exc}"
        ) from exc
