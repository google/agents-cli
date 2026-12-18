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

"""The hooks a read could not read: `unread` in agents-list/v1, agent-panels/v1, metrics/v1 and eval-runs-summary/v1.

A hook that fails, times out or prints no JSON never fails a list (03-hooks.md
3.2): it adds a note and one of these, so ACC says it could not read the
extension, with Try again, instead of showing an empty list as "none", and the
hub does not keep the read (`hub.cache.HubCache`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from google.agents.cli.extension._spec import ExtensionSpec


def unread_entry(spec: ExtensionSpec, fleet: str | None, reason: str) -> dict[str, Any]:
    """The extension whose hook failed, its display name, the fleet it was asked about and why."""
    return unread_of(spec.name, spec.display_name or spec.name, fleet, reason)


def unread_of(
    source: str,
    label: str,
    fleet: str | None,
    reason: str,
    *,
    include_fleet: bool = True,
) -> dict[str, Any]:
    """`unread_entry` from the names alone, in the canonical `{source, label, fleet?, reason}` shape."""
    entry: dict[str, Any] = {
        "source": source,
        "label": label or source,
        "reason": str(reason).strip() or "could not read",
    }
    if include_fleet or fleet is not None:
        entry["fleet"] = fleet
    return entry


def has_unread(payload: Any) -> bool:
    """Whether a read's document names a hook it could not read."""
    return isinstance(payload, Mapping) and bool(payload.get("unread"))
