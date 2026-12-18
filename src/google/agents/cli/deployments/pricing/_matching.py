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

"""Model identifier normalization, version-suffix matching, and entry lookup."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, TypeVar

# What may follow a canonical name and still be that model: `@20260101`, `-001`, `-20251001`.
_VERSION_SUFFIX_RE = re.compile(r"(@[\w.-]+|-\d[\w-]*)")
_MODEL_LOCATION_RE = re.compile(r"(?:^|/)locations/([^/]+)/", re.IGNORECASE)
_T = TypeVar("_T")


def extract_model_location(model: str) -> str | None:
    """Extract the GCP endpoint location segment from a Vertex model resource path."""
    if not isinstance(model, str) or not model:
        return None
    match = _MODEL_LOCATION_RE.search(model.strip())
    if match is None:
        return None
    loc = match.group(1).strip().lower()
    return loc or None


def normalize_model_name(model: str) -> str:
    """Normalize a Vertex/publisher resource or short model name for lookup."""
    return (model or "").rsplit("/", 1)[-1].split(":", 1)[0].strip().lower()


def match_model_keys(
    normalized_name: str, candidates: Iterable[tuple[str, _T]]
) -> _T | None:
    """Match exact canonical/alias names first, then longest prefix with version suffix."""
    if not normalized_name:
        return None
    ordered = sorted(candidates, key=lambda item: len(item[0]), reverse=True)
    for key, value in ordered:
        if normalized_name == key or (
            normalized_name.startswith(key)
            and _VERSION_SUFFIX_RE.fullmatch(normalized_name[len(key) :]) is not None
        ):
            return value
    return None


def match_snapshot_entry(
    model: str, entries: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """Find the matching entry inside a normalized catalog snapshot `entries` map."""
    if not isinstance(entries, Mapping):
        return None
    candidates: list[tuple[str, Mapping[str, Any]]] = []
    for canonical, entry in entries.items():
        if not isinstance(entry, Mapping):
            continue
        model_key = str(entry.get("model") or canonical).lower()
        candidates.append((model_key, entry))
        for alias in entry.get("aliases") or ():
            if isinstance(alias, str) and alias:
                candidates.append((alias.lower(), entry))
    return match_model_keys(normalize_model_name(model), candidates)
