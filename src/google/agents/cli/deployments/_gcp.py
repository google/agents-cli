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

"""Deployment resolver and GCP resource coordinate helpers."""

from __future__ import annotations

import datetime
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from google.agents.cli._defaults import DEFAULT_REGION
from google.agents.cli._gcp_client import (
    BIGQUERY_API_BASE,
    CLOUD_RUN_API_BASE,
    CLOUD_TRACE_API_BASE,
    HTTP_POOL_SIZE,
    LOGGING_API_BASE,
    STORAGE_API_BASE,
    GcpClient,
    GcpHttpError,
    HttpTransport,
    catalog_bucket_name,
    list_gcs_objects,
    read_gcs_bytes,
    read_gcs_json,
)
from google.agents.cli._json_output import CommandError, ErrorCode
from google.agents.cli._local_repos import (
    HubConfig,
    LocalRepo,
    read_hub_config,
    scan_local_workspace,
)
from google.agents.cli._remote import CLOUD_RUN_SERVICE_PATTERN, REGION_PATTERN
from google.agents.cli._targets import get_target_spec, target_supports
from google.agents.cli._trajectory_source import (
    InvalidTrajectorySourceError,
    parse_trajectory_source,
)
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub import marker
from google.agents.cli.hub.local_store import (
    LocalRecordStore,
    is_team_host,
    local_registry_dir,
)
from google.agents.cli.hub.record_check import is_extension_target, record_protocols
from google.agents.cli.hub.records import (
    CatalogRecord,
    list_catalog_records,
    read_catalog_record,
    read_legacy_record,
    read_registry_record,
)

__all__ = [
    "BIGQUERY_API_BASE",
    "CLOUD_RUN_API_BASE",
    "CLOUD_TRACE_API_BASE",
    "HTTP_POOL_SIZE",
    "LOGGING_API_BASE",
    "STORAGE_API_BASE",
    "CatalogRecord",
    "ExtensionDeployment",
    "GcpClient",
    "GcpHttpError",
    "HttpTransport",
    "NotDeployedError",
    "ResolvedDeployment",
    "UnresolvedAgentError",
    "catalog_bucket_name",
    "configured_catalog_projects",
    "extension_target_error",
    "format_rfc3339_utc",
    "list_catalog_records",
    "list_gcs_objects",
    "parse_resource_coordinates",
    "parse_rfc3339_utc",
    "parse_time_window",
    "read_catalog_record",
    "read_gcs_bytes",
    "read_gcs_json",
    "read_legacy_record",
    "read_registry_record",
    "record_protocols",
    "require_core_deployment",
    "resolve_bigquery_billing_project",
    "resolve_deployment",
    "resource_key",
]

_CLOUD_RUN_RESOURCE_RE = re.compile(
    rf"^projects/([^/]+)/locations/({REGION_PATTERN})/services/({CLOUD_RUN_SERVICE_PATTERN})\Z"
)
_REASONING_ENGINE_RESOURCE_RE = re.compile(
    rf"^projects/([^/]+)/locations/({REGION_PATTERN})/reasoningEngines/([^/]+)$"
)


DEPLOYMENT_NOT_FOUND_CODE = "deployment_not_found"


class NotDeployedError(CommandError):
    """The agent is known but has no deployment for this environment."""

    def __init__(self, agent: str, env: str | None, searched: Sequence[str]) -> None:
        self.agent = agent
        self.env = env
        env_part = f" ({env})" if env else ""
        self.note = f"No deployment found for {agent}{env_part}"
        if searched:
            self.note += f"; searched: {', '.join(searched)}"
        super().__init__(DEPLOYMENT_NOT_FOUND_CODE, self.note)


class UnresolvedAgentError(CommandError):
    """No flag, catalog record or local repo names this agent."""

    def __init__(self, message: str) -> None:
        super().__init__(DEPLOYMENT_NOT_FOUND_CODE, message)


_UNRESOLVED_MESSAGE = (
    "Could not resolve deployment target. Pass --resource and --project, "
    "or --agent and --environment with --catalog-project."
)


