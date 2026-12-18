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

"""Artifact Analysis CVE (and optional secret) producer for `signals/v1` (#1663)."""

from __future__ import annotations

import base64
import contextvars
import json
import re
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

import click

from google.agents.cli._gcp_client import CLOUD_RUN_API_BASE, GcpClient, GcpHttpError
from google.agents.cli._local_repos import read_hub_config
from google.agents.cli._targets import target_supports
from google.agents.cli._text import FREE_TEXT_CONTROL_CHARS_RUN
from google.agents.cli.deployments._live_status import (
    cloud_run_active_revision,
    fetch_cloud_run_services,
)
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub.contracts import (
    RequirementHow,
    SignalEvidence,
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
    SignalSeverity,
    SignalVulnerability,
    SourceRequirement,
    SourceScope,
)
from google.agents.cli.hub.fleet import looks_like_agent, parse_fleet_resource
from google.agents.cli.hub.governance import (
    GovernanceConfig,
    load_governance_config,
    parse_cve_severity_threshold,
)
from google.agents.cli.hub.signals.artifact_analysis_detail import (
    fetch_artifact_vulnerabilities,
)
from google.agents.cli.hub.signals.context import (
    ProducerContext,
    ProducerError,
    iso,
    signal_id,
)

SOURCE_ID = "artifact_analysis"
CONTAINER_ANALYSIS_API_BASE = "https://containeranalysis.googleapis.com/v1"
SERVICE_USAGE_API_BASE = "https://serviceusage.googleapis.com/v1"
CONTAINER_SCANNING_API = "containerscanning.googleapis.com"
_POLL_WORKERS = 6
_SEVERITY_ORDER: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}
_AR_DIGEST_RE = re.compile(
    r"^(?P<loc>[a-z0-9-]+)-docker\.pkg\.dev/(?P<proj>[^/]+)/(?P<repo>[^/]+)/"
    r"(?P<image>[^@]+)@(?P<digest>sha256:[0-9a-f]+)$"
)


def producers(context: ProducerContext) -> Sequence[SignalProducer]:
    """Return the Artifact Analysis producer; `feed.py` handles disabled status."""
    return (ArtifactAnalysisProducer(context=context),)


