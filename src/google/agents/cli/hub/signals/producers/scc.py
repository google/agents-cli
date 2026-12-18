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

"""Security Command Center (`class: "threat"`) producer for `signals/v1` (#1663)."""

from __future__ import annotations

import base64
import contextvars
import json
import re
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

import click

from google.agents.cli._gcp_client import GcpClient, GcpHttpError
from google.agents.cli._local_repos import read_hub_config
from google.agents.cli._text import FREE_TEXT_CONTROL_CHARS_RUN
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub.contracts import (
    RequirementHow,
    SignalEvidence,
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
    SignalSeverity,
    SignalState,
    SourceRequirement,
    SourceScope,
)
from google.agents.cli.hub.fleet import fleet_resource_key, parse_fleet_resource
from google.agents.cli.hub.signals.context import (
    ProducerContext,
    ProducerError,
    iso,
    signal_id,
)

SOURCE_ID = "scc"
SCC_API_BASE = "https://securitycenter.googleapis.com/v2"
SCC_API_NAME = "securitycenter.googleapis.com"
_THREAT_FILTER = 'findingClass="THREAT" AND state="ACTIVE"'
_MAX_PAGES = 5
_SEVERITY_MAP: dict[str, SignalSeverity] = {
    "CRITICAL": "critical",
    "HIGH": "high",
    "MEDIUM": "medium",
    "LOW": "low",
}
_STATE_MAP: dict[str, SignalState] = {
    "ACTIVE": "open",
    "INACTIVE": "resolved",
}
_FULL_CAI_RESOURCE_RE = re.compile(
    r"^//(?:run|aiplatform)\.googleapis\.com/(projects/[^/]+/locations/[^/]+/"
    r"(?:services|reasoningEngines)/[^/]+)$"
)


def producers(context: ProducerContext) -> Sequence[SignalProducer]:
    """Return the SCC threat producer; `feed.py` handles disabled status."""
    return (SccProducer(context=context),)


