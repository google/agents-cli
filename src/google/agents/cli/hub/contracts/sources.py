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

"""Source readiness, catalog, and query contracts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

RequirementKind = Literal[
    "api",
    "iam_role",
    "tier",
    "billing",
    "allowlist",
    "config",
]
RequirementWho = Literal[
    "self",
    "project_admin",
    "org_admin",
    "billing_admin",
]
SourceStatus = Literal[
    "ready",
    "needs_setup",
    "no_access",
    "unavailable",
    "off",
]
SourceCategory = Literal[
    "reliability",
    "quality",
    "cost",
    "security",
    "governance",
    "deploy",
    "state",
]
SourceKind = Literal["builtin", "extension", "external"]
MetricKind = Literal["count", "ratio", "percentile", "flow", "stock"]
MetricUnit = Literal[
    "count",
    "ratio",
    "ms",
    "seconds",
    "tokens",
    "usd",
    "agents",
    "bytes",
    "custom",
]


@dataclass(frozen=True)
class MeasureDef:
    """Metadata describing one metric advertised by a data source."""

    id: str
    label: str
    unit: MetricUnit
    kind: MetricKind
    unit_label: str | None = None
    dimensions: tuple[str, ...] = ()
    caveats: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "label": self.label,
            "unit": self.unit,
            "kind": self.kind,
        }
        if self.unit_label is not None:
            out["unit_label"] = self.unit_label
        if self.dimensions:
            out["dimensions"] = list(self.dimensions)
        if self.caveats:
            out["caveats"] = list(self.caveats)
        return out


@dataclass(frozen=True)
class RequirementHow:
    """Actionable instructions for satisfying a source requirement."""

    command: str | None = None
    console_url: str | None = None
    docs_url: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {}
        if self.command is not None:
            out["command"] = self.command
        if self.console_url is not None:
            out["console_url"] = self.console_url
        if self.docs_url is not None:
            out["docs_url"] = self.docs_url
        return out


@dataclass(frozen=True)
class SourceRequirement:
    """One prerequisite a metric source or signal producer declares."""

    kind: RequirementKind
    id: str
    label: str
    satisfied: bool
    who: RequirementWho
    how: RequirementHow
    self_serve: bool = False
    cost_note: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "kind": self.kind,
            "id": self.id,
            "label": self.label,
            "satisfied": self.satisfied,
            "who": self.who,
            "how": self.how.to_dict(),
        }
        if self.self_serve:
            out["self_serve"] = True
        if self.cost_note is not None:
            out["cost_note"] = self.cost_note
        return out


@dataclass(frozen=True)
class SourceStatusEntry:
    """Readiness report for one source (`source-status/v1`)."""

    id: str
    label: str
    category: SourceCategory
    status: SourceStatus
    feeds: tuple[str, ...]
    requirements: tuple[SourceRequirement, ...]
    note: str | None = None
    kind: SourceKind | None = None
    dynamic_catalog: bool | None = None
    measures: tuple[MeasureDef, ...] | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "label": self.label,
            "category": self.category,
            "status": self.status,
            "feeds": list(self.feeds),
            "requirements": [r.to_dict() for r in self.requirements],
        }
        if self.kind is not None:
            out["kind"] = self.kind
        if self.dynamic_catalog is not None:
            out["dynamic_catalog"] = self.dynamic_catalog
        if self.measures is not None:
            out["measures"] = [m.to_dict() for m in self.measures]
        if self.note is not None:
            out["note"] = self.note
        return out


@dataclass(frozen=True)
class SourceScope:
    """Scope passed when checking source readiness as the signed-in person."""

    project: str | None = None
    catalog_projects: tuple[str, ...] = ()
    user_config_dir: Path | None = None


@dataclass(frozen=True)
class SourceQueryRequest:
    """Batched query request scoped to one data source (`source-query/v1`)."""

    source: str
    measures: tuple[str, ...] = ()
    group_by: str | None = None
    range_id: str = "7d"
    agents: tuple[str, ...] = ()
    env: str | None = None
    project: str | None = None
    catalog_projects: tuple[str, ...] = ()


@runtime_checkable
class SourceDeclaration(Protocol):
    """Protocol implemented by every metric source and signal producer."""

    @property
    def source_id(self) -> str: ...

    @property
    def label(self) -> str: ...

    @property
    def category(self) -> SourceCategory: ...

    @property
    def feeds(self) -> Sequence[str]: ...

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]: ...


@runtime_checkable
class DataSourceProvider(Protocol):
    """Protocol implemented by queryable data sources (`source-catalog/v1`, `source-query/v1`)."""

    @property
    def source_id(self) -> str: ...

    @property
    def aliases(self) -> Sequence[str]: ...

    @property
    def kind(self) -> SourceKind: ...

    @property
    def dynamic_catalog(self) -> bool: ...

    def describe_measures(self, scope: SourceScope) -> Sequence[MeasureDef]: ...

    def query(self, request: SourceQueryRequest) -> Mapping[str, object]: ...