@dataclass(frozen=True)
class ResolvedDeployment:
    """Target coordinates resolved from flags, catalog, or local metadata."""

    agent: str
    env: str
    target: str
    project: str
    region: str
    resource: str
    service_name: str
    trajectories: str | None = None
    ref: str | None = None
    url: str | None = None
    # What the deployment serves (`adk`, `a2a`), from its record or manifest.
    protocols: tuple[str, ...] = ()
    # The ADK app name (the agent directory), when a local checkout says.
    app_name: str | None = None
    # True when resolved from a local registry record (`user_config_root()/registry/`):
    # contributes only `trajectories` (no chat, logs, revisions, or metrics).
    from_local_record: bool = False

    def __post_init__(self) -> None:
        # The region becomes part of a regional API host, so it must not carry a
        # host, path or fragment.
        if not re.fullmatch(REGION_PATTERN, self.region):
            raise click.ClickException(
                f"Invalid region '{self.region}' for {self.agent} ({self.env}): "
                "use lowercase letters, digits and dashes, for example us-central1."
            )


@dataclass(frozen=True)
class ExtensionDeployment:
    """Catalog record owned by an extension rather than core."""

    agent: str
    env: str
    target: str
    fleet: str | None
    home_project: str | None
    raw: Mapping[str, Any]


def extension_target_error(resolved: ExtensionDeployment) -> UnresolvedAgentError:
    """Error explaining that an extension target's record is not served by core."""
    return UnresolvedAgentError(
        f"{resolved.agent} ({resolved.env}) runs on extension target "
        f"{resolved.target!r}, which is not served by core; ask its extension."
    )


def require_core_deployment(
    resolved: ResolvedDeployment | ExtensionDeployment,
) -> ResolvedDeployment:
    """Return `resolved` when core serves it; raise `UnresolvedAgentError` for an extension target."""
    if isinstance(resolved, ExtensionDeployment):
        raise extension_target_error(resolved)
    return resolved


def configured_catalog_projects(
    *,
    explicit_catalog_project: str | None = None,
    target_project: str | None = None,
    user_config_dir: Path | None = None,
    notes: list[str] | None = None,
    hub_config: HubConfig | None = None,
) -> list[str]:
    """Return ordered catalog home projects to consult."""
    if hub_config is None:
        config_dir = user_config_dir or user_config_root()
        sink = notes if notes is not None else []
        hub_config = read_hub_config(config_dir, sink)
    ordered: list[str] = []
    for candidate in (explicit_catalog_project, *hub_config.projects, target_project):
        if candidate and candidate not in ordered:
            ordered.append(candidate)
    return ordered


def resolve_bigquery_billing_project(
    *,
    explicit_billing_project: str | None,
    env_project: str,
    user_config_dir: Path | None = None,
) -> str:
    """Resolve the project billed for BigQuery jobs.

    Precedence: `--billing-project`, `ACC_BQ_BILLING_PROJECT`, `hub.yaml`
    `billing_project`, then the environment's own GCP project.
    """
    if explicit_billing_project:
        return explicit_billing_project
    from_env = os.environ.get("ACC_BQ_BILLING_PROJECT", "").strip()
    if from_env:
        return from_env
    config_dir = user_config_dir or user_config_root()
    from_cfg = read_hub_config(config_dir, []).billing_project
    if from_cfg:
        return from_cfg
    return env_project