class SccProducer:
    """Reads Security Command Center v2 `THREAT` findings and declares setup requirements."""

    source_id = SOURCE_ID
    label = "Security Command Center"
    category: Literal["security"] = "security"
    feeds = ("security_incidents",)
    emits_kinds: frozenset[str] = frozenset()
    emits_classes: frozenset[str] = frozenset({"threat"})

    def __init__(
        self,
        *,
        client: GcpClient | None = None,
        context: ProducerContext | None = None,
        user_config_dir: Path | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._context = context
        self._client = client or (context.client if context is not None else None)
        self._user_config_dir = (
            user_config_dir
            if user_config_dir is not None
            else (context.user_config_dir if context is not None else None)
        )
        self._now = now or (
            (lambda: context.now) if context is not None else (lambda: datetime.now(UTC))
        )

    def _requirement_projects(self, scope: SourceScope) -> list[str]:
        ordered = list(
            dict.fromkeys(
                p
                for p in (scope.project, *scope.catalog_projects)
                if isinstance(p, str) and p
            )
        )
        if ordered:
            return ordered
        cfg_dir = (
            self._user_config_dir
            if self._user_config_dir is not None
            else user_config_root()
        )
        return list(read_hub_config(cfg_dir, []).projects)

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        """Declare SCC API, Premium tier, and Agent Anomaly Detection allowlist requirements."""
        projects = self._requirement_projects(scope)
        if not projects:
            return (
                SourceRequirement(
                    kind="config",
                    id="gcp_project",
                    label="Connect a Google Cloud project",
                    satisfied=False,
                    who="self",
                    self_serve=True,
                    how=RequirementHow(
                        command="agents-cli hub projects",
                    ),
                ),
            )
        project = projects[0]
        api_ok, iam_ok = False, None
        if len(projects) == 1:
            results = [(projects[0], self._probe_scc(projects[0]))]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(projects))) as pool:
                probe_futures = [
                    pool.submit(
                        lambda ctx, proj: ctx.run(self._probe_scc, proj),
                        contextvars.copy_context(),
                        candidate,
                    )
                    for candidate in projects
                ]
                probes = [f.result() for f in probe_futures]
            results = list(zip(projects, probes, strict=True))
        first_api_project: str | None = None
        for candidate, (cand_api, cand_iam) in results:
            if cand_api and cand_iam is not False:
                api_ok, iam_ok = True, cand_iam
                project = candidate
                break
            if cand_api:
                api_ok = True
                if first_api_project is None:
                    first_api_project = candidate
                    iam_ok = cand_iam
        else:
            if first_api_project is not None:
                project = first_api_project
        settings = self._context.settings(SOURCE_ID) if self._context is not None else {}
        tier_cfg = str(settings.get("tier") or "").strip().lower()
        tier_ok = api_ok and tier_cfg != "standard"
        allowlisted = bool(settings.get("anomaly_detection_allowlisted", False))

        proj_flag = f" --project={project}" if project else ""
        proj_query = f"?project={project}" if project else ""
        reqs: list[SourceRequirement] = [
            SourceRequirement(
                kind="api",
                id=SCC_API_NAME,
                label="Enable Security Command Center API",
                satisfied=api_ok,
                who="project_admin",
                self_serve=False,
                cost_note="Standard tier is free; Premium tier is billed per resource.",
                how=RequirementHow(
                    command=f"gcloud services enable {SCC_API_NAME}{proj_flag}",
                    console_url=(
                        f"https://console.cloud.google.com/security/command-center"
                        f"{proj_query}"
                    ),
                    docs_url="https://cloud.google.com/security-command-center/docs",
                ),
            ),
            SourceRequirement(
                kind="tier",
                id="scc_premium_tier",
                label="Activate Security Command Center Premium tier",
                satisfied=tier_ok,
                who="project_admin",
                self_serve=False,
                cost_note=(
                    "Standard tier is free; Premium tier is pay-as-you-go "
                    "(Cloud Run $0.0071/vCPU-hour) or subscription, with a 30-day "
                    "project trial."
                ),
                how=RequirementHow(
                    console_url=(
                        "https://console.cloud.google.com/security/command-center/"
                        f"settings{proj_query}"
                    ),
                    docs_url=(
                        "https://docs.cloud.google.com/security-command-center/docs/"
                        "activate-scc-for-a-project"
                    ),
                ),
            ),
            SourceRequirement(
                kind="allowlist",
                id="agent_anomaly_detection",
                label="Request Agent Anomaly Detection allowlist (Preview)",
                satisfied=allowlisted,
                who="org_admin",
                self_serve=False,
                cost_note=(
                    "Preview detector behind an allowlist; writes findings to SCC at "
                    "Standard, Premium, or Enterprise tier."
                ),
                how=RequirementHow(
                    docs_url=(
                        "https://docs.cloud.google.com/"
                        "gemini-enterprise-agent-platform/agent-anomalies-overview"
                    ),
                ),
            ),
        ]
        if iam_ok is False:
            reqs.append(
                SourceRequirement(
                    kind="iam_role",
                    id="roles/securitycenter.findingsViewer",
                    label="Grant Security Command Center Findings Viewer role",
                    satisfied=False,
                    who="project_admin",
                    self_serve=False,
                    how=RequirementHow(
                        console_url=(
                            f"https://console.cloud.google.com/iam-admin/iam{proj_query}"
                        ),
                        docs_url=(
                            "https://docs.cloud.google.com/security-command-center/"
                            "docs/access-control"
                        ),
                    ),
                )
            )
        return tuple(reqs)

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        """Poll SCC v2 `THREAT` findings; raise `ProducerError` when SCC is disabled."""
        projects = self._scope_projects(scope)
        if not projects:
            return ()

        client = self._get_client()
        agent_by_key, env_by_key = self._deployment_index()
        allowed_agents = set(scope.agents)
        now_iso = iso(self._now())
        signals: list[SignalRecord] = []

        for project in projects:
            results = self._list_threat_findings(client, project)
            for item in results:
                finding = item.get("finding") if "finding" in item else item
                if not isinstance(finding, Mapping):
                    continue
                resource = item.get("resource")
                sig = self._finding_to_signal(
                    finding,
                    resource_doc=resource if isinstance(resource, Mapping) else None,
                    project=project,
                    agent_by_key=agent_by_key,
                    env_by_key=env_by_key,
                    allowed_agents=allowed_agents,
                    now_iso=now_iso,
                )
                if sig is not None and sig.state == "open":
                    signals.append(sig)
        return tuple(signals)

    def ingest(self, event: Mapping[str, object]) -> Sequence[SignalRecord]:
        """Parse an SCC `NotificationConfig` Pub/Sub or finding payload into signals."""
        payload = _unwrap_pubsub_json(event)
        if payload is None:
            return ()
        finding = payload.get("finding") if "finding" in payload else payload
        if not isinstance(finding, Mapping):
            return ()
        resource = payload.get("resource")
        agent_by_key, env_by_key = self._deployment_index()
        project = _project_from_finding_name(str(finding.get("name") or ""))
        sig = self._finding_to_signal(
            finding,
            resource_doc=resource if isinstance(resource, Mapping) else None,
            project=project,
            agent_by_key=agent_by_key,
            env_by_key=env_by_key,
            allowed_agents=set(),
            now_iso=iso(self._now()),
        )
        return (sig,) if sig is not None else ()

    def _get_client(self) -> GcpClient:
        if self._client is None:
            self._client = GcpClient()
        return self._client

    def _scope_projects(self, scope: SignalScope) -> list[str]:
        explicit = list(
            dict.fromkeys(
                p
                for p in (scope.project, *scope.catalog_projects)
                if isinstance(p, str) and p
            )
        )
        ordered = list(explicit)
        if self._context is not None:
            for row in self._context.deployed_rows():
                proj = _opt_str(row.get("project"))
                if proj and proj not in ordered:
                    ordered.append(proj)
        if explicit:
            return ordered
        cfg_dir = (
            self._user_config_dir
            if self._user_config_dir is not None
            else user_config_root()
        )
        for proj in read_hub_config(cfg_dir, []).projects:
            if proj and proj not in ordered:
                ordered.append(proj)
        return ordered

    def _probe_scc(self, project: str | None) -> tuple[bool, bool | None]:
        if not project or self._client is None:
            return False, None
        url = f"{SCC_API_BASE}/projects/{project}/sources/-/locations/global/findings"
        try:
            self._client.get_json(
                project,
                url,
                params={"pageSize": 1, "filter": _THREAT_FILTER},
            )
            return True, True
        except GcpHttpError as exc:
            if exc.is_service_disabled:
                return False, None
            if exc.status_code == 403:
                return True, False
            return False, None
        except click.ClickException:
            return False, None

    def _list_threat_findings(
        self, client: GcpClient, project: str
    ) -> list[Mapping[str, Any]]:
        url = f"{SCC_API_BASE}/projects/{project}/sources/-/locations/global/findings"
        items: list[Mapping[str, Any]] = []
        page_token: str | None = None
        for _ in range(_MAX_PAGES):
            params: dict[str, Any] = {"filter": _THREAT_FILTER, "pageSize": 100}
            if page_token:
                params["pageToken"] = page_token
            try:
                payload = client.get_json(project, url, params=params)
            except GcpHttpError as exc:
                if exc.is_service_disabled:
                    raise ProducerError(
                        "needs_setup",
                        f"Security Command Center API is disabled in project {project}.",
                    ) from exc
                if exc.status_code == 403:
                    raise ProducerError(
                        "no_access",
                        f"Missing roles/securitycenter.findingsViewer in project {project}.",
                    ) from exc
                raise ProducerError("unavailable", exc.message) from exc
            except click.ClickException as exc:
                raise ProducerError("unavailable", exc.message) from exc

            if not isinstance(payload, Mapping):
                break
            raw_list = payload.get("listFindingsResults") or payload.get("findings")
            if isinstance(raw_list, list):
                items.extend(entry for entry in raw_list if isinstance(entry, Mapping))
            next_tok = payload.get("nextPageToken")
            if not isinstance(next_tok, str) or not next_tok:
                break
            page_token = next_tok
        return items

    def _deployment_index(self) -> tuple[dict[str, str], dict[str, str | None]]:
        agent_by_key: dict[str, str] = {}
        env_by_key: dict[str, str | None] = {}
        if self._context is None:
            return agent_by_key, env_by_key
        for row in self._context.deployed_rows():
            agent = _opt_str(row.get("agent"))
            project = _opt_str(row.get("project"))
            resource = _opt_str(row.get("where")) or _opt_str(row.get("url"))
            if not (agent and project and resource):
                continue
            if parse_fleet_resource(resource) is None:
                continue
            key = fleet_resource_key(resource, project)
            agent_by_key[key] = agent
            env_by_key[key] = _opt_str(row.get("env"))
        return agent_by_key, env_by_key

    def _finding_to_signal(
        self,
        finding: Mapping[str, Any],
        *,
        resource_doc: Mapping[str, Any] | None,
        project: str,
        agent_by_key: Mapping[str, str],
        env_by_key: Mapping[str, str | None],
        allowed_agents: set[str],
        now_iso: str,
    ) -> SignalRecord | None:
        if str(finding.get("findingClass") or "").upper() != "THREAT":
            return None
        name = _opt_str(finding.get("name"))
        raw_category = _opt_str(finding.get("category"))
        if not name or not raw_category:
            return None

        resource_name = (
            _opt_str(finding.get("resourceName"))
            or (_opt_str(resource_doc.get("name")) if resource_doc else None)
            or ""
        )
        agent, env = _attribute_agent(
            finding,
            resource_name=resource_name,
            project=project,
            agent_by_key=agent_by_key,
            env_by_key=env_by_key,
        )
        if not agent or (allowed_agents and agent not in allowed_agents):
            return None

        sig_state = _STATE_MAP.get(str(finding.get("state") or "").upper())
        if sig_state is None:
            return None
        severity: SignalSeverity = _SEVERITY_MAP.get(
            str(finding.get("severity") or "").upper(), "high"
        )
        cat_slug = _category_slug(raw_category)
        description = _opt_str(finding.get("description"))
        human_cat = raw_category.replace("_", " ").title()
        title = _clean_line(description or f"SCC threat: {human_cat}", limit=140)
        reason = _clean_line(
            description or f"Security Command Center detected {raw_category} on {agent}.",
            limit=500,
        )

        anomaly = finding.get("agentAnomaly")
        confidence = (
            anomaly.get("confidenceScore")
            if isinstance(anomaly, Mapping)
            and isinstance(anomaly.get("confidenceScore"), (int, float))
            else None
        )
        evidence = (
            SignalEvidence(
                metric="confidence_score",
                value=confidence,
                detail=_clean_line(f"category={raw_category}", limit=500),
            )
            if confidence is not None
            else SignalEvidence(
                detail=_clean_line(
                    f"category={raw_category}"
                    + (f"; resource={resource_name}" if resource_name else ""),
                    limit=500,
                )
            )
        )

        external_uri = _opt_str(finding.get("externalUri"))
        console_url = (
            external_uri
            if external_uri and external_uri.startswith("https://")
            else (
                "https://console.cloud.google.com/security/command-center/findingsv2"
                + (f"?project={project}" if project else "")
            )
        )
        first_seen = (
            _opt_str(finding.get("createTime"))
            or _opt_str(finding.get("eventTime"))
            or now_iso
        )
        last_seen = _opt_str(finding.get("eventTime")) or first_seen

        return SignalRecord(
            id=signal_id("scc", name),
            agent=agent[:128],
            env=env,
            category="security",
            kind=f"scc.{cat_slug}",
            security_class="threat",
            severity=severity,
            title=title,
            reason=reason,
            evidence=evidence,
            links=SignalLinks(
                fix_route=f"/agents/{agent}/monitoring",
                console_url=console_url,
                docs_url="https://docs.cloud.google.com/security-command-center/docs",
            ),
            source=self.source_id,
            first_seen=first_seen,
            last_seen=last_seen,
            state=sig_state,
            admitted_to_attention=(sig_state == "open"),
        )


