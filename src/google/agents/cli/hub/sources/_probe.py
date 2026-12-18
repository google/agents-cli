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

"""Readiness probing helpers for data source checks as the signed-in person."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import click

from google.agents.cli._credentials import LocalCredentials, NotSignedInError
from google.agents.cli._gcp_client import GcpClient, GcpHttpError

SERVICE_USAGE_API_BASE = "https://serviceusage.googleapis.com/v1"
CRM_API_BASE = "https://cloudresourcemanager.googleapis.com/v1"
OSV_QUERYBATCH_URL = "https://api.osv.dev/v1/querybatch"

ApiStatus = Literal["enabled", "disabled", "no_access", "unavailable"]


@dataclass(frozen=True)
class ApiCheckResult:
    """Outcome of checking whether a Google Cloud API is enabled on a project."""

    status: ApiStatus
    detail: str | None = None


@dataclass(frozen=True)
class IamCheckResult:
    """Outcome of `projects:testIamPermissions` on a project."""

    granted: frozenset[str]
    access_denied: bool = False
    error: str | None = None


@dataclass(frozen=True)
class ResourceProbeResult:
    """Outcome of probing a source's read endpoint on a project."""

    status: Literal["ok", "disabled", "no_access", "not_found", "unavailable"]
    detail: str | None = None


UrlProbe = Callable[[str], tuple[bool, str | None]]


def default_osv_probe(url: str = OSV_QUERYBATCH_URL) -> tuple[bool, str | None]:
    """Check whether the public OSV API responds without querying any package."""
    # Lazy import so CLI cold start never loads requests.
    import requests

    try:
        response = requests.post(url, json={"queries": []}, timeout=5)
    except requests.RequestException as exc:
        return False, f"Could not reach {url}: {exc}"
    if response.status_code >= 400:
        return False, f"{url} returned HTTP {response.status_code}"
    return True, None


class ProbeClient:
    """Cached, per-run readiness probes executed as the signed-in person."""

    def __init__(
        self,
        gcp: GcpClient | None = None,
        credentials: LocalCredentials | None = None,
        url_probe: UrlProbe | None = None,
    ) -> None:
        self._credentials = credentials or LocalCredentials()
        self._gcp = gcp or GcpClient(credentials=self._credentials)
        self._url_probe = url_probe or default_osv_probe
        self._lock = threading.Lock()
        self._api_cache: dict[tuple[str, str], ApiCheckResult] = {}
        self._iam_cache: dict[tuple[str, tuple[str, ...]], IamCheckResult] = {}
        self._resource_cache: dict[tuple[str, str], ResourceProbeResult] = {}
        self._url_cache: dict[str, tuple[bool, str | None]] = {}

    def check_signed_in(self) -> tuple[bool, str | None]:
        """Return whether user credentials are available, plus an actionable note if not."""
        identity = self._credentials.identity()
        if identity.signed_in:
            return True, None
        note = identity.notes[0] if identity.notes else "Not signed in to Google Cloud."
        return False, note

    def check_api(self, project: str, api_name: str) -> ApiCheckResult:
        """Check `serviceusage.googleapis.com` for whether `api_name` is enabled."""
        key = (project, api_name)
        with self._lock:
            cached = self._api_cache.get(key)
        if cached is not None:
            return cached

        url = f"{SERVICE_USAGE_API_BASE}/projects/{project}/services/{api_name}"
        try:
            payload = self._gcp.get_json(project, url, timeout=15)
        except GcpHttpError as exc:
            if exc.is_forbidden:
                result = ApiCheckResult("no_access", exc.message)
            elif exc.is_not_found:
                result = ApiCheckResult("unavailable", exc.message)
            else:
                result = ApiCheckResult("unavailable", exc.message)
        except (NotSignedInError, click.ClickException) as exc:
            result = ApiCheckResult("no_access", str(exc))
        except (
            Exception
        ) as exc:  # Network or transport errors make the check unavailable.
            result = ApiCheckResult("unavailable", f"{type(exc).__name__}: {exc}")
        else:
            state = payload.get("state") if isinstance(payload, Mapping) else None
            if state == "ENABLED":
                result = ApiCheckResult("enabled")
            elif state in ("DISABLED", "STATE_UNSPECIFIED", None):
                result = ApiCheckResult("disabled")
            else:
                result = ApiCheckResult("disabled", f"state={state}")

        with self._lock:
            self._api_cache[key] = result
        return result

    def check_iam_permissions(
        self, project: str, permissions: Sequence[str]
    ) -> IamCheckResult:
        """Check which `permissions` are granted on `project` for the signed-in person."""
        normalized = tuple(sorted(set(permissions)))
        if not normalized:
            return IamCheckResult(frozenset())
        key = (project, normalized)
        with self._lock:
            cached = self._iam_cache.get(key)
        if cached is not None:
            return cached

        url = f"{CRM_API_BASE}/projects/{project}:testIamPermissions"
        try:
            payload = self._gcp.post_json(
                project, url, json_body={"permissions": list(normalized)}, timeout=15
            )
        except GcpHttpError as exc:
            result = IamCheckResult(
                frozenset(),
                access_denied=exc.is_forbidden,
                error=exc.message,
            )
        except (NotSignedInError, click.ClickException) as exc:
            result = IamCheckResult(frozenset(), access_denied=True, error=str(exc))
        except (
            Exception
        ) as exc:  # Network or transport errors leave permissions unverified.
            result = IamCheckResult(frozenset(), error=f"{type(exc).__name__}: {exc}")
        else:
            raw = payload.get("permissions") if isinstance(payload, Mapping) else None
            granted = (
                frozenset(p for p in raw if isinstance(p, str))
                if isinstance(raw, list)
                else frozenset()
            )
            result = IamCheckResult(granted)

        with self._lock:
            self._iam_cache[key] = result
        return result

    def probe_resource(
        self, project: str, url: str, *, params: Mapping[str, Any] | None = None
    ) -> ResourceProbeResult:
        """GET a Google Cloud REST endpoint to check activation or resource presence."""
        key = (project, url)
        with self._lock:
            cached = self._resource_cache.get(key)
        if cached is not None:
            return cached

        try:
            self._gcp.get_json(project, url, params=params, timeout=15)
        except GcpHttpError as exc:
            if exc.is_service_disabled:
                result = ResourceProbeResult("disabled", exc.message)
            elif exc.is_forbidden:
                result = ResourceProbeResult("no_access", exc.message)
            elif exc.is_not_found:
                result = ResourceProbeResult("not_found", exc.message)
            else:
                result = ResourceProbeResult("unavailable", exc.message)
        except (NotSignedInError, click.ClickException) as exc:
            result = ResourceProbeResult("no_access", str(exc))
        except Exception as exc:  # Transport failure leaves resource status unavailable.
            result = ResourceProbeResult("unavailable", f"{type(exc).__name__}: {exc}")
        else:
            result = ResourceProbeResult("ok")

        with self._lock:
            self._resource_cache[key] = result
        return result

    def check_public_url(self, url: str = OSV_QUERYBATCH_URL) -> tuple[bool, str | None]:
        """Check whether a public endpoint (such as api.osv.dev) is reachable."""
        with self._lock:
            cached = self._url_cache.get(url)
        if cached is not None:
            return cached
        result = self._url_probe(url)
        with self._lock:
            self._url_cache[url] = result
        return result

    def clear_cache(self) -> None:
        """Clear cached probe results (used before re-checking after setup)."""
        with self._lock:
            self._api_cache.clear()
            self._iam_cache.clear()
            self._resource_cache.clear()
            self._url_cache.clear()
