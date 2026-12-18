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

"""Google auth sessions and bounded HTTP pagination for Cloud Billing / GCS."""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any

from google.agents.cli._credentials import (
    ACCESS_TOKEN_ENV,
    NotSignedInError,
    _load_adc,
    current_person,
)

from ._state import STATE
from ._types import CLOUD_BILLING_SKUS_URL

logger = logging.getLogger(__name__)

MAX_PAGES = 50
GCS_STORAGE_API = "https://storage.googleapis.com/storage/v1"
GCS_UPLOAD_API = "https://storage.googleapis.com/upload/storage/v1"
GCS_SNAPSHOT_MAX_BYTES = 10 * 1024 * 1024


def authorized_session() -> Any:
    """Build an AuthorizedSession without binding an unrelated consumer quota project."""
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials as UserCredentials

    token = os.environ.get(ACCESS_TOKEN_ENV, "").strip()
    if token:
        creds: Any = UserCredentials(token=token)
    elif (person := current_person()) is not None and person.token:
        creds = UserCredentials(token=person.token)
    elif os.environ.get("ACC_HOST") == "remote":
        # Never fall back to the Cloud Run service account on the team instance.
        raise NotSignedInError("Not signed in. Open /auth/login to sign in.")
    else:
        creds, _ = _load_adc()
    with_quota = getattr(creds, "with_quota_project", None)
    if callable(with_quota):
        # Catalog and mirror reads stay free of unrelated consumer quota projects.
        creds = with_quota(None)
    return AuthorizedSession(creds)


def default_page_fetcher(*, timeout: int = 30) -> Callable[[str], Mapping[str, Any]]:
    """Return a JSON page fetcher backed by `authorized_session()`."""
    import requests

    session = authorized_session()

    def _fetch(url: str) -> Mapping[str, Any]:
        response = session.get(url, timeout=timeout)
        if callable(getattr(response, "raise_for_status", None)):
            response.raise_for_status()
        elif getattr(response, "status_code", 200) >= 400:
            raise requests.HTTPError(
                f"HTTP {response.status_code} fetching {url}",
                response=response,
            )
        if callable(getattr(response, "json", None)):
            return response.json()
        raw = getattr(response, "content", b"")
        return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)

    return _fetch


def skus_page_url(page_token: str | None) -> str:
    params = {"currencyCode": "USD", "pageSize": "5000"}
    if page_token:
        params["pageToken"] = page_token
    return f"{CLOUD_BILLING_SKUS_URL}?{urllib.parse.urlencode(params)}"


def fetch_vertex_skus(
    *,
    page_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    timeout: int = 30,
) -> list[dict[str, Any]] | None:
    """Fetch all Vertex AI SKUs from the Cloud Billing Catalog API, or None on failure."""
    # Imported lazily so CLI startup and offline unit tests stay free of Google auth/HTTP.
    import google.auth.exceptions
    import requests

    try:
        fetcher = page_fetcher or default_page_fetcher(timeout=timeout)
        skus: list[dict[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        for _ in range(MAX_PAGES):
            url = skus_page_url(page_token)
            payload = fetcher(url)
            if not isinstance(payload, Mapping):
                raise ValueError("Cloud Billing catalog response is not a JSON object.")
            raw_skus = payload.get("skus", [])
            if not isinstance(raw_skus, list):
                raise ValueError("Cloud Billing catalog 'skus' field is not a list.")
            skus.extend(item for item in raw_skus if isinstance(item, dict))
            next_token = payload.get("nextPageToken")
            if not isinstance(next_token, str) or not next_token:
                break
            if next_token in seen_tokens:
                raise ValueError(
                    "Cloud Billing catalog pagination returned duplicate token."
                )
            seen_tokens.add(next_token)
            page_token = next_token
        return skus
    except (
        google.auth.exceptions.GoogleAuthError,
        requests.RequestException,
        OSError,
        ValueError,
    ) as exc:
        STATE.warn_once(
            logger,
            "fetch:vertex_skus",
            "Could not fetch Vertex AI pricing from Cloud Billing Catalog (%s); "
            "using cached snapshots if available.",
            type(exc).__name__,
        )
        return None
