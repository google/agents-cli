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

"""`agents-cli deployments list`."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._defaults import DEFAULT_REGION
from google.agents.cli._json_output import json_error_boundary
from google.agents.cli._local_repos import (
    LocalRepo,
    LocalWorkspace,
    scan_local_workspace,
)
from google.agents.cli._output import Console, emit
from google.agents.cli._remote import (
    REGION_PATTERN,
    build_agent_runtime_passthrough_url,
)
from google.agents.cli._targets import target_supports
from google.agents.cli.deployments._gcp import (
    HTTP_POOL_SIZE,
    CatalogRecord,
    GcpClient,
    configured_catalog_projects,
    list_catalog_records,
    parse_resource_coordinates,
    resource_key,
)
from google.agents.cli.deployments._live_status import (
    AGENT_SPEC_KEYS,
    MISSING_AGENT_RUNTIME_QUERY_HINT,
    LiveResourceStatus,
    agent_runtime_live_status,
    check_reasoning_engine_query_permission,
    cloud_run_live_status,
    fetch_cloud_run_services,
    fetch_reasoning_engines,
    fetch_runtime_revisions,
    opt_str,
    probe_single_resource,
    reconcile_deploy_state,
)

DEPLOYMENTS_LIST_SCHEMA = "deployments-list/v1"
# Enough to overlap the per-engine calls without flooding the API.
_MAX_WORKERS = HTTP_POOL_SIZE
_LABEL_AGENT_KEYS = ("adk-app", "agent", "agents-cli-agent", "app")


LiveFetcher = Callable[
    [GcpClient, str, str | None, Sequence[str], list[str]], list[dict[str, Any]]
]
# `list_catalog_records`, or a reader that shares one read with another caller.
CatalogReader = Callable[..., list[CatalogRecord]]


def fetch_live_deployments(
    client: GcpClient,
    project: str,
    region: str | None,
    ar_regions: Sequence[str],
    notes: list[str],
) -> list[dict[str, Any]]:
    """The live Cloud Run services and Agent Runtime engines as unmatched rows.

    Every row is `unlisted`, with no agent, env or local path: `_match_row`
    fills those in from the catalog and local repos, so this read does not
    depend on the folder it runs in.
    """
    rows = [
        row
        for svc in _fetch_cloud_run_services(client, project, region, notes)
        if (row := _cloud_run_row(project, svc)) is not None
    ]
    # The per-engine probes are independent calls, so they run in parallel.
    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        engine_lists = pool.map(
            lambda reg: [
                (reg, e) for e in _fetch_reasoning_engines(client, project, reg, notes)
            ],
            ar_regions,
        )
        pairs = [pair for engines in engine_lists for pair in engines]
        built = pool.map(
            lambda pair: _agent_runtime_row(client, project, pair[0], pair[1]),
            pairs,
        )
        rows += [row for row in built if row is not None]
    return rows


def list_project_deployments(
    client: GcpClient,
    *,
    project: str,
    region: str | None = None,
    agent_filter: str | None = None,
    catalog_project: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    workspace: LocalWorkspace | None = None,
    fetch_live: LiveFetcher = fetch_live_deployments,
    read_catalog: CatalogReader = list_catalog_records,
) -> dict[str, Any]:
    """List live deployments in `project` matched to catalog and local repos."""
    notes: list[str] = []
    if workspace is None:
        workspace = scan_local_workspace(cwd, user_config_dir)
        notes.extend(workspace.config_notes)
    repos = workspace.repos
    homes = configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        target_project=project,
        hub_config=workspace.config,
    )
    catalog_records = read_catalog(client, homes, notes, agent_filter=agent_filter)

    catalog_by_key: dict[str, CatalogRecord] = {}
    project_catalog_records: list[CatalogRecord] = []
    for rec in catalog_records:
        if not target_supports(rec.target, "live_status"):
            continue
        _, rec_proj, _, _, _ = parse_resource_coordinates(
            rec.resource, fallback_project=project, fallback_target=rec.target
        )
        key = resource_key(rec.target, rec.resource)
        # Match records belonging to `project` or carrying a numeric project id
        # in the resource path when catalog lives in `project` or `catalog_project`.
        if rec_proj == project or rec_proj.isdigit():
            catalog_by_key[key] = rec
            project_catalog_records.append(rec)

    repos_by_key: dict[str, LocalRepo] = {}
    repos_by_service: dict[str, LocalRepo] = {}
    repos_by_agent: dict[str, LocalRepo] = {}
    for repo in repos:
        repos_by_agent[repo.agent] = repo
        repos_by_service[repo.service_name] = repo
        if repo.metadata_resource:
            eff_target = repo.metadata_target or repo.deployment_target or "cloud_run"
            repos_by_key[resource_key(eff_target, repo.metadata_resource)] = repo
        elif repo.metadata_service and (repo.metadata_project in (None, project)):
            reg = repo.metadata_region or repo.region or region or DEFAULT_REGION
            synthetic = (
                f"projects/{project}/locations/{reg}/services/{repo.metadata_service}"
            )
            repos_by_key[resource_key("cloud_run", synthetic)] = repo

    seen_keys: set[str] = set()
    rows: list[dict[str, Any]] = []

    # 1. Live Cloud Run services and Agent Runtime engines, then matched to the
    # catalog and local repos. The live read is separate so a caller can cache it.
    ar_regions = _candidate_agent_runtime_regions(
        region=region,
        repos=repos,
        catalog_records=project_catalog_records,
    )
    for raw in fetch_live(client, project, region, ar_regions, notes):
        row = _match_row(
            raw,
            catalog_by_key=catalog_by_key,
            repos_by_key=repos_by_key,
            repos_by_service=repos_by_service,
            repos_by_agent=repos_by_agent,
        )
        seen_keys.add(resource_key(row["target"], row["resource"]))
        rows.append(row)

    # 2. Catalog records whose live resource was not returned by list calls.
    for rec in project_catalog_records:
        key = resource_key(rec.target, rec.resource)
        if key in seen_keys:
            continue
        t_kind, _, r_reg, full_res, short = parse_resource_coordinates(
            rec.resource,
            fallback_project=project,
            fallback_region=region,
            fallback_target=rec.target,
        )
        if region and r_reg != region:
            continue
        missing_row = _probe_unlisted_catalog_record(
            client,
            project=project,
            region=r_reg,
            target=t_kind,
            resource=full_res,
            short_name=short,
            rec=rec,
            repos_by_agent=repos_by_agent,
        )
        seen_keys.add(key)
        rows.append(missing_row)

    if agent_filter:
        rows = [r for r in rows if r.get("agent") == agent_filter]

    rows.sort(
        key=lambda r: (
            0 if r.get("agent") else 1,
            str(r.get("agent") or ""),
            str(r.get("target") or ""),
            str(r.get("region") or ""),
            str(r.get("resource") or ""),
        )
    )

    return {
        "schema": DEPLOYMENTS_LIST_SCHEMA,
        "project": project,
        "region": region,
        "agent_filter": agent_filter,
        "deployments": rows,
        "notes": notes,
    }


def _fetch_cloud_run_services(
    client: GcpClient,
    project: str,
    region: str | None,
    notes: list[str],
) -> list[Mapping[str, Any]]:
    services, _ = fetch_cloud_run_services(client, project, region, notes)
    return services


def _cloud_run_row(project: str, svc: Mapping[str, Any]) -> dict[str, Any] | None:
    status = cloud_run_live_status(project, svc)
    if status is None:
        return None
    short = status.resource.rsplit("/", 1)[-1]
    labels = dict(status.labels)
    row: dict[str, Any] = {
        "id": _deployment_id(project, status.region, "cloud_run", status.resource),
        "agent": None,
        "env": None,
        "target": "cloud_run",
        "project": project,
        "region": status.region,
        "resource": status.resource,
        "display_name": None,
        "service_url": status.url,
        "console_url": status.console_url,
        "create_time": status.create_time,
        "update_time": status.update_time,
        "state": "unlisted",
        "live_state": status.state,
        "you_can": ["view", "chat"] if status.state == "serving" else ["view"],
        "match_source": None,
        "local_path": None,
        "ref": labels.get("commit-sha"),
        "framework": None,
        "labels": labels,
        "onboarding_hint": _hub_add_hint(status.resource, short, project),
    }
    if status.identity:
        row["identity"] = status.identity
    return row


def _match_row(
    raw: Mapping[str, Any],
    *,
    catalog_by_key: Mapping[str, CatalogRecord],
    repos_by_key: Mapping[str, LocalRepo],
    repos_by_service: Mapping[str, LocalRepo],
    repos_by_agent: Mapping[str, LocalRepo],
) -> dict[str, Any]:
    """`raw` joined to its catalog record or local repo, if any, else left `unlisted`."""
    row = dict(raw)
    resource = str(row["resource"])
    key = resource_key(str(row["target"]), resource)
    rec = catalog_by_key.get(key)
    repo = repos_by_key.get(key)
    match_source: str | None = None
    if rec is not None:
        match_source = "catalog"
        if repo is None:
            repo = repos_by_agent.get(rec.agent)
    elif repo is not None:
        match_source = "deployment_metadata"
    else:
        repo = _match_repo_by_label_or_name(
            short_name=resource.rsplit("/", 1)[-1],
            display_name=row["display_name"],
            labels=row["labels"],
            repos_by_service=repos_by_service,
            repos_by_agent=repos_by_agent,
        )
        if repo is not None:
            match_source = "label_or_name"

    row["match_source"] = match_source
    row["agent"] = rec.agent if rec is not None else (repo.agent if repo else None)
    row["env"] = rec.env if rec is not None else None
    if match_source is not None:
        row["state"] = row["live_state"]
        row["onboarding_hint"] = None
    row["local_path"] = repo.display_path if repo is not None else None
    if rec is not None:
        row["ref"] = opt_str(rec.raw.get("ref"))
        row["framework"] = opt_str(rec.raw.get("framework"))
        _apply_catalog_deploy_state(
            row,
            rec,
            LiveResourceStatus(
                target=str(row["target"]),
                project=str(row["project"]),
                region=str(row["region"]),
                resource=resource,
                state=str(row["live_state"]),
                update_time=opt_str(row.get("update_time")),
            ),
            serving_state=str(row["live_state"]),
        )
    elif repo is not None:
        row["framework"] = row["framework"] or repo.framework
    return row


def _hub_add_hint(resource: str, name: str, project: str) -> str:
    return (
        f"agents-cli hub add {resource} --agent {name} "
        f"--environment <env> --catalog-project {project}"
    )


# Previous hub/UI fallback region before unification on DEFAULT_REGION ("us-east1").
# Kept as a fallback probe when no region is recorded so `deployments list` still
# discovers Agent Runtime engines created via ACC's old us-central1 fallback.
LEGACY_HUB_REGION = "us-central1"


def _location_from_resource(resource: str | None) -> str | None:
    if not resource:
        return None
    parts = resource.split("/")
    if len(parts) >= 4 and parts[2] == "locations":
        reg = parts[3]
        if re.fullmatch(REGION_PATTERN, reg):
            return reg
    return None


def _candidate_agent_runtime_regions(
    *,
    region: str | None,
    repos: Sequence[LocalRepo],
    catalog_records: Sequence[CatalogRecord],
) -> list[str]:
    if region:
        return [region]
    found: list[str] = []
    has_catalog_region = False
    for rec in catalog_records:
        if rec.target == "agent_runtime":
            reg = _location_from_resource(rec.resource)
            if reg:
                has_catalog_region = True
                if reg not in found:
                    found.append(reg)
    needs_legacy_probe = not repos and not has_catalog_region
    for repo in repos:
        meta_reg = _location_from_resource(repo.metadata_resource) or (
            repo.metadata_region
            if repo.metadata_region and re.fullmatch(REGION_PATTERN, repo.metadata_region)
            else None
        )
        if meta_reg:
            if meta_reg not in found:
                found.append(meta_reg)
            continue
        if (
            repo.config.region_explicit
            and repo.region
            and re.fullmatch(REGION_PATTERN, repo.region)
        ):
            if repo.region not in found:
                found.append(repo.region)
            continue
        # Per-repo fallback: this repo has neither deployment metadata nor an
        # explicit manifest region, so probe both default and legacy hub regions.
        needs_legacy_probe = True
        if (
            repo.region
            and re.fullmatch(REGION_PATTERN, repo.region)
            and repo.region not in found
        ):
            found.append(repo.region)
    if DEFAULT_REGION not in found:
        found.append(DEFAULT_REGION)
    if needs_legacy_probe and LEGACY_HUB_REGION not in found:
        found.append(LEGACY_HUB_REGION)
    return found


def _fetch_reasoning_engines(
    client: GcpClient,
    project: str,
    region: str,
    notes: list[str],
) -> list[Mapping[str, Any]]:
    engines, _ = fetch_reasoning_engines(client, project, region, notes)
    return engines


def _agent_runtime_row(
    client: GcpClient, project: str, region: str, engine: Mapping[str, Any]
) -> dict[str, Any] | None:
    raw_name = engine.get("name")
    if not isinstance(raw_name, str) or "/reasoningEngines/" not in raw_name:
        return None
    engine_id = raw_name.rsplit("/", 1)[-1]
    raw_spec = engine.get("spec")
    spec = raw_spec if isinstance(raw_spec, Mapping) else {}
    has_code_spec = any(bool(spec.get(k)) for k in AGENT_SPEC_KEYS)

    # Probe runtimeRevisions on v1beta1.
    revisions = fetch_runtime_revisions(client, project, region, raw_name) or []
    if not revisions and not has_code_spec:
        # Bare Memory Bank / Sandbox host with 0 runtimeRevisions.
        return None

    status = agent_runtime_live_status(project, region, engine, revisions=revisions)
    if status is None:
        return None
    can_query = check_reasoning_engine_query_permission(client, project, region, raw_name)

    you_can = ["view"]
    missing_role_hint: str | None = None
    if status.state == "serving":
        if can_query:
            you_can.append("chat")
        else:
            missing_role_hint = MISSING_AGENT_RUNTIME_QUERY_HINT

    row: dict[str, Any] = {
        "id": _deployment_id(project, region, "agent_runtime", raw_name),
        "agent": None,
        "env": None,
        "target": "agent_runtime",
        "project": project,
        "region": region,
        "resource": raw_name,
        "display_name": status.display_name,
        "service_url": build_agent_runtime_passthrough_url(region, raw_name),
        "console_url": status.console_url,
        "create_time": status.create_time,
        "update_time": status.update_time,
        "state": "unlisted",
        "live_state": status.state,
        "you_can": you_can,
        "match_source": None,
        "local_path": None,
        "ref": None,
        "framework": status.framework,
        "labels": dict(status.labels),
        "onboarding_hint": _hub_add_hint(raw_name, engine_id, project),
    }
    if status.identity:
        row["identity"] = status.identity
    if missing_role_hint:
        row["missing_role_hint"] = missing_role_hint
    return row


def _probe_unlisted_catalog_record(
    client: GcpClient,
    *,
    project: str,
    region: str,
    target: str,
    resource: str,
    short_name: str,
    rec: CatalogRecord,
    repos_by_agent: Mapping[str, LocalRepo],
) -> dict[str, Any]:
    probed = probe_single_resource(
        client,
        target=target,
        project=project,
        region=region,
        resource=resource,
        short_name_str=short_name,
    )
    state = probed.state if probed is not None else "unknown"
    missing_role_hint = probed.missing_role_hint if probed is not None else None

    repo = repos_by_agent.get(rec.agent)
    service_url = (probed.url if probed and probed.url else None) or opt_str(
        rec.raw.get("url")
    )
    if service_url is None and target == "agent_runtime":
        service_url = build_agent_runtime_passthrough_url(region, resource)
    row: dict[str, Any] = {
        "id": _deployment_id(project, region, target, resource),
        "agent": rec.agent,
        "env": rec.env,
        "target": target,
        "project": project,
        "region": region,
        "resource": resource,
        "display_name": (
            (probed.display_name if probed and probed.display_name else short_name)
            if target == "agent_runtime"
            else None
        ),
        "service_url": service_url,
        "console_url": probed.console_url if probed is not None else None,
        "create_time": probed.create_time if probed is not None else None,
        "update_time": (probed.update_time if probed and probed.update_time else None)
        or opt_str(rec.raw.get("written_at")),
        "state": state,
        "live_state": state,
        "you_can": ["view"] if state != "no access" else [],
        "match_source": "catalog",
        "local_path": repo.display_path if repo is not None else None,
        "ref": opt_str(rec.raw.get("ref")),
        "framework": opt_str(rec.raw.get("framework")),
        "labels": dict(probed.labels) if probed is not None else {},
        "onboarding_hint": None,
    }
    if missing_role_hint:
        row["missing_role_hint"] = missing_role_hint
    _apply_catalog_deploy_state(row, rec, probed, serving_state=state)
    return row


def _apply_catalog_deploy_state(
    row: dict[str, Any],
    rec: CatalogRecord,
    live: LiveResourceStatus | None,
    *,
    serving_state: str,
) -> None:
    deploy_state = opt_str(rec.raw.get("deploy_state"))
    deploy_started_at = opt_str(rec.raw.get("deploy_started_at"))
    deploy_error = opt_str(rec.raw.get("deploy_error"))
    if deploy_state:
        row["deploy_state"] = deploy_state
    if deploy_started_at:
        row["deploy_started_at"] = deploy_started_at
    if deploy_error:
        row["deploy_error"] = deploy_error
    reconciled = reconcile_deploy_state(
        target=str(row["target"]),
        deploy_state=deploy_state,
        deploy_started_at=deploy_started_at,
        deploy_error=deploy_error,
        live=live,
        serving_state=serving_state,
    )
    if reconciled is None:
        return
    row["state"] = reconciled.state
    row["you_can"] = list(reconciled.you_can)
    if reconciled.attention:
        row["attention"] = reconciled.attention
    if reconciled.last_deploy_status:
        row["last_deploy_status"] = reconciled.last_deploy_status
    if reconciled.deploy_state_override:
        row["deploy_state"] = reconciled.deploy_state_override
    if deploy_state == "deploying" and deploy_started_at and not row.get("update_time"):
        row["update_time"] = deploy_started_at


def _match_repo_by_label_or_name(
    *,
    short_name: str,
    display_name: str | None,
    labels: Mapping[str, str],
    repos_by_service: Mapping[str, LocalRepo],
    repos_by_agent: Mapping[str, LocalRepo],
) -> LocalRepo | None:
    for key in _LABEL_AGENT_KEYS:
        val = labels.get(key)
        if val:
            if val in repos_by_agent:
                return repos_by_agent[val]
            if val in repos_by_service:
                return repos_by_service[val]
    for candidate in (display_name, short_name):
        if candidate:
            if candidate in repos_by_agent:
                return repos_by_agent[candidate]
            if candidate in repos_by_service:
                return repos_by_service[candidate]
    return None


def _deployment_id(project: str, region: str, target: str, resource: str) -> str:
    raw = f"{project}/{region}/{target}/{resource}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@click.command("list")
@directory_option(help="Project directory (defaults to current directory).")
@click.option("--project", required=True, help="GCP project ID to inspect.")
@click.option("--region", default=None, help="Optional GCP region filter.")
@click.option("--agent", "agent_filter", default=None, help="Filter by agent name.")
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project hosting gs://<home>-agents-cli.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_list(
    *,
    directory: Path | None,
    project: str,
    region: str | None,
    agent_filter: str | None,
    catalog_project: str | None,
    as_json: bool,
) -> None:
    """List Agent Runtime and Cloud Run deployments in a GCP project."""
    client = GcpClient()
    doc = json_error_boundary(
        as_json,
        lambda: list_project_deployments(
            client,
            project=project,
            region=region,
            agent_filter=agent_filter,
            catalog_project=catalog_project,
            cwd=directory.resolve() if directory is not None else None,
        ),
    )
    if as_json:
        emit(doc)
        return

    console = Console()
    deployments = doc["deployments"]
    if not deployments:
        console.print(f"No deployments found in project {project}.")
    else:
        for item in deployments:
            label = item.get("agent") or item.get("display_name") or item["resource"]
            env_part = f" ({item['env']})" if item.get("env") else ""
            console.print(
                f"{label}{env_part}: {item['target']} [{item['state']}] "
                f"{item['region']} {item['resource']}",
                markup=False,
            )
            if service_url := item.get("service_url"):
                console.print(f"  URL: {service_url}", markup=False)
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)
