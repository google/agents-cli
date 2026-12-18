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

"""Built-in `SourceDeclaration`s for core ACC metric and signal sources."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from google.agents.cli.hub.contracts.sources import (
    MeasureDef,
    RequirementHow,
    RequirementWho,
    SourceCategory,
    SourceDeclaration,
    SourceKind,
    SourceRequirement,
    SourceScope,
    SourceStatus,
)
from google.agents.cli.hub.discovery import (
    active_scanner_summary,
    default_discovery_sources,
)
from google.agents.cli.hub.governance import (
    load_governance_config,
    model_policy_requirement,
)
from google.agents.cli.hub.sources._probe import ProbeClient
from google.agents.cli.hub.sources.query import (
    billing_export_measures,
    cloud_monitoring_measures,
    cloud_trace_measures,
)

_CONSOLE = "https://console.cloud.google.com"


def _scope_project(scope: SourceScope) -> str | None:
    if scope.project:
        return scope.project
    if scope.catalog_projects:
        return scope.catalog_projects[0]
    return None


def _api_console_url(api: str, project: str | None) -> str:
    if project:
        return f"{_CONSOLE}/apis/library/{api}?project={project}"
    return f"{_CONSOLE}/apis/library/{api}"


def _iam_console_url(project: str | None) -> str:
    if project:
        return f"{_CONSOLE}/iam-admin/iam?project={project}"
    return f"{_CONSOLE}/iam-admin/iam"


def _enable_command(api: str, project: str | None) -> str:
    if project:
        return f"gcloud services enable {api} --project={project}"
    return f"gcloud services enable {api} --project=PROJECT_ID"


@dataclass(frozen=True)
class _ApiSpec:
    api: str
    label: str
    self_serve: bool
    who: RequirementWho
    cost_note: str
    docs_url: str


@dataclass(frozen=True)
class _IamSpec:
    role: str
    label: str
    permissions: tuple[str, ...]
    docs_url: str


class _GcpSourceBase:
    """Shared GCP API + IAM + optional resource probe logic for built-in sources."""

    source_id: str
    label: str
    category: SourceCategory
    kind: SourceKind = "builtin"
    feeds: tuple[str, ...]
    measures: tuple[MeasureDef, ...] | None = None
    _apis: tuple[_ApiSpec, ...] = ()
    _iam: _IamSpec | None = None

    def __init__(self, probe: ProbeClient | None = None) -> None:
        self._probe = probe or ProbeClient()

    def _check_gcp_prereqs(
        self, scope: SourceScope
    ) -> tuple[
        str | None, bool, list[SourceRequirement], SourceStatus | None, str | None
    ]:
        """Check project, sign-in, APIs, and IAM.

        Returns `(project, signed_in, reqs, forced_status, note)`.
        """
        project = _scope_project(scope)
        if project is None:
            reqs = self._unsatisfied_template(None)
            return (
                None,
                False,
                reqs,
                "unavailable",
                "No Google Cloud project is configured.",
            )

        signed_in, sign_in_note = self._probe.check_signed_in()
        if not signed_in:
            reqs = self._unsatisfied_template(project)
            return (
                project,
                False,
                reqs,
                "no_access",
                sign_in_note,
            )

        reqs: list[SourceRequirement] = []
        api_no_access = False
        api_unavailable = False
        notes: list[str] = []

        for spec in self._apis:
            res = self._probe.check_api(project, spec.api)
            satisfied = res.status == "enabled"
            if res.status == "no_access":
                api_no_access = True
                if res.detail:
                    notes.append(res.detail)
            elif res.status == "unavailable":
                api_unavailable = True
                if res.detail:
                    notes.append(res.detail)
            reqs.append(
                SourceRequirement(
                    kind="api",
                    id=spec.api,
                    label=spec.label,
                    satisfied=satisfied,
                    who=spec.who,
                    self_serve=spec.self_serve,
                    cost_note=spec.cost_note,
                    how=RequirementHow(
                        command=_enable_command(spec.api, project),
                        console_url=_api_console_url(spec.api, project),
                        docs_url=spec.docs_url,
                    ),
                )
            )

        iam_missing = False
        if self._iam is not None:
            iam_res = self._probe.check_iam_permissions(project, self._iam.permissions)
            if iam_res.access_denied:
                iam_missing = True
                if iam_res.error:
                    notes.append(iam_res.error)
                iam_ok = False
            elif iam_res.error is not None:
                api_unavailable = True
                notes.append(iam_res.error)
                iam_ok = False
            else:
                iam_ok = all(p in iam_res.granted for p in self._iam.permissions)
                if not iam_ok:
                    iam_missing = True
            reqs.append(
                SourceRequirement(
                    kind="iam_role",
                    id=self._iam.role,
                    label=self._iam.label,
                    satisfied=iam_ok,
                    who="project_admin",
                    self_serve=False,
                    how=RequirementHow(
                        console_url=_iam_console_url(project),
                        docs_url=self._iam.docs_url,
                    ),
                )
            )

        forced: SourceStatus | None = None
        if api_unavailable and not any(not r.satisfied and r.kind == "api" for r in reqs):
            forced = "unavailable"
        elif api_no_access and not any(
            not r.satisfied and r.kind == "api" and r.self_serve for r in reqs
        ):
            forced = "no_access"
        elif iam_missing and all(r.satisfied for r in reqs if r.kind != "iam_role"):
            forced = "no_access"
        elif api_unavailable:
            forced = "unavailable"

        note = "; ".join(dict.fromkeys(notes)) if notes else None
        return project, True, reqs, forced, note

    def _unsatisfied_template(self, project: str | None) -> list[SourceRequirement]:
        reqs: list[SourceRequirement] = [
            SourceRequirement(
                kind="api",
                id=spec.api,
                label=spec.label,
                satisfied=False,
                who=spec.who,
                self_serve=spec.self_serve,
                cost_note=spec.cost_note,
                how=RequirementHow(
                    command=_enable_command(spec.api, project),
                    console_url=_api_console_url(spec.api, project),
                    docs_url=spec.docs_url,
                ),
            )
            for spec in self._apis
        ]
        if self._iam is not None:
            reqs.append(
                SourceRequirement(
                    kind="iam_role",
                    id=self._iam.role,
                    label=self._iam.label,
                    satisfied=False,
                    who="project_admin",
                    self_serve=False,
                    how=RequirementHow(
                        console_url=_iam_console_url(project),
                        docs_url=self._iam.docs_url,
                    ),
                )
            )
        return reqs


class CloudMonitoringSource(_GcpSourceBase):
    """Cloud Monitoring v3 metrics and alert incidents."""

    source_id = "cloud_monitoring"
    label = "Cloud Monitoring"
    category: SourceCategory = "reliability"
    feeds = (
        "request_rate",
        "error_rate",
        "latency_p95",
        "cpu_utilization",
        "memory_utilization",
        "alerts",
    )
    _apis = (
        _ApiSpec(
            api="monitoring.googleapis.com",
            label="Cloud Monitoring API",
            self_serve=True,
            who="self",
            cost_note=(
                "Free to enable; standard Google Cloud Monitoring ingestion and API "
                "read quotas apply."
            ),
            docs_url="https://cloud.google.com/monitoring/api/v3",
        ),
    )
    _iam = _IamSpec(
        role="roles/monitoring.viewer",
        label="Monitoring Viewer role",
        permissions=("monitoring.timeSeries.list", "monitoring.alertPolicies.list"),
        docs_url="https://cloud.google.com/monitoring/access-control",
    )

    def __init__(self, probe: ProbeClient | None = None) -> None:
        super().__init__(probe)
        self.measures = cloud_monitoring_measures()

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        _, _, reqs, _, _ = self._check_gcp_prereqs(scope)
        return reqs

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        _, _, reqs, forced, note = self._check_gcp_prereqs(scope)
        return reqs, forced, note


class CloudTraceSource(_GcpSourceBase):
    """Cloud Trace and BigQuery trajectory datasets (`bq://`)."""

    source_id = "cloud_trace"
    label = "Cloud Trace & BigQuery"
    category: SourceCategory = "reliability"
    feeds = ("traces", "turn_latency_p95", "turn_error_rate", "token_usage")
    _apis = (
        _ApiSpec(
            api="cloudtrace.googleapis.com",
            label="Cloud Trace API",
            self_serve=True,
            who="self",
            cost_note=(
                "Free to enable; Cloud Trace includes a monthly free ingestion "
                "allotment, then per-span pricing applies."
            ),
            docs_url="https://cloud.google.com/trace/docs",
        ),
        _ApiSpec(
            api="bigquery.googleapis.com",
            label="BigQuery API",
            self_serve=True,
            who="self",
            cost_note=(
                "Free to enable; BigQuery queries bill per bytes scanned (capped at "
                "10 GiB per read)."
            ),
            docs_url="https://cloud.google.com/bigquery/pricing",
        ),
    )
    _iam = _IamSpec(
        role="roles/cloudtrace.user",
        label="Cloud Trace User & BigQuery Job User roles",
        permissions=("cloudtrace.traces.list", "bigquery.jobs.create"),
        docs_url="https://cloud.google.com/trace/docs/iam",
    )

    def __init__(self, probe: ProbeClient | None = None) -> None:
        super().__init__(probe)
        self.measures = cloud_trace_measures()

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        _, _, reqs, _, _ = self._check_gcp_prereqs(scope)
        return reqs

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        _, _, reqs, forced, note = self._check_gcp_prereqs(scope)
        return reqs, forced, note


class ArtifactAnalysisSource(_GcpSourceBase):
    """Artifact Analysis container vulnerability and secret occurrences."""

    source_id = "artifact_analysis"
    label = "Artifact Analysis"
    category: SourceCategory = "security"
    feeds = ("vulnerable_agents", "image_cves")
    _apis = (
        _ApiSpec(
            api="containeranalysis.googleapis.com",
            label="Container Analysis API",
            self_serve=True,
            who="self",
            cost_note="Free to enable for reading existing vulnerability occurrences.",
            docs_url="https://cloud.google.com/artifact-analysis/docs",
        ),
        _ApiSpec(
            api="containerscanning.googleapis.com",
            label="Container Scanning API",
            self_serve=False,
            who="project_admin",
            cost_note=(
                "$0.26 per initial scan of each image digest pushed to Artifact "
                "Registry (cloud.google.com/artifact-analysis/pricing)."
            ),
            docs_url="https://cloud.google.com/artifact-analysis/pricing",
        ),
    )
    _iam = _IamSpec(
        role="roles/containeranalysis.occurrences.viewer",
        label="Container Analysis Occurrences Viewer role",
        permissions=("containeranalysis.occurrences.list",),
        docs_url="https://cloud.google.com/artifact-analysis/docs/access-control",
    )

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        _, _, reqs, _, _ = self._check_gcp_prereqs(scope)
        return reqs

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        _, _, reqs, forced, note = self._check_gcp_prereqs(scope)
        return reqs, forced, note


class OsvSource:
    """Public OSV vulnerability feed (`api.osv.dev`) for locked dependencies."""

    source_id = "osv"
    label = "OSV"
    category: SourceCategory = "security"
    feeds = ("vulnerable_agents", "lockfile_cves")

    def __init__(self, probe: ProbeClient | None = None) -> None:
        self._probe = probe or ProbeClient()

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        reqs, _, _ = self.check_with_status(scope)
        return reqs

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        del scope
        reachable, detail = self._probe.check_public_url()
        req = SourceRequirement(
            kind="config",
            id="osv.dev",
            label="Public OSV API (api.osv.dev) reachable",
            satisfied=reachable,
            who="self",
            self_serve=False,
            cost_note=(
                "Free public vulnerability service (osv.dev); no GCP billing or "
                "authentication required."
            ),
            how=RequirementHow(docs_url="https://google.github.io/osv.dev/api/"),
        )
        forced: SourceStatus | None = None if reachable else "unavailable"
        return (req,), forced, detail


class SecurityCommandCenterSource(_GcpSourceBase):
    """Security Command Center threat and vulnerability findings."""

    source_id = "scc"
    label = "Security Command Center"
    category: SourceCategory = "security"
    feeds = ("security_incidents", "threat_findings", "vulnerable_agents")
    _apis = (
        _ApiSpec(
            api="securitycenter.googleapis.com",
            label="Security Command Center API",
            self_serve=True,
            who="self",
            cost_note=(
                "Free to enable the API; Standard tier is free, while Premium tier "
                "bills pay-as-you-go or by subscription."
            ),
            docs_url="https://cloud.google.com/security-command-center/docs",
        ),
    )
    _iam = _IamSpec(
        role="roles/securitycenter.findingsViewer",
        label="Security Center Findings Viewer role",
        permissions=("securitycenter.findings.list",),
        docs_url="https://cloud.google.com/security-command-center/docs/access-control",
    )

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        reqs, _, _ = self.check_with_status(scope)
        return reqs

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        project, signed_in, base_reqs, forced, note = self._check_gcp_prereqs(scope)
        tier_satisfied = False
        extra_note = note
        if project is not None and signed_in:
            api_ok = any(
                r.kind == "api"
                and r.id == "securitycenter.googleapis.com"
                and r.satisfied
                for r in base_reqs
            )
            iam_ok = any(r.kind == "iam_role" and r.satisfied for r in base_reqs)
            if api_ok and iam_ok:
                probe_res = self._probe.probe_resource(
                    project,
                    f"https://securitycenter.googleapis.com/v2/projects/{project}"
                    "/sources/-/locations/global/findings",
                    params={"pageSize": 1},
                )
                if probe_res.status == "ok":
                    tier_satisfied = True
                elif probe_res.status == "no_access" and forced is None:
                    forced = "no_access"
                    extra_note = probe_res.detail or note
                elif probe_res.status == "unavailable" and forced is None:
                    forced = "unavailable"
                    extra_note = probe_res.detail or note

        tier_url = (
            f"{_CONSOLE}/security/command-center/overview?project={project}"
            if project
            else f"{_CONSOLE}/security/command-center/overview"
        )
        tier_req = SourceRequirement(
            kind="tier",
            id="scc_premium",
            label="Security Command Center Premium tier (for threat detection)",
            satisfied=tier_satisfied,
            who="project_admin",
            self_serve=False,
            cost_note=(
                "Standard tier is free; Premium tier bills pay-as-you-go (Cloud Run "
                "$0.0071/vCPU-hr, Artifact Registry $0.20/scan) or subscription."
            ),
            how=RequirementHow(
                console_url=tier_url,
                docs_url="https://cloud.google.com/security-command-center/pricing",
            ),
        )
        reqs = [*base_reqs, tier_req]
        if not tier_satisfied and forced == "no_access":
            # Keep no_access when IAM is missing; otherwise tier needs setup.
            pass
        elif not tier_satisfied and forced is None:
            forced = "needs_setup"
        return reqs, forced, extra_note


class AgentAnomalyDetectionSource(_GcpSourceBase):
    """Agent Anomaly Detection (allowlisted Preview writing to SCC)."""

    source_id = "agent_anomaly_detection"
    label = "Agent Anomaly Detection"
    category: SourceCategory = "security"
    feeds = ("security_incidents", "agent_anomalies")
    _apis = (
        _ApiSpec(
            api="securitycenter.googleapis.com",
            label="Security Command Center API",
            self_serve=True,
            who="self",
            cost_note=(
                "Free to enable the API; Agent Anomaly Detection writes findings to "
                "Security Command Center at any tier."
            ),
            docs_url="https://cloud.google.com/gemini-enterprise-agent-platform/agent-anomalies-overview",
        ),
    )

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        reqs, _, _ = self.check_with_status(scope)
        return reqs

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        project, _, base_reqs, forced, note = self._check_gcp_prereqs(scope)
        allowlist_req = SourceRequirement(
            kind="allowlist",
            id="agent_anomaly_detection_preview",
            label="Agent Anomaly Detection Preview allowlist",
            satisfied=False,
            who="org_admin",
            self_serve=False,
            cost_note=(
                "Preview behind an allowlist; findings surface in Security Command "
                "Center at Standard, Premium, or Enterprise tier."
            ),
            how=RequirementHow(
                console_url=(
                    f"{_CONSOLE}/security/command-center/overview?project={project}"
                    if project
                    else f"{_CONSOLE}/security/command-center/overview"
                ),
                docs_url="https://cloud.google.com/gemini-enterprise-agent-platform/agent-anomalies-overview",
            ),
        )
        reqs = [*base_reqs, allowlist_req]
        if forced is None:
            forced = "needs_setup"
        return reqs, forced, note


class CloudBillingExportSource(_GcpSourceBase):
    """Cloud Billing BigQuery export billed Vertex AI spend."""

    source_id = "cloud_billing_export"
    label = "Cloud Billing Export"
    category: SourceCategory = "cost"
    feeds = ("project_vertex_spend", "agent_billed_spend")
    _apis = (
        _ApiSpec(
            api="bigquery.googleapis.com",
            label="BigQuery API",
            self_serve=True,
            who="self",
            cost_note=(
                "Free to enable; Cloud Billing export queries bill per bytes scanned "
                "(capped at 10 GiB per read)."
            ),
            docs_url="https://cloud.google.com/bigquery/pricing",
        ),
    )
    _iam = _IamSpec(
        role="roles/bigquery.jobUser",
        label="BigQuery Job User & Data Viewer roles",
        permissions=("bigquery.jobs.create",),
        docs_url="https://cloud.google.com/billing/docs/how-to/export-data-bigquery-tables",
    )

    def __init__(
        self,
        probe: ProbeClient | None = None,
        *,
        user_config_dir: Path | None = None,
    ) -> None:
        super().__init__(probe)
        self._user_config_dir = user_config_dir
        self.measures = billing_export_measures()

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        reqs, _, _ = self.check_with_status(scope)
        return reqs

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        from google.agents.cli.deployments.pricing._billed import (
            resolve_billing_export_table,
        )

        project, _, base_reqs, forced, note = self._check_gcp_prereqs(scope)
        table_configured = False
        table_err: str | None = None
        try:
            table_configured = (
                resolve_billing_export_table(user_config_dir=self._user_config_dir)
                is not None
            )
        except ValueError as exc:
            table_err = str(exc)
        config_req = SourceRequirement(
            kind="config",
            id="hub.billing_export",
            label="Configure billing_export (`project.dataset.table`) in hub.yaml",
            satisfied=table_configured,
            who="billing_admin",
            self_serve=False,
            cost_note=(
                "Reads your existing Standard or Detailed Cloud Billing BigQuery export; "
                "requires billing export enabled in Cloud Billing."
            ),
            how=RequirementHow(
                console_url=(
                    f"{_CONSOLE}/billing/export?project={project}"
                    if project
                    else f"{_CONSOLE}/billing/export"
                ),
                docs_url="https://cloud.google.com/billing/docs/how-to/export-data-bigquery-tables",
            ),
        )
        reqs = [*base_reqs, config_req]
        if not table_configured and forced is None:
            forced = "needs_setup"
        extra_note = table_err or note
        return reqs, forced, extra_note


class ModelPolicySource:
    """Governance model policy configured in `hub.yaml` (`governance.approved_models`)."""

    source_id = "model_policy"
    label = "Model policy"
    category: SourceCategory = "governance"
    kind: SourceKind = "builtin"
    feeds = ("unapproved_models", "model_mix")

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        reqs, _, _ = self.check_with_status(scope)
        return reqs

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        cfg = load_governance_config(user_config_dir=scope.user_config_dir)
        req = model_policy_requirement(cfg, config_dir=scope.user_config_dir)
        if cfg.model_policy_configured:
            count = len(cfg.approved_models)
            suffix = "" if count == 1 else "s"
            return (
                (req,),
                "ready",
                f"{count} approved model pattern{suffix} configured in hub.yaml.",
            )
        return (
            (req,),
            "needs_setup",
            "Set governance.approved_models in hub.yaml to evaluate model policy.",
        )


class ShadowDiscoverySource:
    """Discovery coverage for unregistered (`shadow`) agents across watched projects."""

    source_id = "shadow_discovery"
    label = "Agent discovery"
    category: SourceCategory = "governance"
    kind: SourceKind = "builtin"
    feeds = ("shadow_agents",)

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        reqs, _, _ = self.check_with_status(scope)
        return reqs

    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]:
        has_projects = bool(scope.project or scope.catalog_projects)
        req = SourceRequirement(
            kind="config",
            id="hub.yaml:projects",
            label="Watched Google Cloud projects",
            satisfied=has_projects,
            who="self",
            self_serve=False,
            how=RequirementHow(
                command="agents-cli hub projects set --project <PROJECT_ID>",
            ),
        )
        if not has_projects:
            return (
                (req,),
                "needs_setup",
                "Add a watched project to discover unregistered agents.",
            )
        active = [s for s in default_discovery_sources() if s.enabled(scope)]
        return ((req,), "ready", active_scanner_summary(active))


def builtin_sources(
    probe: ProbeClient | None = None,
) -> tuple[SourceDeclaration, ...]:
    """Return instances of every built-in core `SourceDeclaration`."""
    shared = probe or ProbeClient()
    return (
        CloudMonitoringSource(shared),
        CloudTraceSource(shared),
        ArtifactAnalysisSource(shared),
        OsvSource(shared),
        SecurityCommandCenterSource(shared),
        AgentAnomalyDetectionSource(shared),
        CloudBillingExportSource(shared),
        ModelPolicySource(),
        ShadowDiscoverySource(),
    )