def _attribute_agent(
    finding: Mapping[str, Any],
    *,
    resource_name: str,
    project: str,
    agent_by_key: Mapping[str, str],
    env_by_key: Mapping[str, str | None],
) -> tuple[str | None, str | None]:
    match = _FULL_CAI_RESOURCE_RE.match(resource_name)
    if match:
        rel_resource = match.group(1)
        key = fleet_resource_key(rel_resource, project)
        if key in agent_by_key:
            return agent_by_key[key], env_by_key.get(key)
        return rel_resource.rsplit("/", 1)[-1], None

    explicit_agent = _opt_str(finding.get("agent"))
    if explicit_agent:
        return explicit_agent.rsplit("/", 1)[-1], None

    if resource_name:
        return resource_name.rsplit("/", 1)[-1], None
    return None, None


def _unwrap_pubsub_json(event: Mapping[str, object]) -> Mapping[str, Any] | None:
    msg = event.get("message")
    if isinstance(msg, Mapping):
        data = cast("Mapping[str, Any]", msg).get("data")
        if isinstance(data, str):
            try:
                decoded = base64.b64decode(data).decode("utf-8")
                parsed = json.loads(decoded)
                return parsed if isinstance(parsed, Mapping) else None
            except (ValueError, UnicodeDecodeError):
                return None
    return event


def _project_from_finding_name(name: str) -> str:
    parts = name.split("/")
    if len(parts) >= 2 and parts[0] == "projects":
        return parts[1]
    return ""


def _category_slug(raw_category: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", raw_category.lower()).strip("_-")
    if not slug or not slug[0].isalpha():
        return f"finding_{slug}" if slug else "finding"
    return slug[:60]


def _clean_line(text: str, *, limit: int) -> str:
    cleaned = FREE_TEXT_CONTROL_CHARS_RUN.sub(" ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: limit - 3].rstrip()}..."


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
