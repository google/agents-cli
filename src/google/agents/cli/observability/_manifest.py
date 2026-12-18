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

"""Read/write per-environment observability configuration in the project manifest."""

from __future__ import annotations

import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import click
import yaml

from google.agents.cli._environments import DEV, env_key
from google.agents.cli._project import (
    LEGACY_MANIFEST_FILENAME,
    ProjectConfig,
    load_repo_yaml,
    resolve_manifest_path,
)
from google.agents.cli.deploy._bq_telemetry import uses_legacy_bq_analytics

SUPPORTED_BACKENDS = ("bqaa",)
DEFAULT_BACKEND = "bqaa"


def detect_terraform_dir(
    project_dir: Path,
    env: str,
    *,
    deployment_target: str | None = None,
) -> Path | None:
    """Return the Terraform directory managing BQAA for `env`, or None.

    - ``gke``: Terraform owns the deployment (``deploy`` never provisions BQAA for GKE).
    - ``agent_runtime``: Terraform's ``service.tf`` ignores ``deployment_spec`` changes,
      so ``agents-cli deploy`` and ``observability`` manage BQAA directly (returns None).
    - ``cloud_run`` (and unspecified target): only considered Terraform-managed when the
      matching ``service.tf`` explicitly manages ``BQ_ANALYTICS``; standard 2.0 scaffolds
      render without ``BQ_ANALYTICS`` in ``service.tf`` and are managed directly, matching
      ``agents-cli deploy``.
    """
    target = (deployment_target or "").strip().lower()
    if target == "agent_runtime":
        return None
    tf_root = project_dir / "deployment" / "terraform"
    if not tf_root.is_dir():
        return None
    tier = env_key(env)
    if tier == DEV:
        candidate = tf_root / "single-project"
        tf_dir = candidate if candidate.is_dir() else None
    else:
        cicd = tf_root / "cicd"
        if cicd.is_dir():
            tf_dir = cicd
        else:
            single = tf_root / "single-project"
            tf_dir = single if single.is_dir() else None
    if tf_dir is None:
        return None
    if target == "gke":
        return tf_dir
    service_tf = tf_dir / "service.tf"
    try:
        if service_tf.is_file() and "BQ_ANALYTICS" in service_tf.read_text(
            encoding="utf-8"
        ):
            return tf_dir
    except OSError:
        return None
    return None


def is_terraform_managed(
    project_dir: Path,
    env: str,
    *,
    deployment_target: str | None = None,
) -> bool:
    """True when `env`'s BQAA configuration is owned by Terraform."""
    return (
        detect_terraform_dir(project_dir, env, deployment_target=deployment_target)
        is not None
    )


def update_manifest_observability(
    project_dir: Path,
    env: str,
    *,
    enabled: bool,
    backend: str = DEFAULT_BACKEND,
    dataset: str | None = None,
) -> Path:
    """Update `observability` for `env` in the existing project manifest in place.

    Writes under top-level `environments.<env>.observability` for `.agents-cli/manifest.yaml`,
    and under `create_params.environments.<env>.observability` for legacy root
    `agents-cli-manifest.yaml` (matching `_project.ProjectConfig.from_dict`).
    Preserves existing `config.dataset` when `dataset` is None.
    """
    manifest_path = resolve_manifest_path(project_dir)
    if manifest_path is None:
        raise click.ClickException(
            f"No project manifest found in {project_dir}. "
            "Run this command inside an agents-cli project, or pass "
            "--provision-only with --agent and --project for standalone BigQuery setup."
        )

    raw = load_repo_yaml(manifest_path)
    if raw is None:
        data: dict[str, Any] = {}
    elif isinstance(raw, Mapping):
        data = dict(raw)
    else:
        raise click.ClickException(f"Malformed manifest: {manifest_path}")

    if manifest_path.name == LEGACY_MANIFEST_FILENAME:
        create_params = data.get("create_params")
        if create_params is None:
            create_params = {}
        elif not isinstance(create_params, Mapping):
            raise click.ClickException(f"Malformed create_params in {manifest_path}")
        else:
            create_params = dict(create_params)
        container = create_params
        data["create_params"] = create_params
    else:
        container = data

    envs_raw = container.get("environments")
    if envs_raw is None:
        envs: dict[str, Any] = {}
    elif isinstance(envs_raw, Mapping):
        envs = {
            k: (dict(v) if isinstance(v, Mapping) else v) for k, v in envs_raw.items()
        }
    else:
        raise click.ClickException(f"Malformed environments in {manifest_path}")

    env_entry = envs.get(env)
    if env_entry is None:
        env_entry = {}
    elif isinstance(env_entry, Mapping):
        env_entry = dict(env_entry)
    else:
        raise click.ClickException(f"Malformed environments.{env} in {manifest_path}")

    prev_obs = env_entry.get("observability")
    prev_config = (
        dict(prev_obs.get("config"))
        if isinstance(prev_obs, Mapping) and isinstance(prev_obs.get("config"), Mapping)
        else {}
    )

    obs_entry: dict[str, Any] = {
        "enabled": bool(enabled),
        "backend": backend,
    }
    effective_dataset = dataset if dataset is not None else prev_config.get("dataset")
    if effective_dataset:
        obs_entry["config"] = {**prev_config, "dataset": effective_dataset}
    elif prev_config:
        obs_entry["config"] = prev_config

    env_entry["observability"] = obs_entry
    envs[env] = env_entry
    container["environments"] = envs

    _atomic_write_yaml(manifest_path, data)
    return manifest_path


def _atomic_write_yaml(path: Path, data: Mapping[str, Any]) -> None:
    rendered = yaml.safe_dump(dict(data), sort_keys=False, default_flow_style=False)
    tmp = path.parent / f".{path.name}.tmp.{uuid.uuid4().hex}"
    try:
        tmp.write_text(rendered, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def manifest_observability_summary(
    project_dir: Path, cfg: ProjectConfig
) -> dict[str, Any]:
    """Offline manifest-declared observability summary for `agents-cli info`."""
    agent_dir = project_dir / cfg.agent_directory
    legacy_bq = uses_legacy_bq_analytics(agent_dir)
    env_entries: dict[str, dict[str, Any]] = {}
    all_envs = sorted(set(cfg.environments) | set(cfg.observability))
    for env in all_envs:
        obs = cfg.observability_for_env(env)
        if obs is not None:
            entry: dict[str, Any] = {
                "state": "enabled" if obs.enabled else "off",
                "backend": obs.backend,
            }
            if obs.dataset:
                entry["dataset"] = obs.dataset
            env_entries[env] = entry
    return {
        "default_backend": DEFAULT_BACKEND,
        "environments": env_entries,
        "legacy_bq_analytics": legacy_bq,
    }
