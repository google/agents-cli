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

"""Data source readiness checks and guided onboarding (`source-status/v1`)."""

from __future__ import annotations

from google.agents.cli.hub.sources._probe import (
    ApiCheckResult,
    IamCheckResult,
    ProbeClient,
    ResourceProbeResult,
)
from google.agents.cli.hub.sources.builtins import (
    AgentAnomalyDetectionSource,
    ArtifactAnalysisSource,
    CloudBillingExportSource,
    CloudMonitoringSource,
    CloudTraceSource,
    ModelPolicySource,
    OsvSource,
    SecurityCommandCenterSource,
    ShadowDiscoverySource,
    builtin_sources,
)
from google.agents.cli.hub.sources.extensions import (
    ExtensionSourceProvider,
    extension_source_declarations,
    project_extension_hook_batch,
    resolve_extension_hook_window,
    try_project_metrics_v1_for_extension,
)
from google.agents.cli.hub.sources.query import (
    SOURCE_CATALOG_SCHEMA,
    SOURCE_QUERY_SCHEMA,
    VALID_RANGES,
    MeasureNotFoundError,
    ProviderRegistry,
    SourceNotFoundError,
    collect_source_catalog,
    default_provider_registry,
    project_agents_query,
    project_billing_export_query,
    project_evals_query,
    project_fleet_metrics_query,
    project_signals_query,
    run_source_query,
)
from google.agents.cli.hub.sources.registry import (
    SOURCE_STATUS_SCHEMA,
    SourceRegistry,
    collect_source_status,
    default_registry,
    evaluate_source,
)
from google.agents.cli.hub.sources.setup import (
    SOURCE_SETUP_SCHEMA,
    SourceSetupPlan,
    format_refused_guidance,
    is_self_serve_step,
    plan_source_setup,
    run_source_setup,
)

__all__ = [
    "SOURCE_CATALOG_SCHEMA",
    "SOURCE_QUERY_SCHEMA",
    "SOURCE_SETUP_SCHEMA",
    "SOURCE_STATUS_SCHEMA",
    "VALID_RANGES",
    "AgentAnomalyDetectionSource",
    "ApiCheckResult",
    "ArtifactAnalysisSource",
    "CloudBillingExportSource",
    "CloudMonitoringSource",
    "CloudTraceSource",
    "ExtensionSourceProvider",
    "IamCheckResult",
    "MeasureNotFoundError",
    "ModelPolicySource",
    "OsvSource",
    "ProbeClient",
    "ProviderRegistry",
    "ResourceProbeResult",
    "SecurityCommandCenterSource",
    "ShadowDiscoverySource",
    "SourceNotFoundError",
    "SourceRegistry",
    "SourceSetupPlan",
    "builtin_sources",
    "collect_source_catalog",
    "collect_source_status",
    "default_provider_registry",
    "default_registry",
    "evaluate_source",
    "extension_source_declarations",
    "format_refused_guidance",
    "is_self_serve_step",
    "plan_source_setup",
    "project_agents_query",
    "project_billing_export_query",
    "project_evals_query",
    "project_extension_hook_batch",
    "project_fleet_metrics_query",
    "project_signals_query",
    "resolve_extension_hook_window",
    "run_source_query",
    "run_source_setup",
    "try_project_metrics_v1_for_extension",
]