class ArtifactAnalysisProducer:
    """Reads Artifact Analysis `occurrences:vulnerabilitySummary` per Cloud Run image."""

    source_id = SOURCE_ID
    label = "Artifact Analysis"
    category: Literal["security"] = "security"
    feeds = ("vulnerable_agents",)
    emits_kinds: frozenset[str] = frozenset()

    def __init__(
        self,
        *,
        client: GcpClient | None = None,
        context: ProducerContext | None = None,
        config: GovernanceConfig | None = None,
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
        self._config = _resolve_config(config, context, self._user_config_dir)
        self._now = now or (
            (lambda: context.now) if context is not None else (lambda: datetime.now(UTC))
        )

    @property
    def emits_classes(self) -> frozenset[str]:
        """Security classes emitted under the resolved governance config."""
        if self._config.artifact_analysis_secrets:
            return frozenset({"vulnerability", "secret"})
        return frozenset({"vulnerability"})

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
        """Declare Container Scanning API and occurrence viewer requirements."""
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
        api_satisfied, iam_satisfied = False, None
        if len(projects) == 1:
            results = [(projects[0], self._probe_requirements(projects[0]))]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(projects))) as pool:
                probe_futures = [
                    pool.submit(
                        lambda ctx, proj: ctx.run(self._probe_requirements, proj),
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
                api_satisfied, iam_satisfied = True, cand_iam
                project = candidate
                break
            if cand_api:
                api_satisfied = True
                if first_api_project is None:
                    first_api_project = candidate
                    iam_satisfied = cand_iam
        else:
            if first_api_project is not None:
                project = first_api_project
        proj_flag = f" --project={project}" if project else ""
        proj_query = f"?project={project}" if project else ""
        reqs: list[SourceRequirement] = [
            SourceRequirement(
                kind="api",
                id=CONTAINER_SCANNING_API,
                label="Enable Container Scanning API",
                satisfied=api_satisfied,
                who="project_admin",
                self_serve=False,
                cost_note=(
                    "$0.26 per initial scan of each image digest; reading vulnerability "
                    "summaries has no charge."
                ),
                how=RequirementHow(
                    command=f"gcloud services enable {CONTAINER_SCANNING_API}{proj_flag}",
                    console_url=(
                        f"https://console.cloud.google.com/apis/library/"
                        f"{CONTAINER_SCANNING_API}{proj_query}"
                    ),
                    docs_url=(
                        "https://cloud.google.com/artifact-analysis/docs/"
                        "container-scanning-overview"
                    ),
                ),
            )
        ]
        if iam_satisfied is False:
            reqs.append(
                SourceRequirement(
                    kind="iam_role",
                    id="roles/containeranalysis.occurrences.viewer",
                    label="Grant Container Analysis Occurrences Viewer role",
                    satisfied=False,
                    who="project_admin",
                    self_serve=False,
                    how=RequirementHow(
                        console_url=(
                            f"https://console.cloud.google.com/iam-admin/iam{proj_query}"
                        ),
                        docs_url=(
                            "https://cloud.google.com/artifact-analysis/docs/access-control"
                        ),
                    ),
                )
            )
        return tuple(reqs)

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        """Poll `occurrences:vulnerabilitySummary` for Cloud Run revision image digests."""
        client = self._get_client()
        targets = self._discover_cloud_run_targets(client, scope)
        if not targets:
            return ()

        now_iso = iso(self._now())

        def resolve_one(
            target: Mapping[str, Any],
        ) -> tuple[Mapping[str, Any], str | None, str | None]:
            svc_doc = target.get("service_doc")
            digest, created = self._active_revision_digest(
                client,
                project=target["project"],
                region=target["region"],
                service=target["service"],
                service_doc=svc_doc if isinstance(svc_doc, Mapping) else None,
            )
            return target, digest, created

        if len(targets) == 1:
            resolved = [resolve_one(targets[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(_POLL_WORKERS, len(targets))) as pool:
                futures = [
                    pool.submit(
                        lambda ctx, tgt: ctx.run(resolve_one, tgt),
                        contextvars.copy_context(),
                        t,
                    )
                    for t in targets
                ]
                resolved = [f.result() for f in futures]

        unique_targets: list[tuple[Mapping[str, Any], str, str | None]] = []
        seen_digests: set[str] = set()
        for target, digest, created in resolved:
            if not digest or digest in seen_digests:
                continue
            seen_digests.add(digest)
            unique_targets.append((target, digest, created))

        if not unique_targets:
            return ()

        def poll_one(
            item: tuple[Mapping[str, Any], str, str | None],
        ) -> list[SignalRecord]:
            target, digest, created = item
            out: list[SignalRecord] = []
            aa_project, aa_region, console_url = _artifact_coordinates(
                digest,
                fallback_project=target["project"],
                fallback_region=target["region"],
            )
            summary = self._fetch_vulnerability_summary(
                client, project=aa_project, region=aa_region, digest=digest
            )
            sig = self._summary_to_signal(
                summary=summary,
                agent=target["agent"],
                env=target["env"],
                digest=digest,
                console_url=console_url,
                first_seen=created or now_iso,
                last_seen=now_iso,
            )
            if sig is not None:
                out.append(sig)
            if self._config.artifact_analysis_secrets:
                out.extend(
                    self._fetch_secret_signals(
                        client,
                        aa_project=aa_project,
                        aa_region=aa_region,
                        digest=digest,
                        agent=target["agent"],
                        env=target["env"],
                        console_url=console_url,
                        now_iso=now_iso,
                    )
                )
            return out

        if len(unique_targets) == 1:
            return tuple(poll_one(unique_targets[0]))

        with ThreadPoolExecutor(
            max_workers=min(_POLL_WORKERS, len(unique_targets))
        ) as pool:
            poll_futures = [
                pool.submit(
                    lambda ctx, it: ctx.run(poll_one, it),
                    contextvars.copy_context(),
                    item,
                )
                for item in unique_targets
            ]
            signals: list[SignalRecord] = []
            for fut in poll_futures:
                signals.extend(fut.result())
        return tuple(signals)

    def ingest(self, event: Mapping[str, object]) -> Sequence[SignalRecord]:
        """Parse a Container Analysis Pub/Sub occurrence event into signals."""
        occ = _unwrap_pubsub_json(event)
        if occ is None:
            return ()
        kind = occ.get("kind")
        resource_uri = occ.get("resourceUri")
        if not isinstance(resource_uri, str) or not resource_uri:
            return ()
        digest = resource_uri.removeprefix("https://")
        agent = _agent_from_digest(digest)
        _, _, console_url = _artifact_coordinates(
            digest, fallback_project="", fallback_region=""
        )
        now_iso = iso(self._now())

        if kind == "SECRET":
            if not self._config.artifact_analysis_secrets:
                return ()
            secret_sig = _secret_occurrence_to_signal(
                occ,
                agent=agent,
                env=None,
                digest=digest,
                console_url=console_url,
                now_iso=now_iso,
            )
            return (secret_sig,) if secret_sig is not None else ()

        if kind != "VULNERABILITY":
            return ()
        vuln = occ.get("vulnerability")
        if not isinstance(vuln, Mapping):
            return ()
        eff_sev = str(vuln.get("effectiveSeverity") or "").lower()
        if eff_sev not in _SEVERITY_ORDER:
            return ()
        fixable = bool(vuln.get("fixAvailable"))
        if self._config.cve_fixable_only and not fixable:
            return ()
        if _SEVERITY_ORDER[eff_sev] < _SEVERITY_ORDER[self._config.cve_min_severity]:
            return ()
        summary = {
            "counts": [
                {
                    "severity": eff_sev.upper(),
                    "fixableCount": 1 if fixable else 0,
                    "totalCount": 1,
                }
            ]
        }
        sig = self._summary_to_signal(
            summary=summary,
            agent=agent,
            env=None,
            digest=digest,
            console_url=console_url,
            first_seen=_opt_str(occ.get("createTime")) or now_iso,
            last_seen=_opt_str(occ.get("updateTime")) or now_iso,
        )
        return (sig,) if sig is not None else ()

    def detail(self, sig_id: str) -> tuple[SignalVulnerability, ...]:
        """Fetch individual CVE occurrences on demand for one `aa:<digest>` signal."""
        if not sig_id.startswith("aa:"):
            return ()
        digest = sig_id.removeprefix("aa:").strip()
        if not digest:
            return ()
        aa_project, aa_region, _ = _artifact_coordinates(
            digest, fallback_project="", fallback_region=""
        )
        if not aa_project:
            return ()
        return fetch_artifact_vulnerabilities(
            self._get_client(),
            api_base=CONTAINER_ANALYSIS_API_BASE,
            project=aa_project,
            region=aa_region,
            digest=digest,
            min_severity=self._config.cve_min_severity,
            fixable_only=self._config.cve_fixable_only,
        )

    def _get_client(self) -> GcpClient:
        if self._client is None:
            self._client = GcpClient()
        return self._client

    def _probe_requirements(self, project: str | None) -> tuple[bool, bool | None]:
        if not project or self._client is None:
            return False, None
        su_url = (
            f"{SERVICE_USAGE_API_BASE}/projects/{project}/services/"
            f"{CONTAINER_SCANNING_API}"
        )
        try:
            doc = self._client.get_json(project, su_url)
            state = doc.get("state") if isinstance(doc, Mapping) else None
            return state == "ENABLED", True
        except GcpHttpError as exc:
            if exc.is_service_disabled:
                return False, None
            if exc.status_code != 403:
                return False, None
        except click.ClickException:
            return False, None

        probe_url = f"{CONTAINER_ANALYSIS_API_BASE}/projects/{project}/occurrences"
        try:
            self._client.get_json(project, probe_url, params={"pageSize": 1})
            return True, True
        except GcpHttpError as exc:
            if exc.is_service_disabled:
                return False, None
            if exc.status_code == 403:
                return True, False
            return False, None
        except click.ClickException:
            return False, None

    def _discover_cloud_run_targets(
        self, client: GcpClient, scope: SignalScope
    ) -> list[dict[str, Any]]:
        targets: list[dict[str, Any]] = []
        seen_resources: set[str] = set()
        allowed_agents = set(scope.agents)

        if self._context is not None:
            for row in self._context.deployed_rows():
                if not target_supports(row.get("target"), "artifact_analysis"):
                    continue
                agent = _opt_str(row.get("agent"))
                if not agent or (allowed_agents and agent not in allowed_agents):
                    continue
                resource = _opt_str(row.get("where")) or _opt_str(row.get("url"))
                project = _opt_str(row.get("project"))
                parsed = parse_fleet_resource(resource or "")
                if parsed is None or not project:
                    continue
                _, region, _, service = parsed
                key = f"{project}:{region}:{service}"
                if key in seen_resources:
                    continue
                seen_resources.add(key)
                targets.append(
                    {
                        "agent": agent,
                        "env": _opt_str(row.get("env")),
                        "project": project,
                        "region": region,
                        "service": service,
                    }
                )
            return targets

        projects = _scope_projects(scope, self._user_config_dir)
        for project in projects:
            notes: list[str] = []
            services, outcome = fetch_cloud_run_services(client, project, None, notes)
            if outcome == "forbidden":
                raise ProducerError(
                    "no_access",
                    notes[0] if notes else f"Cannot list Cloud Run in {project}.",
                )
            for svc in services:
                name = _opt_str(svc.get("name"))
                parsed = parse_fleet_resource(name or "")
                if parsed is None:
                    continue
                _, region, _, short = parsed
                labels = svc.get("labels")
                if not looks_like_agent({"target": "cloud_run", "labels": labels}):
                    continue
                if allowed_agents and short not in allowed_agents:
                    continue
                key = f"{project}:{region}:{short}"
                if key in seen_resources:
                    continue
                seen_resources.add(key)
                targets.append(
                    {
                        "agent": short,
                        "env": None,
                        "project": project,
                        "region": region,
                        "service": short,
                        "service_doc": svc,
                    }
                )
        return targets

    def _active_revision_digest(
        self,
        client: GcpClient,
        *,
        project: str,
        region: str,
        service: str,
        service_doc: Mapping[str, Any] | None = None,
    ) -> tuple[str | None, str | None]:
        svc_resource = f"projects/{project}/locations/{region}/services/{service}"
        svc: Any = service_doc
        if svc is None:
            try:
                svc = client.get_json(project, f"{CLOUD_RUN_API_BASE}/{svc_resource}")
            except GcpHttpError as exc:
                if exc.status_code == 404:
                    return None, None
                if exc.status_code == 403:
                    raise ProducerError(
                        "no_access",
                        f"Cannot read Cloud Run service {svc_resource} (grant roles/run.viewer).",
                    ) from exc
                raise ProducerError("unavailable", exc.message) from exc
            except click.ClickException as exc:
                raise ProducerError("unavailable", exc.message) from exc

        if not isinstance(svc, Mapping):
            return None, None
        rev_short = cloud_run_active_revision(svc)
        if not rev_short:
            return None, None
        rev_url = f"{CLOUD_RUN_API_BASE}/{svc_resource}/revisions/{rev_short}"
        try:
            rev = client.get_json(project, rev_url)
        except GcpHttpError as exc:
            if exc.status_code == 404:
                return None, None
            if exc.status_code == 403:
                raise ProducerError(
                    "no_access",
                    f"Cannot read Cloud Run revision {rev_short} (grant roles/run.viewer).",
                ) from exc
            raise ProducerError("unavailable", exc.message) from exc
        except click.ClickException as exc:
            raise ProducerError("unavailable", exc.message) from exc

        if not isinstance(rev, Mapping):
            return None, None
        return _extract_image_digest(rev), _opt_str(rev.get("createTime"))

    def _fetch_vulnerability_summary(
        self,
        client: GcpClient,
        *,
        project: str,
        region: str,
        digest: str,
    ) -> Mapping[str, Any]:
        loc_part = f"locations/{region}/" if region else ""
        url = (
            f"{CONTAINER_ANALYSIS_API_BASE}/projects/{project}/{loc_part}"
            "occurrences:vulnerabilitySummary"
        )
        try:
            payload = client.get_json(
                project,
                url,
                params={"filter": f'resourceUrl="https://{digest}"'},
            )
        except GcpHttpError as exc:
            if exc.is_service_disabled:
                raise ProducerError(
                    "needs_setup",
                    f"Artifact Analysis / Container Scanning API is disabled in {project}.",
                ) from exc
            if exc.status_code == 403:
                raise ProducerError(
                    "no_access",
                    f"Missing roles/containeranalysis.occurrences.viewer in {project}.",
                ) from exc
            if exc.status_code == 404:
                return {}
            raise ProducerError("unavailable", exc.message) from exc
        except click.ClickException as exc:
            raise ProducerError("unavailable", exc.message) from exc
        return payload if isinstance(payload, Mapping) else {}

    def _fetch_secret_signals(
        self,
        client: GcpClient,
        *,
        aa_project: str,
        aa_region: str,
        digest: str,
        agent: str,
        env: str | None,
        console_url: str,
        now_iso: str,
    ) -> list[SignalRecord]:
        loc_part = f"locations/{aa_region}/" if aa_region else ""
        url = f"{CONTAINER_ANALYSIS_API_BASE}/projects/{aa_project}/{loc_part}occurrences"
        try:
            payload = client.get_json(
                aa_project,
                url,
                params={"filter": f'resourceUrl="https://{digest}" AND kind="SECRET"'},
            )
        except (GcpHttpError, click.ClickException):
            return []
        occurrences = payload.get("occurrences") if isinstance(payload, Mapping) else None
        if not isinstance(occurrences, list):
            return []
        out: list[SignalRecord] = []
        for occ in occurrences:
            if isinstance(occ, Mapping):
                sig = _secret_occurrence_to_signal(
                    occ,
                    agent=agent,
                    env=env,
                    digest=digest,
                    console_url=console_url,
                    now_iso=now_iso,
                )
                if sig is not None:
                    out.append(sig)
        return out

    def _summary_to_signal(
        self,
        *,
        summary: Mapping[str, Any],
        agent: str,
        env: str | None,
        digest: str,
        console_url: str,
        first_seen: str,
        last_seen: str,
    ) -> SignalRecord | None:
        raw_counts = summary.get("counts")
        if not isinstance(raw_counts, list):
            return None

        fixable_by_sev: dict[str, int] = {}
        total_by_sev: dict[str, int] = {}
        for item in raw_counts:
            if not isinstance(item, Mapping):
                continue
            sev = str(item.get("severity") or "").lower()
            if sev not in _SEVERITY_ORDER:
                continue
            fixable = _parse_int(item.get("fixableCount"))
            total = _parse_int(item.get("totalCount"))
            fixable_by_sev[sev] = fixable_by_sev.get(sev, 0) + fixable
            total_by_sev[sev] = total_by_sev.get(sev, 0) + total

        min_rank = _SEVERITY_ORDER[self._config.cve_min_severity]
        ordered_sevs: tuple[SignalSeverity, ...] = ("critical", "high", "medium", "low")
        qualifying_sevs: list[SignalSeverity] = [
            sev for sev in ordered_sevs if _SEVERITY_ORDER[sev] >= min_rank
        ]
        counts_map = fixable_by_sev if self._config.cve_fixable_only else total_by_sev
        qualifying_parts = [
            f"{counts_map[sev]} {sev}"
            for sev in qualifying_sevs
            if counts_map.get(sev, 0) > 0
        ]
        qualifying_total = sum(counts_map.get(sev, 0) for sev in qualifying_sevs)
        if qualifying_total <= 0:
            return None

        highest_sev: SignalSeverity = next(
            sev for sev in qualifying_sevs if counts_map.get(sev, 0) > 0
        )
        fix_word = "fixable " if self._config.cve_fixable_only else ""
        title = _clean_line(
            f"{', '.join(qualifying_parts)} {fix_word}CVEs",
            limit=140,
        )
        reason = _clean_line(
            f"Container image for {agent} has {qualifying_total} {fix_word}"
            f"vulnerabilities at or above {self._config.cve_min_severity}.",
            limit=500,
        )
        detail_bits = [
            f"{sev}={fixable_by_sev.get(sev, 0)}/{total_by_sev.get(sev, 0)}"
            for sev in ("critical", "high", "medium", "low")
            if total_by_sev.get(sev, 0) > 0 or fixable_by_sev.get(sev, 0) > 0
        ]
        short_digest = digest.rsplit("@", 1)[-1][:19]
        detail = _clean_line(
            f"{', '.join(detail_bits)}; digest={short_digest}",
            limit=500,
        )
        return SignalRecord(
            id=signal_id("aa", digest),
            agent=agent[:128],
            env=env,
            category="security",
            kind="artifact-analysis.cve",
            security_class="vulnerability",
            severity=highest_sev,
            title=title,
            reason=reason,
            evidence=SignalEvidence(
                metric="fixable_cves" if self._config.cve_fixable_only else "cves",
                value=qualifying_total,
                threshold=self._config.cve_min_severity,
                detail=detail,
            ),
            links=SignalLinks(
                fix_route=f"/agents/{agent}/deployments",
                console_url=console_url,
                docs_url=(
                    "https://cloud.google.com/artifact-analysis/docs/"
                    "container-scanning-overview"
                ),
            ),
            source=self.source_id,
            first_seen=first_seen,
            last_seen=last_seen,
            state="open",
            admitted_to_attention=False,
        )


def _resolve_config(
    config: GovernanceConfig | None,
    context: ProducerContext | None,
    user_config_dir: Path | None,
) -> GovernanceConfig:
    base = (
        config
        if config is not None
        else load_governance_config(user_config_dir=user_config_dir)
    )
    if context is None:
        return base
    settings = context.settings(SOURCE_ID)
    if not settings:
        return base
    min_sev = settings.get("cve_min_severity")
    fixable = settings.get("cve_fixable_only")
    secrets = settings.get("secrets")
    return GovernanceConfig(
        approved_models=base.approved_models,
        model_policy_configured=base.model_policy_configured,
        cve_min_severity=parse_cve_severity_threshold(
            min_sev, default=base.cve_min_severity
        ),
        cve_fixable_only=fixable if isinstance(fixable, bool) else base.cve_fixable_only,
        artifact_analysis_secrets=(
            secrets if isinstance(secrets, bool) else base.artifact_analysis_secrets
        ),
    )


def _scope_projects(scope: SignalScope, user_config_dir: Path | None) -> list[str]:
    ordered = list(
        dict.fromkeys(
            p
            for p in (scope.project, *scope.catalog_projects)
            if isinstance(p, str) and p
        )
    )
    if ordered:
        return ordered
    cfg_dir = user_config_dir if user_config_dir is not None else user_config_root()
    return list(read_hub_config(cfg_dir, []).projects)


def _extract_image_digest(rev: Mapping[str, Any]) -> str | None:
    top = _opt_str(rev.get("imageDigest"))
    if top:
        return top.removeprefix("https://")
    status = rev.get("status")
    if isinstance(status, Mapping):
        nested = _opt_str(status.get("imageDigest"))
        if nested:
            return nested.removeprefix("https://")
    containers = rev.get("containers")
    if isinstance(containers, list) and containers and isinstance(containers[0], Mapping):
        image = _opt_str(containers[0].get("image"))
        if image and "@sha256:" in image:
            return image.removeprefix("https://")
    return None


def _artifact_coordinates(
    digest: str, *, fallback_project: str, fallback_region: str
) -> tuple[str, str, str]:
    match = _AR_DIGEST_RE.match(digest)
    if match:
        loc = match.group("loc")
        proj = match.group("proj")
        repo = match.group("repo")
        image = urllib.parse.quote(match.group("image"), safe="")
        sha = match.group("digest")
        url = (
            f"https://console.cloud.google.com/artifacts/docker/"
            f"{proj}/{loc}/{repo}/{image}/{sha}?project={proj}"
        )
        return proj, loc, url
    proj_q = f"?project={fallback_project}" if fallback_project else ""
    return (
        fallback_project,
        fallback_region,
        f"https://console.cloud.google.com/artifacts{proj_q}",
    )


def _agent_from_digest(digest: str) -> str:
    match = _AR_DIGEST_RE.match(digest)
    if match:
        return match.group("image").rsplit("/", 1)[-1][:128]
    return "unknown-agent"


def _secret_occurrence_to_signal(
    occ: Mapping[str, Any],
    *,
    agent: str,
    env: str | None,
    digest: str,
    console_url: str,
    now_iso: str,
) -> SignalRecord | None:
    secret = occ.get("secret")
    if not isinstance(secret, Mapping):
        return None
    kind_name = _opt_str(secret.get("kind")) or "SECRET"
    locs = secret.get("locations")
    path = ""
    if isinstance(locs, list) and locs and isinstance(locs[0], Mapping):
        file_loc = locs[0].get("fileLocation")
        if isinstance(file_loc, Mapping):
            path = _opt_str(file_loc.get("filePath")) or ""
    note_name = _opt_str(occ.get("noteName")) or "secret"
    created = _opt_str(occ.get("createTime")) or now_iso
    updated = _opt_str(occ.get("updateTime")) or created
    return SignalRecord(
        id=signal_id("aa", digest, "secret", note_name, path),
        agent=agent[:128],
        env=env,
        category="security",
        kind="artifact-analysis.secret",
        security_class="secret",
        severity="high",
        title=_clean_line(f"Plaintext secret detected ({kind_name})", limit=140),
        reason=_clean_line(
            f"Artifact Analysis detected {kind_name} in {path or 'container image'}.",
            limit=500,
        ),
        evidence=SignalEvidence(
            metric="secrets",
            value=1,
            detail=_clean_line(f"kind={kind_name}; path={path or 'unknown'}", limit=500),
        ),
        links=SignalLinks(
            fix_route=f"/agents/{agent}/deployments",
            console_url=console_url,
        ),
        source=SOURCE_ID,
        first_seen=created,
        last_seen=updated,
        state="open",
        admitted_to_attention=False,
    )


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


def _parse_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def _clean_line(text: str, *, limit: int) -> str:
    cleaned = FREE_TEXT_CONTROL_CHARS_RUN.sub(" ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: limit - 3].rstrip()}..."


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