def parse_resource_coordinates(
    resource: str,
    *,
    fallback_project: str | None = None,
    fallback_region: str | None = None,
    fallback_target: str | None = None,
) -> tuple[str, str, str, str, str]:
    """Return `(target, project, region, full_resource, short_name)`."""
    m_run = _CLOUD_RUN_RESOURCE_RE.match(resource)
    if m_run:
        proj, reg, svc = m_run.groups()
        return (
            "cloud_run",
            fallback_project or proj,
            reg,
            f"projects/{fallback_project or proj}/locations/{reg}/services/{svc}",
            svc,
        )
    m_re = _REASONING_ENGINE_RESOURCE_RE.match(resource)
    if m_re:
        proj, reg, engine_id = m_re.groups()
        # Keep the resource's own project segment if it uses a project number,
        # while returning `fallback_project` when provided as the billing/API project.
        return (
            "agent_runtime",
            fallback_project or proj,
            reg,
            resource,
            engine_id,
        )

    if not fallback_project:
        raise click.ClickException(
            f"Cannot infer GCP project from resource '{resource}'. Pass --project."
        )
    region = fallback_region or DEFAULT_REGION
    target = fallback_target or "cloud_run"
    short = resource.rsplit("/", 1)[-1]
    spec = get_target_spec(target)
    if spec is not None and spec.resource_collection:
        full = f"projects/{fallback_project}/locations/{region}/{spec.resource_collection}/{short}"
    else:
        full = resource
    return target, fallback_project, region, full, short


def resource_key(target: str, resource: str) -> str:
    """Project-number-insensitive key for matching live resources to records."""
    m_run = _CLOUD_RUN_RESOURCE_RE.match(resource)
    if m_run:
        _, reg, svc = m_run.groups()
        return f"cloud_run:{reg}:{svc}"
    m_re = _REASONING_ENGINE_RESOURCE_RE.match(resource)
    if m_re:
        _, reg, engine_id = m_re.groups()
        return f"agent_runtime:{reg}:{engine_id}"
    return f"{target}:{resource}"


