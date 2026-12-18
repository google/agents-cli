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

"""Put the deployed agent in ACC after a successful deploy.

The ACC marker goes in its Agent Registry entry first (the engine's
description, or a Service registered for Cloud Run), then the record goes to
`registry/<agent>~<env>.json`. A failed write only warns: a deploy that worked
stays a success, and projects that deploy without catalog access keep working.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click

from google.agents.cli import __version__
from google.agents.cli._auto_start import _resolve_agent_dir
from google.agents.cli._local_repos import (
    remember_home_projects,
    scan_local_workspace,
)
from google.agents.cli._project import (
    MANIFEST_RELPATH,
    ProjectConfig,
    manifest_relpath_for_project,
)
from google.agents.cli._text import FREE_TEXT_CONTROL_CHARS_RUN
from google.agents.cli.deploy._operation import read_remote_agent_runtime_id
from google.agents.cli.deploy.cloud_run import cloud_run_app_url, cloud_run_resource
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub import records
from google.agents.cli.hub.membership import put
from google.agents.cli.hub.record_check import is_name
from google.agents.cli.hub.records import (
    CatalogStore,
    framework_version,
    git_repo_and_ref,
    resolve_record_env,
    resolve_record_target,
    run_url,
)
from google.agents.cli.hub.tiers import (
    TIERS,
    declared_tier,
    env_order,
    tier_for_env,
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ERROR_PREFIX_RE = re.compile(r"^(?:❌\s*|Error:\s*)+", re.IGNORECASE)


def sanitize_deploy_error(text: str, *, max_len: int = 240) -> str:
    """Normalize a deploy failure message to one plain line fitting `acc-record-v1`."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text or "")
    cleaned = FREE_TEXT_CONTROL_CHARS_RUN.sub(" ", cleaned)
    cleaned = re.sub(r" {2,}", " ", cleaned).strip()
    cleaned = _ERROR_PREFIX_RE.sub("", cleaned).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 3].rstrip()}..."


def _resolve_workspace_agent(
    folder: Path, user_config_dir: Path | None = None
) -> str | None:
    resolved = folder.resolve()
    try:
        ws = scan_local_workspace(resolved, user_config_dir or user_config_root())
    except Exception:
        ws = None
    if ws is not None:
        for repo in ws.repos:
            if repo.repo_folder.resolve() == resolved or repo.root.resolve() == resolved:
                if repo.agent and is_name(repo.agent):
                    return repo.agent
    _repo, agent = _resolve_agent_dir(resolved)
    if agent and is_name(agent):
        return agent
    return None


def resolve_record_agent_name(
    cfg: ProjectConfig,
    service_name: str,
    *,
    agent_flag: str | None = None,
    root: Path | None = None,
    user_config_dir: Path | None = None,
) -> str:
    """Resolve the logical ACC agent name for a deploy's catalog record.

    Precedence: explicit `--agent`, manifest `project_name`, local workspace/ADK
    agent discovery (preserving underscores and nested names regardless of
    `--service-name`), then `service_name`.
    """
    if agent_flag and is_name(agent_flag):
        return agent_flag
    if cfg.project_name:
        return cfg.project_name
    local_name = _resolve_workspace_agent(
        root or Path.cwd(), user_config_dir=user_config_dir
    )
    if local_name:
        return local_name
    return service_name


