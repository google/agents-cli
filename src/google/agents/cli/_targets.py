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

"""Pure core deployment target capability table (zero-dependency leaf).

Every hub, deployments, deploy, publish, and UI module reads core target sets
and capabilities from this table (served to ACC via `GET /api/v1/info`). Any
target outside `CORE_TARGETS` belongs to an extension.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

LOCAL = "local"
AGENT_RUNTIME = "agent_runtime"
CLOUD_RUN = "cloud_run"
GKE = "gke"
OTHER = "other"
NONE = "none"


@dataclass(frozen=True)
class TargetSpec:
    """Declarative capability descriptor for one core deployment target."""

    id: str
    label: str
    cli_slug: str
    is_endpoint: bool = False
    catalog_record: bool = False
    user_selectable: bool = False
    deployable: bool = False
    live_status: bool = False
    runtime_proxy: bool = False
    logs: bool = False
    revisions: bool = False
    metrics: bool = False
    alerts: bool = False
    trace_series: bool = False
    artifact_analysis: bool = False
    url_resource: bool = False
    live_streaming: bool = False
    resource_collection: str | None = None
    deploy_options: tuple[str, ...] = ()

    def to_wire(self) -> dict[str, Any]:
        """Serialize as one `hub-info/v1` `targets[]` entry."""
        return {
            "id": self.id,
            "label": self.label,
            "cli_slug": self.cli_slug,
            "is_endpoint": self.is_endpoint,
            "catalog_record": self.catalog_record,
            "user_selectable": self.user_selectable,
            "deployable": self.deployable,
            "live_status": self.live_status,
            "runtime_proxy": self.runtime_proxy,
            "logs": self.logs,
            "revisions": self.revisions,
            "metrics": self.metrics,
            "alerts": self.alerts,
            "trace_series": self.trace_series,
            "artifact_analysis": self.artifact_analysis,
            "url_resource": self.url_resource,
            "live_streaming": self.live_streaming,
            "resource_collection": self.resource_collection,
            "deploy_options": list(self.deploy_options),
        }


CORE_TARGET_SPECS: tuple[TargetSpec, ...] = (
    TargetSpec(
        id=LOCAL,
        label="Local",
        cli_slug="local",
        live_streaming=True,
    ),
    TargetSpec(
        id=AGENT_RUNTIME,
        label="Agent Runtime",
        cli_slug="agent-runtime",
        is_endpoint=True,
        catalog_record=True,
        user_selectable=True,
        deployable=True,
        live_status=True,
        runtime_proxy=True,
        logs=True,
        revisions=True,
        metrics=True,
        alerts=True,
        trace_series=True,
        live_streaming=False,
        resource_collection="reasoningEngines",
        deploy_options=("service_name", "agent_identity", "update_only"),
    ),
    TargetSpec(
        id=CLOUD_RUN,
        label="Cloud Run",
        cli_slug="cloud-run",
        is_endpoint=True,
        catalog_record=True,
        user_selectable=True,
        deployable=True,
        live_status=True,
        runtime_proxy=True,
        logs=True,
        revisions=True,
        metrics=True,
        alerts=True,
        trace_series=True,
        artifact_analysis=True,
        live_streaming=True,
        resource_collection="services",
        deploy_options=("service_name", "ingress", "iap"),
    ),
    TargetSpec(
        id=GKE,
        label="GKE",
        cli_slug="gke",
        is_endpoint=True,
        catalog_record=True,
        user_selectable=True,
        deployable=True,
        trace_series=True,
        url_resource=True,
        live_streaming=True,
        deploy_options=("cluster_name",),
    ),
    TargetSpec(
        id=OTHER,
        label="Other",
        cli_slug="other",
        is_endpoint=True,
        catalog_record=True,
        user_selectable=True,
        url_resource=True,
        live_streaming=True,
    ),
    TargetSpec(
        id=NONE,
        label="None",
        cli_slug="none",
        catalog_record=True,
    ),
)

TARGETS_BY_ID: Mapping[str, TargetSpec] = MappingProxyType(
    {spec.id: spec for spec in CORE_TARGET_SPECS}
)
CORE_TARGETS: tuple[str, ...] = tuple(spec.id for spec in CORE_TARGET_SPECS)
CATALOG_TARGETS: tuple[str, ...] = tuple(
    spec.id for spec in CORE_TARGET_SPECS if spec.catalog_record
)
USER_TARGETS: tuple[str, ...] = tuple(
    spec.id for spec in CORE_TARGET_SPECS if spec.user_selectable
)
DEPLOYABLE_TARGETS: tuple[str, ...] = tuple(
    spec.id for spec in CORE_TARGET_SPECS if spec.deployable
)
ALERTED_TARGETS: tuple[str, ...] = tuple(
    spec.id for spec in CORE_TARGET_SPECS if spec.alerts
)
NON_ENDPOINT_TARGETS: frozenset[str] = frozenset(
    spec.id for spec in CORE_TARGET_SPECS if not spec.is_endpoint
)
TARGET_DISPLAY_NAMES: Mapping[str, str] = MappingProxyType(
    {spec.id: spec.label for spec in CORE_TARGET_SPECS}
)
RESOURCE_COLLECTION_TARGETS: Mapping[str, str] = MappingProxyType(
    {
        spec.resource_collection: spec.id
        for spec in CORE_TARGET_SPECS
        if spec.resource_collection
    }
)


def get_target_spec(target: object) -> TargetSpec | None:
    """Return the core `TargetSpec` for `target`, or None for unknown/extension targets."""
    if not isinstance(target, str):
        return None
    return TARGETS_BY_ID.get(target)


def is_core_target(target: object) -> bool:
    """Whether `target` is one of the core targets in `CORE_TARGET_SPECS`."""
    return isinstance(target, str) and target in TARGETS_BY_ID


def target_supports(target: object, capability: str) -> bool:
    """Whether `target` is a core target that declares boolean `capability` as True."""
    spec = get_target_spec(target)
    if spec is None:
        return False
    return bool(getattr(spec, capability, False))


def target_deploy_option_supported(target: str | None, option: str) -> bool:
    """Whether hub deploy POST option `option` applies to `target` (always True when `target` is omitted)."""
    if target is None:
        return True
    spec = TARGETS_BY_ID.get(target)
    return spec is not None and option in spec.deploy_options


def deploy_option_targets(option: str) -> tuple[str, ...]:
    """Core deployable targets that accept hub deploy option `option`."""
    return tuple(
        spec.id
        for spec in CORE_TARGET_SPECS
        if spec.deployable and option in spec.deploy_options
    )


def schema_user_target(target: object) -> str:
    """Coerce `target` into a `USER_TARGETS` schema enum value, falling back to `other`."""
    if isinstance(target, str) and target in USER_TARGETS:
        return target
    return OTHER


def unsupported_target_label(target: str) -> str:
    """Human label for unsupported-target prose (`GKE` for `gke`, lowercase `other` for `other`)."""
    spec = TARGETS_BY_ID.get(target)
    if spec is None or spec.id == OTHER:
        return target
    return spec.label


def target_for_resource_collection(collection: str | None) -> str:
    """Core target id for a GCP resource collection (`reasoningEngines`, `services`), else `other`."""
    if not collection:
        return OTHER
    return RESOURCE_COLLECTION_TARGETS.get(collection, OTHER)


def target_capabilities_payload() -> list[dict[str, Any]]:
    """Wire `hub-info/v1` `targets` list serialized directly from `CORE_TARGET_SPECS`."""
    return [spec.to_wire() for spec in CORE_TARGET_SPECS]