def resolve_deployment(
    client: GcpClient,
    *,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    notes: list[str] | None = None,
    allow_local_without_env: bool = False,
) -> ResolvedDeployment | ExtensionDeployment:
    """Resolve deployment coordinates from explicit flags, catalog, or local repo."""
    sink = notes if notes is not None else []
    searched: list[str] = []
    known_in_catalog = False
    config_notes_added = False
    registry_notes: list[str] = []

    # 1. Catalog lookup when agent + env are provided (skipped when explicit --resource + --project
    # already provide GCP coordinates without --catalog-project).
    if agent and env:
        # Fast path: reuse deployment coordinates already learned by `agents_listing` (zero GCS GETs).
        if project is None and region is None and target is None:
            from google.agents.cli.hub.fleet_snapshot import current_fleet_snapshot

            active_snap = current_fleet_snapshot()
            if active_snap is not None:
                cached = active_snap.peek_deployment(
                    agent, env, catalog_project=catalog_project, resource=resource
                )
                if cached is not None:
                    return cached
        if not (resource and project and catalog_project is None):
            homes = configured_catalog_projects(
                explicit_catalog_project=catalog_project,
                target_project=project,
                user_config_dir=user_config_dir,
                notes=sink,
            )
            config_notes_added = True
            if resource:
                matched = _find_matching_catalog_record(
                    client,
                    homes=homes,
                    agent=agent,
                    env=env,
                    resource=resource,
                    target=target,
                    project=project,
                    registry_notes=registry_notes,
                    sink=sink,
                    user_config_dir=user_config_dir,
                )
                if matched is not None:
                    matched_home, matched_rec, is_local = matched
                    return (
                        _resolved_from_local_record(matched_rec, project, homes)
                        if is_local
                        else _resolved_from_record(
                            matched_rec, matched_home, project, region
                        )
                    )
            else:
                # Every home's registry record before any home's older record, so a
                # legacy record in one home never hides a newer agent in the next.
                reg_matches: list[tuple[str, CatalogRecord]] = []
                for home in homes:
                    rec = _catalog_read(read_registry_record, client, home, agent, env)
                    if rec is not None and _usable_registry_record(
                        client, rec, home, sink, registry_notes
                    ):
                        reg_matches.append((home, rec))
                if reg_matches:
                    for home in homes:
                        for sib in _list_sibling_registry_records(
                            client, home, agent, env
                        ):
                            if _usable_registry_record(
                                client, sib, home, sink, registry_notes
                            ):
                                reg_matches.append((home, sib))
                    return _resolve_matched_records(
                        reg_matches,
                        homes=homes,
                        agent=agent,
                        env=env,
                        project=project,
                        region=region,
                        target=target,
                    )
                for home in homes:
                    rec = _catalog_read(read_legacy_record, client, home, agent, env)
                    if rec is None:
                        home_has_agent = _catalog_has_agent(client, home, agent, env)
                        if home_has_agent is not None:
                            searched.append(home)
                            known_in_catalog = known_in_catalog or home_has_agent
                        continue
                    # `none` records live under `registry/` only and require a marked Service
                    # (#775); never serve trajectories from an unmarked `agents/` copy.
                    if rec.target == "none":
                        continue
                    return _resolved_from_record(rec, home, project, region)
                orphan_matches: list[tuple[str, CatalogRecord]] = []
                for home in homes:
                    for sib in _list_sibling_registry_records(client, home, agent, env):
                        if _usable_registry_record(
                            client, sib, home, sink, registry_notes
                        ):
                            orphan_matches.append((home, sib))
                if orphan_matches:
                    return _resolve_matched_records(
                        orphan_matches,
                        homes=homes,
                        agent=agent,
                        env=env,
                        project=project,
                        region=region,
                        target=target,
                    )
                if not is_team_host():
                    local_matches = [
                        ("", local_rec)
                        for local_rec in LocalRecordStore(
                            local_registry_dir(user_config_dir)
                        ).list_for(agent, env)
                    ]
                    if local_matches:
                        return _resolve_matched_records(
                            local_matches,
                            homes=homes,
                            agent=agent,
                            env=env,
                            project=project,
                            region=region,
                            target=target,
                            is_local=True,
                        )

    # 2. Explicit --resource flag.
    if resource:
        if target is not None and target_supports(target, "url_resource"):
            if not project:
                raise click.ClickException("--project is required with --resource.")
            return ResolvedDeployment(
                agent=agent or resource.rsplit("/", 1)[-1],
                env=env or "default",
                target=target,
                project=project,
                region=region or "global",
                resource=resource,
                service_name=resource.rsplit("/", 1)[-1],
            )
        t_kind, r_proj, r_reg, full_res, short = parse_resource_coordinates(
            resource,
            fallback_project=project,
            fallback_region=region,
            fallback_target=target,
        )
        return ResolvedDeployment(
            agent=agent or short,
            env=env or "default",
            target=t_kind,
            project=r_proj,
            region=r_reg,
            resource=full_res,
            service_name=short,
        )

    # 3. Local repo + deployment_metadata.json fallback.
    workspace = scan_local_workspace(cwd, user_config_dir)
    if not config_notes_added:
        sink.extend(workspace.config_notes)
    matched_repo: LocalRepo | None = None
    if agent:
        matched_repo = workspace.find(agent)
    elif workspace.repos:
        matched_repo = workspace.repos[0]

    if matched_repo is not None:
        eff_target = (
            target or matched_repo.metadata_target or matched_repo.deployment_target
        )
        eff_proj = project or matched_repo.metadata_project
        eff_reg = (
            region
            or matched_repo.metadata_region
            or matched_repo.region
            or DEFAULT_REGION
        )
        if matched_repo.metadata_resource:
            t_kind, r_proj, r_reg, full_res, short = parse_resource_coordinates(
                matched_repo.metadata_resource,
                fallback_project=eff_proj,
                fallback_region=eff_reg,
                fallback_target=eff_target,
            )
            return ResolvedDeployment(
                agent=matched_repo.agent,
                env=env or "default",
                target=t_kind,
                project=r_proj,
                region=r_reg,
                resource=full_res,
                service_name=short,
                protocols=matched_repo.protocols,
                app_name=matched_repo.app_name,
            )
        if eff_proj and eff_target == "cloud_run":
            svc = matched_repo.metadata_service or matched_repo.service_name
            full = f"projects/{eff_proj}/locations/{eff_reg}/services/{svc}"
            return ResolvedDeployment(
                agent=matched_repo.agent,
                env=env or "default",
                target="cloud_run",
                project=eff_proj,
                region=eff_reg,
                resource=full,
                service_name=svc,
                protocols=matched_repo.protocols,
                app_name=matched_repo.app_name,
            )

    if project and agent and (target or "cloud_run") == "cloud_run":
        svc = agent
        eff_reg = region or DEFAULT_REGION
        return ResolvedDeployment(
            agent=agent,
            env=env or "default",
            target="cloud_run",
            project=project,
            region=eff_reg,
            resource=f"projects/{project}/locations/{eff_reg}/services/{svc}",
            service_name=svc,
        )

    # Scaffolded here but never deployed: no metadata and no flags to go on.
    if (
        agent
        and (env or allow_local_without_env)
        and matched_repo is not None
        and not (project or target)
        and not any(
            (
                matched_repo.metadata_resource,
                matched_repo.metadata_project,
                matched_repo.metadata_region,
                matched_repo.metadata_service,
                matched_repo.metadata_target,
            )
        )
    ):
        raise NotDeployedError(agent, env, searched)

    if agent and env:
        if known_in_catalog:
            raise NotDeployedError(agent, env, searched)
        if searched:
            msg = (
                f"No agent '{agent}' found in catalog project(s) {', '.join(searched)}. "
                "Check the name, or pass --catalog-project for the right project."
            )
            if registry_notes:
                msg = f"{msg} {' '.join(registry_notes)}"
            raise UnresolvedAgentError(msg)
    if registry_notes:
        raise UnresolvedAgentError(f"{_UNRESOLVED_MESSAGE} {' '.join(registry_notes)}")
    raise UnresolvedAgentError(_UNRESOLVED_MESSAGE)