def require_env_tier(
    *,
    cfg: ProjectConfig,
    project: str,
    env_flag: str | None,
    has_manifest: bool = True,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Fail fast when deploying to a custom environment with no declared tier."""
    env = resolve_record_env(
        env_flag=env_flag,
        project=project,
        config=cfg,
        environ=os.environ if environ is None else environ,
    )
    tier, _ = tier_for_env(env, cfg.environments.get(env))
    if tier is None:
        manifest_label = (
            manifest_relpath_for_project(Path.cwd()) if has_manifest else MANIFEST_RELPATH
        )
        if has_manifest:
            raise click.ClickException(
                f"Environment {env!r} has no tier declared. Add "
                f"`create_params.environments.{env}.tier` (one of: "
                f"{', '.join(TIERS)}) in {manifest_label}."
            )
        raise click.ClickException(
            f"Environment {env!r} has no tier declared and this project has no "
            f"{manifest_label}. Use one of {', '.join(TIERS)}, or create "
            f"{manifest_label} with `create_params.environments.{env}.tier`."
        )


@dataclass(frozen=True)
class WrittenRecord:
    """The catalog record a deploy wrote: its environment, URI, id, and resource."""

    env: str
    uri: str
    deployment_id: str | None = None
    resource: str = ""


_UNSET_URL: object = object()


def write_deploy_start(
    *,
    cfg: ProjectConfig,
    project: str,
    region: str,
    service_name: str,
    resource: str,
    env_flag: str | None,
    home_flag: str | None,
    agent_flag: str | None = None,
    operation: str | None = None,
    store: CatalogStore | None = None,
    environ: Mapping[str, str] | None = None,
    trajectories: str | None = None,
    user_config_dir: Path | None = None,
    warnings_out: list[str] | None = None,
    project_number_out: list[str | None] | None = None,
) -> WrittenRecord | None:
    """Register an in-flight deploy in ACC as `deploy_state="deploying"`; warn on failure."""
    if not resource:
        return None
    started_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    deploy_fields: dict[str, Any] = {
        "deploy_state": "deploying",
        "deploy_started_at": started_at,
        "deploy_error": None,
        "deploy_operation": operation,
    }
    try:
        return _put_deploy_record(
            cfg=cfg,
            project=project,
            region=region,
            service_name=service_name,
            resource=resource,
            url=_UNSET_URL,
            env_flag=env_flag,
            home_flag=home_flag,
            agent_flag=agent_flag,
            store=store,
            environ=environ,
            trajectories=trajectories,
            deploy_fields=deploy_fields,
            warn_prefix="Deploying, but could not register start in catalog",
            user_config_dir=user_config_dir,
            warnings_out=warnings_out,
            project_number_out=project_number_out,
        )
    # Catalog registration failure must not block or abort a deployment.
    except Exception as e:
        msg = (
            "Deploying, but could not register start in catalog: "
            f"{getattr(e, 'message', None) or str(e)}"
        )
        logging.warning("%s", msg)
        if warnings_out is not None:
            warnings_out.append(msg)
        return None


def write_deploy_failed(
    *,
    cfg: ProjectConfig,
    project: str,
    region: str,
    service_name: str,
    resource: str,
    error: str,
    env_flag: str | None,
    home_flag: str | None,
    agent_flag: str | None = None,
    store: CatalogStore | None = None,
    environ: Mapping[str, str] | None = None,
    trajectories: str | None = None,
    user_config_dir: Path | None = None,
    warnings_out: list[str] | None = None,
) -> WrittenRecord | None:
    """Record a failed deploy on the catalog record (`deploy_state="failed"`); best effort."""
    if not resource:
        return None
    deploy_fields: dict[str, Any] = {
        "deploy_state": "failed",
        "deploy_error": sanitize_deploy_error(error) or "Deployment failed",
        "deploy_operation": None,
    }
    try:
        return _put_deploy_record(
            cfg=cfg,
            project=project,
            region=region,
            service_name=service_name,
            resource=resource,
            url=None,
            env_flag=env_flag,
            home_flag=home_flag,
            agent_flag=agent_flag,
            store=store,
            environ=environ,
            trajectories=trajectories,
            deploy_fields=deploy_fields,
            warn_prefix="Deploy failed, and could not update the catalog record",
            user_config_dir=user_config_dir,
            warnings_out=warnings_out,
        )
    # Never mask the underlying deploy failure if the catalog update itself fails.
    except Exception as e:
        msg = (
            "Deploy failed, and could not update the catalog record: "
            f"{getattr(e, 'message', None) or str(e)}"
        )
        logging.warning("%s", msg)
        if warnings_out is not None:
            warnings_out.append(msg)
        return None


def write_deploy_record(
    *,
    cfg: ProjectConfig,
    project: str,
    region: str,
    service_name: str,
    env_flag: str | None,
    home_flag: str | None,
    agent_flag: str | None = None,
    resource: str | None = None,
    url: str | None = None,
    store: CatalogStore | None = None,
    environ: Mapping[str, str] | None = None,
    trajectories: str | None = None,
    identity: str | None = None,
    user_config_dir: Path | None = None,
    warnings_out: list[str] | None = None,
) -> WrittenRecord | None:
    """Write the deployed agent's record; warn and return None on failure.

    `trajectories` is where the agent's trajectories live (`bq://project.dataset`), so
    the hub reads the dataset this deploy used, whatever the service is called.
    """
    try:
        return _write_record(
            cfg=cfg,
            project=project,
            region=region,
            service_name=service_name,
            env_flag=env_flag,
            home_flag=home_flag,
            agent_flag=agent_flag,
            resource=resource,
            url=url,
            store=store,
            environ=environ,
            trajectories=trajectories,
            identity=identity,
            user_config_dir=user_config_dir,
            warnings_out=warnings_out,
        )
    # Whatever fails here, including network, auth and bad local files, must leave a good deploy a success.
    except Exception as e:
        msg = f"Deployed, but did not write the catalog record: {getattr(e, 'message', None) or str(e)}"
        logging.warning("%s", msg)
        if warnings_out is not None:
            warnings_out.append(msg)
        return None


def _write_record(
    *,
    cfg: ProjectConfig,
    project: str,
    region: str,
    service_name: str,
    env_flag: str | None,
    home_flag: str | None,
    agent_flag: str | None = None,
    resource: str | None = None,
    url: str | None = None,
    store: CatalogStore | None,
    environ: Mapping[str, str] | None,
    trajectories: str | None = None,
    identity: str | None = None,
    user_config_dir: Path | None = None,
    warnings_out: list[str] | None = None,
) -> WrittenRecord | None:
    if resource is None:
        resolved_resource, resolved_url = _deployed_resource(
            cfg, project, region, service_name, warnings_out=warnings_out
        )
        if resolved_resource is None:
            return None
        resource = resolved_resource
        url = url or resolved_url
    return _put_deploy_record(
        cfg=cfg,
        project=project,
        region=region,
        service_name=service_name,
        resource=resource,
        url=url,
        env_flag=env_flag,
        home_flag=home_flag,
        agent_flag=agent_flag,
        store=store,
        environ=environ,
        trajectories=trajectories,
        identity=identity,
        deploy_fields={
            "deploy_state": "ready",
            "deploy_started_at": None,
            "deploy_error": None,
            "deploy_operation": None,
        },
        warn_prefix="Deployed, but did not write the catalog record",
        user_config_dir=user_config_dir,
        warnings_out=warnings_out,
    )


def _put_deploy_record(
    *,
    cfg: ProjectConfig,
    project: str,
    region: str,
    service_name: str,
    resource: str,
    url: str | object | None,
    env_flag: str | None,
    home_flag: str | None,
    agent_flag: str | None,
    store: CatalogStore | None,
    environ: Mapping[str, str] | None,
    trajectories: str | None,
    deploy_fields: Mapping[str, Any],
    warn_prefix: str,
    user_config_dir: Path | None,
    warnings_out: list[str] | None,
    identity: str | None = None,
    project_number_out: list[str | None] | None = None,
) -> WrittenRecord | None:
    env_vars = os.environ if environ is None else environ
    # Cloud Run Service registration needs a non-empty URL even before the
    # service exists in Cloud Run; use its deterministic `run.app` URL.
    resolved_url: str | None
    if url is _UNSET_URL or url is None:
        if cfg.deployment_target == "cloud_run":
            app_url_kwargs: dict[str, Any] = {
                "project": project,
                "region": region,
                "service_name": service_name,
            }
            if project_number_out is not None:
                app_url_kwargs["project_number_out"] = project_number_out
            resolved_url = cloud_run_app_url(**app_url_kwargs)
        else:
            resolved_url = None
    else:
        resolved_url = url if isinstance(url, str) else None
    url = resolved_url
    target = resolve_record_target(
        env_flag=env_flag,
        home_flag=home_flag,
        project=project,
        config=cfg,
        environ=env_vars,
    )
    try:
        store = store or records.open_store()
        root = Path.cwd()
        repo, ref = git_repo_and_ref(root)
        agent_name = resolve_record_agent_name(
            cfg,
            service_name,
            agent_flag=agent_flag,
            root=root,
            user_config_dir=user_config_dir,
        )
        tier = declared_tier(cfg.environments.get(target.env) or {})
        order = env_order(target.env, cfg.environments)
        owned_fields: dict[str, Any] = {
            "display_name": service_name,
            "tier": tier,
            "order": order,
            "project": project,
            "url": url,
            "repo": repo,
            "ref": ref,
            "deployed_by": store.writer_email(),
            "agents_cli_version": __version__,
            "framework": cfg.framework,
            "framework_version": framework_version(root, cfg.framework),
            "manifest_path": manifest_relpath_for_project(root),
            "language": cfg.language,
            "protocols": list(cfg.protocols),
            "run_url": run_url(env_vars),
            "trajectories": trajectories,
            "identity": _normalize_deploy_identity(identity),
            "model": _detect_deploy_model(root),
            **deploy_fields,
        }
        try:
            result = put(
                store,
                target.home,
                agent_name,
                target.env,
                owned_fields,
                resource=resource,
                target=cfg.deployment_target,
                written_by="deploy",
                location=region,
                retry=f"agents-cli hub add {resource} --agent {agent_name} "
                f"--environment {target.env}",
                replace_if_missing=True,
            )
        # Any failure, including network and auth errors, must leave a good deploy a success.
        except Exception as e:
            message = getattr(e, "message", None) or str(e)
            warn = f"{warn_prefix} to project {target.home}: {message}"
            logging.warning("%s", warn)
            if warnings_out is not None:
                warnings_out.append(warn)
            return None
        if warnings_out is not None and result.warnings:
            warnings_out.extend(result.warnings)
        if result.replaced_resource:
            logging.info(
                "Replaced stale catalog record for %s (%s): previous resource %s no "
                "longer exists.",
                agent_name,
                target.env,
                result.replaced_resource,
            )
        logging.info("Wrote catalog record %s", result.url)
        dep_raw = result.record.get("deployment_id")
        dep_id = dep_raw if isinstance(dep_raw, str) and dep_raw else None
        return WrittenRecord(
            env=target.env,
            uri=result.url,
            deployment_id=dep_id,
            resource=resource,
        )
    finally:
        _remember_home_project(
            target.home, user_config_dir=user_config_dir, environ=env_vars
        )


def _remember_home_project(
    home: str,
    *,
    user_config_dir: Path | None,
    environ: Mapping[str, str],
) -> None:
    """Record the deploy's catalog home project in hub.yaml so local ACC reads it."""
    added = remember_home_projects(
        [home],
        user_config_dir=user_config_dir,
        environ=environ,
        warn_prefix="Deployed, but could not add",
    )
    if added:
        logging.info("Added %s to hub.yaml home projects.", home)


def _normalize_deploy_identity(identity: str | None) -> str | None:
    if not isinstance(identity, str):
        return None
    trimmed = identity.strip()
    if not trimmed:
        return None
    if trimmed.startswith("serviceAccount:"):
        trimmed = trimmed[len("serviceAccount:") :].strip()
    return trimmed or None


def _detect_deploy_model(root: Path) -> str | None:
    try:
        from google.agents.cli.hub.governance import detect_local_repo_model

        return detect_local_repo_model(root)
    except Exception:
        return None


def _deployed_resource(
    cfg: ProjectConfig,
    project: str,
    region: str,
    service_name: str,
    *,
    url: str | object | None = _UNSET_URL,
    warnings_out: list[str] | None = None,
) -> tuple[str | None, str | None]:
    """The deployed resource name and URL, or (None, None) when this target writes no record."""
    if cfg.deployment_target == "agent_runtime":
        resource = read_remote_agent_runtime_id()
        if resource is None:
            warn = (
                "Deployed, but no Agent Runtime ID was recorded, so no catalog record "
                "was written."
            )
            logging.warning("%s", warn)
            if warnings_out is not None:
                warnings_out.append(warn)
        return resource, None
    if cfg.deployment_target == "cloud_run":
        resource = cloud_run_resource(project, region, service_name)
        resolved_url = (
            cloud_run_app_url(project=project, region=region, service_name=service_name)
            if url is _UNSET_URL
            else (url if isinstance(url, str) else None)
        )
        return resource, resolved_url
    # The record for GKE deployments is not defined yet.
    logging.info(
        "No catalog record is written for %s deployments.", cfg.deployment_target
    )
    return None, None
