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

"""Signal feed types and protocols (`signals/v1`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from google.agents.cli.hub.contracts.sources import (
    SourceRequirement,
    SourceScope,
    SourceStatus,
)

SignalCategory = Literal[
    "reliability",
    "quality",
    "cost",
    "security",
    "governance",
    "deploy",
]
SecurityClass = Literal[
    "threat",
    "vulnerability",
    "secret",
    "misconfiguration",
    "content_safety",
]
SignalSeverity = Literal["critical", "high", "medium", "low", "info"]
SignalState = Literal["open", "acknowledged", "snoozed", "resolved"]


@dataclass(frozen=True)
class SignalEvidence:
    """Structured measurement or threshold backing a signal."""

    metric: str | None = None
    value: float | int | str | None = None
    threshold: float | int | str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {}
        if self.metric is not None:
            out["metric"] = self.metric
        if self.value is not None:
            out["value"] = self.value
        if self.threshold is not None:
            out["threshold"] = self.threshold
        if self.detail is not None:
            out["detail"] = self.detail
        return out


@dataclass(frozen=True)
class SignalLinks:
    """Actionable links attached to a signal."""

    fix_route: str | None = None
    console_url: str | None = None
    docs_url: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {}
        if self.fix_route is not None:
            out["fix_route"] = self.fix_route
        if self.console_url is not None:
            out["console_url"] = self.console_url
        if self.docs_url is not None:
            out["docs_url"] = self.docs_url
        return out


@dataclass(frozen=True)
class SignalRecord:
    """Normalized signal emitted by a producer (`signals/v1`)."""

    id: str
    agent: str
    category: SignalCategory
    kind: str
    severity: SignalSeverity
    title: str
    reason: str
    links: SignalLinks
    source: str
    first_seen: str
    last_seen: str
    state: SignalState = "open"
    admitted_to_attention: bool = False
    env: str | None = None
    security_class: SecurityClass | None = None
    evidence: SignalEvidence | None = None
    state_by: str | None = None
    state_at: str | None = None
    snooze_until: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "agent": self.agent,
            "category": self.category,
            "kind": self.kind,
            "severity": self.severity,
            "title": self.title,
            "reason": self.reason,
            "links": self.links.to_dict(),
            "source": self.source,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "state": self.state,
            "admitted_to_attention": self.admitted_to_attention,
        }
        if self.env is not None:
            out["env"] = self.env
        if self.security_class is not None:
            out["class"] = self.security_class
        if self.evidence is not None:
            out["evidence"] = self.evidence.to_dict()
        if self.state_by is not None:
            out["state_by"] = self.state_by
        if self.state_at is not None:
            out["state_at"] = self.state_at
        if self.snooze_until is not None:
            out["snooze_until"] = self.snooze_until
        return out


@dataclass(frozen=True)
class SignalVulnerability:
    """One CVE or package vulnerability belonging to a security signal (`signal-detail/v1`)."""

    id: str
    severity: SignalSeverity
    package: str
    installed_version: str | None = None
    fixed_version: str | None = None
    package_type: str | None = None
    cvss: float | None = None
    location: str | None = None
    summary: str | None = None
    advisory_url: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "severity": self.severity,
            "package": self.package,
        }
        if self.installed_version is not None:
            out["installed_version"] = self.installed_version
        if self.fixed_version is not None:
            out["fixed_version"] = self.fixed_version
        if self.package_type is not None:
            out["package_type"] = self.package_type
        if self.cvss is not None:
            out["cvss"] = self.cvss
        if self.location is not None:
            out["location"] = self.location
        if self.summary is not None:
            out["summary"] = self.summary
        if self.advisory_url is not None:
            out["advisory_url"] = self.advisory_url
        return out


@dataclass(frozen=True)
class SignalSourceSummary:
    """Per-producer readiness and count included in `signals/v1`."""

    source: str
    status: SourceStatus
    count: int
    category: SignalCategory | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "source": self.source,
            "status": self.status,
            "count": self.count,
        }
        if self.category is not None:
            out["category"] = self.category
        if self.note is not None:
            out["note"] = self.note
        return out


@dataclass(frozen=True)
class SignalStateEntry:
    """Persisted shared state for one signal id (Firestore or local JSON)."""

    signal_id: str
    state: SignalState
    updated_by: str
    updated_at: str
    snooze_until: str | None = None


@dataclass(frozen=True)
class SignalScope:
    """Scope passed to a `SignalProducer.poll` call."""

    project: str | None = None
    catalog_projects: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()


@runtime_checkable
class SignalProducer(Protocol):
    """Swappable producer interface for `signals/v1`.

    Producers may optionally declare `emits_kinds` (`frozenset[str] | None`)
    and `emits_classes` (`frozenset[str] | None`) so view-scoped polls can
    skip sources that cannot emit signals for the requested view. Leaving both
    unset (`None`) runs the producer for every view.
    """

    @property
    def source_id(self) -> str: ...

    @property
    def category(self) -> SignalCategory: ...

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]: ...

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]: ...

    def ingest(self, event: Mapping[str, object]) -> Sequence[SignalRecord]: ...


@runtime_checkable
class SignalStateStore(Protocol):
    """Shared persistence interface for signal acknowledgement, snooze and resolve."""

    def get_states(self, signal_ids: Sequence[str]) -> Mapping[str, SignalStateEntry]: ...

    def set_state(self, entry: SignalStateEntry) -> None: ...
