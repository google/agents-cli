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

"""Discovery scanner declarations for unregistered (`shadow`) agents."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from google.agents.cli.hub.contracts.sources import SourceScope


@runtime_checkable
class DiscoverySource(Protocol):
    """Contract for an unregistered-agent discovery scanner."""

    @property
    def scanner_id(self) -> str: ...

    @property
    def label(self) -> str: ...

    @property
    def target(self) -> str: ...

    def enabled(self, scope: SourceScope) -> bool: ...


def _has_watched_projects(scope: SourceScope) -> bool:
    return bool(scope.project or scope.catalog_projects)


@dataclass(frozen=True)
class AgentRuntimeDiscoverySource:
    """Discovers unregistered Vertex AI Agent Runtime engines in watched projects."""

    scanner_id: str = "agent_runtime"
    label: str = "Agent Runtime"
    target: str = "agent_runtime"

    def enabled(self, scope: SourceScope) -> bool:
        return _has_watched_projects(scope)


@dataclass(frozen=True)
class CloudRunDiscoverySource:
    """Discovers unregistered labeled Cloud Run agent services in watched projects."""

    scanner_id: str = "cloud_run"
    label: str = "labeled Cloud Run"
    target: str = "cloud_run"

    def enabled(self, scope: SourceScope) -> bool:
        return _has_watched_projects(scope)


def default_discovery_sources() -> tuple[DiscoverySource, ...]:
    """Return all built-in discovery scanners in display order."""
    return (
        AgentRuntimeDiscoverySource(),
        CloudRunDiscoverySource(),
    )


def active_scanner_summary(
    sources: Sequence[DiscoverySource] | None = None,
    *,
    scope_label: str = "watched projects",
) -> str:
    """Format a concise human summary of active discovery scanners."""
    active = default_discovery_sources() if sources is None else sources
    labels = [s.label for s in active]
    if not labels:
        return "No discovery scanners active."
    if len(labels) == 1:
        return f"Active scanners: {labels[0]} ({scope_label})"
    if len(labels) == 2:
        return f"Active scanners: {labels[0]} and {labels[1]} ({scope_label})"
    joined = ", ".join(labels[:-1])
    return f"Active scanners: {joined}, and {labels[-1]} ({scope_label})"
