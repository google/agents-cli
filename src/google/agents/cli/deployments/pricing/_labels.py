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

"""Low-cardinality Vertex AI billing labels (`adk_agent`, `adk_env`) and header encoding."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping

ADK_AGENT_LABEL = "adk_agent"
ADK_ENV_LABEL = "adk_env"

_MAX_LABEL_LEN = 63
_INVALID_LABEL_CHARS_RE = re.compile(r"[^a-z0-9_-]+")
_MULTI_HYPHEN_RE = re.compile(r"-{2,}")


def sanitize_billing_label(value: str | None) -> str:
    """Normalize a string to a valid GCP Cloud Billing / Vertex AI label value.

    Cloud Billing / Vertex request labels allow lowercase letters, digits,
    hyphens, and underscores up to 63 characters, and non-empty values must
    start with a lowercase letter (`[a-z][a-z0-9_-]{0,62}`). Returns an empty
    string when `value` has no usable alphanumeric characters.
    """
    if not isinstance(value, str):
        return ""
    cleaned = _INVALID_LABEL_CHARS_RE.sub("-", value.strip().lower())
    cleaned = _MULTI_HYPHEN_RE.sub("-", cleaned).strip("-_")
    if not cleaned:
        return ""
    if not ("a" <= cleaned[0] <= "z"):
        cleaned = f"a-{cleaned}"
    return cleaned[:_MAX_LABEL_LEN].rstrip("-_")


def build_vertex_billing_labels(
    *,
    agent: str | None = None,
    env: str | None = None,
) -> dict[str, str]:
    """Return low-cardinality Vertex AI request labels (`adk_agent`, `adk_env`).

    Omits keys whose sanitized values are empty. High-cardinality identifiers
    (such as session or user IDs) are intentionally excluded so Cloud Billing
    SKU/label cardinality stays bounded.
    """
    labels: dict[str, str] = {}
    if sanitized_agent := sanitize_billing_label(agent):
        labels[ADK_AGENT_LABEL] = sanitized_agent
    if sanitized_env := sanitize_billing_label(env):
        labels[ADK_ENV_LABEL] = sanitized_env
    return labels


def encode_vertex_labels_header(labels: Mapping[str, str]) -> str:
    """Encode Vertex labels for Anthropic `rawPredict` `X-Vertex-AI-Labels` header.

    Uses compact JSON encoded as unpadded URL-safe base64 per Vertex partner
    model label propagation requirements.
    """
    clean = {
        k: v
        for k, v in sorted(labels.items())
        if isinstance(k, str) and k and isinstance(v, str) and v
    }
    raw = json.dumps(clean, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