def _none_record_is_marked(
    client: GcpClient,
    rec: CatalogRecord,
    home: str,
    notes: list[str],
) -> bool:
    """Whether a `none` registry record is pointed to by its marked registry Service."""
    # Lazy import: `hub.registry` -> `hub.fleet` -> `deployments._live_status` -> `_gcp`.
    from google.agents.cli.hub import registry
    from google.agents.cli.hub.records import record_metadata

    path = marker.record_path(
        home,
        rec.agent,
        rec.env,
        deployment_id=_opt_str(rec.raw.get("deployment_id")),
    )
    verified = registry.marked_records(
        client,
        {home: {path.name: record_metadata(rec.raw)}},
        [home],
        notes,
    )
    return path.name in verified.get(home, {})


def _usable_registry_record(
    client: GcpClient,
    rec: CatalogRecord,
    home: str,
    sink: list[str],
    registry_notes: list[str],
) -> bool:
    if rec.target == "none" and not _none_record_is_marked(
        client, rec, home, registry_notes
    ):
        sink.extend(n for n in registry_notes if n not in sink)
        return False
    return True


def _record_region(rec: CatalogRecord) -> str | None:
    explicit = _opt_str(rec.raw.get("region"))
    if explicit:
        return explicit
    try:
        return parse_resource_coordinates(
            rec.resource,
            fallback_project=rec.home_project or "p",
            fallback_target=rec.target,
        )[2]
    except click.ClickException:
        return None


def _resource_matches_record(
    rec: CatalogRecord, wanted: str, explicit_target: str | None
) -> bool:
    if rec.resource == wanted:
        return True
    if resource_key(rec.target, rec.resource) == resource_key(
        explicit_target or rec.target, wanted
    ):
        return True
    return "/" not in wanted and rec.resource.rsplit("/", 1)[-1] == wanted


def _list_sibling_registry_records(
    client: GcpClient,
    home: str,
    agent: str,
    env: str,
) -> list[CatalogRecord]:
    prefix = f"{marker.RECORD_PREFIX}{agent}~{env}~"
    try:
        objects = list_gcs_objects(
            client,
            billing_project=home,
            bucket=catalog_bucket_name(home),
            prefix=prefix,
        )
    except GcpHttpError as exc:
        if exc.status_code == 404:
            return []
        if exc.status_code == 403:
            raise CommandError(
                ErrorCode.FORBIDDEN,
                f"Access denied reading catalog in project '{home}' "
                "(grant roles/storage.objectViewer).",
            ) from exc
        raise click.ClickException(exc.message) from exc
    out: list[CatalogRecord] = []
    for obj in objects:
        name = obj.get("name")
        if not isinstance(name, str) or not name.endswith(".json"):
            continue
        parsed = marker.parse_entry_name(name)
        if parsed is None or parsed[0] != agent or parsed[1] != env or not parsed[2]:
            continue
        rec = _catalog_read(
            read_registry_record, client, home, agent, env, deployment_id=parsed[2]
        )
        if rec is not None:
            out.append(rec)
    return out


def _infer_target_for_resource(resource: str, explicit_target: str | None) -> str:
    if explicit_target:
        return explicit_target
    if _CLOUD_RUN_RESOURCE_RE.match(resource):
        return "cloud_run"
    if _REASONING_ENGINE_RESOURCE_RE.match(resource):
        return "agent_runtime"
    return "other"


def _find_matching_catalog_record(
    client: GcpClient,
    *,
    homes: Sequence[str],
    agent: str,
    env: str,
    resource: str,
    target: str | None,
    project: str | None,
    registry_notes: list[str],
    sink: list[str],
    user_config_dir: Path | None,
) -> tuple[str, CatalogRecord, bool] | None:
    eff_target = _infer_target_for_resource(resource, target)
    dep_id = marker.deployment_id_for_resource(
        eff_target, resource, project=project or ""
    )
    # Try direct GETs first so canonical multi-deployment lookups perform zero list sweeps.
    for home in homes:
        for candidate_id in (dep_id, None):
            rec = _catalog_read(
                read_registry_record,
                client,
                home,
                agent,
                env,
                deployment_id=candidate_id,
            )
            if (
                rec is not None
                and _resource_matches_record(rec, resource, target)
                and _usable_registry_record(client, rec, home, sink, registry_notes)
            ):
                return home, rec, False
    for home in homes:
        rec = _catalog_read(read_legacy_record, client, home, agent, env)
        if (
            rec is not None
            and rec.target != "none"
            and _resource_matches_record(rec, resource, target)
        ):
            return home, rec, False
    for home in homes:
        for rec in _list_sibling_registry_records(client, home, agent, env):
            if _resource_matches_record(
                rec, resource, target
            ) and _usable_registry_record(client, rec, home, sink, registry_notes):
                return home, rec, False
    if not is_team_host():
        for local_rec in LocalRecordStore(local_registry_dir(user_config_dir)).list_for(
            agent, env
        ):
            if _resource_matches_record(local_rec, resource, target):
                return "", local_rec, True
    return None


def _resolve_matched_records(
    matches: Sequence[tuple[str, CatalogRecord]],
    *,
    homes: Sequence[str],
    agent: str,
    env: str,
    project: str | None,
    region: str | None,
    target: str | None,
    is_local: bool = False,
) -> ResolvedDeployment | ExtensionDeployment:
    candidates = list(matches)
    if len(candidates) > 1 and target:
        by_target = [m for m in candidates if m[1].target == target]
        if by_target:
            candidates = by_target
    if len(candidates) > 1 and region:
        by_region = [m for m in candidates if _record_region(m[1]) == region]
        if by_region:
            candidates = by_region
    if len(candidates) > 1:
        options = ", ".join(m[1].resource for m in candidates)
        raise click.ClickException(
            f"Multiple deployments exist for {agent} ({env}): {options}. "
            "Pass --resource to select one."
        )
    home, rec = candidates[0]
    if is_local:
        return _resolved_from_local_record(rec, project, homes)
    return _resolved_from_record(rec, home, project, region)


def _catalog_read(
    read: Callable[..., CatalogRecord | None],
    client: GcpClient,
    home: str,
    agent: str,
    env: str,
    **kwargs: Any,
) -> CatalogRecord | None:
    try:
        return read(client, home_project=home, agent=agent, env=env, **kwargs)
    except GcpHttpError as exc:
        if exc.status_code == 403:
            raise CommandError(
                ErrorCode.FORBIDDEN,
                f"Access denied reading catalog in project '{home}' "
                "(grant roles/storage.objectViewer).",
            ) from exc
        raise click.ClickException(exc.message) from exc


def _project_from_bq(trajectories: str | None) -> str | None:
    if not trajectories:
        return None
    try:
        parsed = parse_trajectory_source(trajectories)
    except InvalidTrajectorySourceError:
        return None
    return parsed.project if parsed.kind == "bq" else None


def _resolved_from_local_record(
    rec: CatalogRecord, project: str | None, homes: Sequence[str]
) -> ResolvedDeployment:
    """Resolve a local record for trajectories only (no chat, logs, revisions, or metrics)."""
    trajectories = _opt_str(rec.raw.get("trajectories"))
    eff_project = (
        project
        or _opt_str(rec.raw.get("project"))
        or _project_from_bq(trajectories)
        or (homes[0] if homes else "")
    )
    return ResolvedDeployment(
        agent=rec.agent,
        env=rec.env,
        target=rec.target,
        project=eff_project,
        region="global",
        resource=rec.resource,
        service_name=rec.resource.rsplit("/", 1)[-1],
        trajectories=trajectories,
        ref=_opt_str(rec.raw.get("ref")),
        url=None,
        protocols=(),
        from_local_record=True,
    )


def _resolved_from_record(
    rec: CatalogRecord, home: str, project: str | None, region: str | None
) -> ResolvedDeployment | ExtensionDeployment:
    if is_extension_target(rec.target):
        # Its record's fields (trajectories, resource) are the extension's to read,
        # so its traces go to its owner's hook, never to core's readers.
        return ExtensionDeployment(
            agent=rec.agent,
            env=rec.env,
            target=rec.target,
            fleet=_opt_str(rec.raw.get("fleet")),
            home_project=rec.home_project or home,
            raw=rec.raw,
        )
    if rec.target == "none":
        trajectories = remote_trajectories(rec.raw)
        if not trajectories:
            raise click.ClickException(
                f"Agent '{rec.agent}' ({rec.env}) has no endpoint and no trajectories "
                "configured in its catalog record."
            )
        return ResolvedDeployment(
            agent=rec.agent,
            env=rec.env,
            target="none",
            project=project or home,
            region="global",
            resource=rec.resource,
            service_name=rec.resource.rsplit("/", 1)[-1],
            trajectories=trajectories,
            ref=_opt_str(rec.raw.get("ref")),
            url=None,
            protocols=(),
        )
    if target_supports(rec.target, "url_resource"):
        return ResolvedDeployment(
            agent=rec.agent,
            env=rec.env,
            target=rec.target,
            project=project or home,
            region=region or "global",
            resource=rec.resource,
            service_name=rec.resource.rsplit("/", 1)[-1],
            trajectories=remote_trajectories(rec.raw),
            ref=_opt_str(rec.raw.get("ref")),
            url=_opt_str(rec.raw.get("url")),
            protocols=record_protocols(rec.raw),
        )
    t_kind, r_proj, r_reg, full_res, short = parse_resource_coordinates(
        rec.resource,
        fallback_project=project,
        fallback_region=region,
        fallback_target=rec.target,
    )
    return ResolvedDeployment(
        agent=rec.agent,
        env=rec.env,
        target=t_kind,
        project=r_proj,
        region=r_reg,
        resource=full_res,
        service_name=short,
        trajectories=remote_trajectories(rec.raw),
        ref=_opt_str(rec.raw.get("ref")),
        url=_opt_str(rec.raw.get("url")),
        protocols=record_protocols(rec.raw),
    )


def resolved_from_record_metadata(
    home: str,
    raw: Mapping[str, Any],
    *,
    project_ids: Mapping[str, str] | None = None,
) -> ResolvedDeployment | ExtensionDeployment | None:
    """Build a core `ResolvedDeployment` from `registry/` listing metadata (zero GCS GETs)."""
    agent = _opt_str(raw.get("agent"))
    env = _opt_str(raw.get("env"))
    target = _opt_str(raw.get("target"))
    resource = _opt_str(raw.get("resource"))
    if not (agent and env and target and resource):
        return None
    # Extension records carry extra fields only in the JSON body; leave them on the slow path.
    if is_extension_target(target):
        return None
    if target == "none" and not remote_trajectories(raw):
        return None
    normalized = dict(raw)
    # GCS custom metadata stores protocols comma-separated; normalize to list for `record_protocols`.
    if isinstance(normalized.get("protocols"), str):
        normalized["protocols"] = [
            p.strip() for p in normalized["protocols"].split(",") if p.strip()
        ]
    # Match `resolve_deployment` (`project=None`): `none` and URL-resource targets fall back to `home`.
    explicit_project: str | None = None
    if target != "none" and not target_supports(target, "url_resource"):
        raw_project = _opt_str(raw.get("project"))
        if raw_project and raw_project.isdigit() and project_ids:
            raw_project = project_ids.get(raw_project, raw_project)
        explicit_project = raw_project
    rec = CatalogRecord(
        home_project=home,
        agent=agent,
        env=env,
        target=target,
        resource=resource,
        raw=normalized,
    )
    try:
        resolved = _resolved_from_record(rec, home, explicit_project, None)
    except (click.ClickException, ValueError):
        return None
    if isinstance(resolved, ResolvedDeployment) and resolved.project.isdigit():
        if project_ids and resolved.project in project_ids:
            mapped = project_ids[resolved.project]
            resolved = ResolvedDeployment(
                agent=resolved.agent,
                env=resolved.env,
                target=resolved.target,
                project=mapped,
                region=resolved.region,
                resource=resolved.resource,
                service_name=resolved.service_name,
                trajectories=resolved.trajectories,
                ref=resolved.ref,
                url=resolved.url,
                protocols=resolved.protocols,
            )
    return resolved


def _catalog_has_agent(client: GcpClient, home: str, agent: str, env: str) -> bool | None:
    """Whether the catalog holds other records for `agent`; None if no catalog bucket."""
    prefix = f"agents/{agent}/"
    try:
        objects = list_gcs_objects(
            client,
            billing_project=home,
            bucket=catalog_bucket_name(home),
            prefix=prefix,
        )
    except GcpHttpError as exc:
        if exc.status_code == 404:
            return None
        if exc.status_code == 403:
            raise CommandError(
                ErrorCode.FORBIDDEN,
                f"Access denied reading catalog in project '{home}' "
                "(grant roles/storage.objectViewer).",
            ) from exc
        raise click.ClickException(exc.message) from exc
    names = [o.get("name") for o in objects if isinstance(o.get("name"), str)]
    if f"{prefix}{env}.json" in names:
        raise click.ClickException(
            f"The catalog record for {agent} ({env}) in project '{home}' is malformed: "
            "expected an acc-record/v1 JSON with agent, env, target and resource."
        )
    return bool(names)


def remote_trajectories(raw: Mapping[str, Any]) -> str | None:
    """A remote record's trajectories; a `file://` one names someone's disk, so it is never read."""
    value = _opt_str(raw.get("trajectories"))
    return None if value and value.startswith("file://") else value


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def parse_rfc3339_utc(value: str, *, flag: str) -> datetime.datetime:
    """Parse an RFC-3339 timestamp into aware UTC; raise `UsageError` when invalid."""
    text = value.strip()
    if not text:
        raise click.UsageError(
            f"{flag} '{value}' is not a time: use RFC 3339, "
            "for example 2026-11-02T12:00:00Z."
        )
    try:
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise click.UsageError(
            f"{flag} '{value}' is not a time: use RFC 3339, "
            "for example 2026-11-02T12:00:00Z."
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return parsed.astimezone(datetime.UTC)


def parse_time_window(
    since: str | None, until: str | None
) -> tuple[datetime.datetime | None, datetime.datetime | None]:
    """Validate optional `(since, until)` bounds and ensure `since <= until`."""
    start = parse_rfc3339_utc(since, flag="--since") if since else None
    end = parse_rfc3339_utc(until, flag="--until") if until else None
    if start is not None and end is not None and start > end:
        raise click.UsageError("--since must be earlier than or equal to --until.")
    return start, end


def format_rfc3339_utc(dt: datetime.datetime) -> str:
    """Format an aware datetime in canonical UTC RFC-3339 form."""
    return dt.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")
