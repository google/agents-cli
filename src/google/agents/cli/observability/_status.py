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

"""3-state (`off` / `waiting` / `on`) observability status evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from google.agents.cli._project import ProjectConfig
from google.agents.cli.deploy._bq_telemetry import (
    ANALYTICS_ENABLED_ENV,
    DATASET_ENV,
    OBJECTS,
    BigQueryApi,
    BigQueryRest,
    _same_member,
    access_entry,
    dataset_name,
    setup_command,
    uses_legacy_bq_analytics,
)
from google.agents.cli.observability._live import LiveServiceInfo, inspect_live_service
from google.agents.cli.observability._manifest import (
    DEFAULT_BACKEND,
    is_terraform_managed,
)

ObservabilityState = Literal["off", "waiting", "on"]
_TRUTHY = frozenset({"on", "true", "1", "yes"})
_FALSY = frozenset({"off", "false", "0", "no", ""})


def is_bq_analytics_env_on(value: str | None) -> bool:
    """True when a `BQ_ANALYTICS` env var value enables BQAA."""
    return bool(value and value.strip().lower() in _TRUTHY)


def is_bq_analytics_env_off(value: str | None) -> bool:
    """True when a `BQ_ANALYTICS` env var value explicitly disables BQAA."""
    return value is not None and value.strip().lower() in _FALSY


@dataclass(frozen=True)
class ObservabilityStatus:
    """3-state observability report shared by CLI, deploy, and traces."""

    state: ObservabilityState
    backend: str
    env: str
    project: str | None = None
    region: str | None = None
    dataset: str | None = None
    source: Literal["manifest", "legacy_code", "none"] = "none"
    reason: str = "not_configured"
    missing: list[str] = field(default_factory=list)
    action_command: str | None = None
    terraform_managed: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "state": self.state,
            "backend": self.backend,
            "env": self.env,
            "source": self.source,
            "reason": self.reason,
            "terraform_managed": self.terraform_managed,
        }
        if self.project:
            out["project"] = self.project
        if self.region:
            out["region"] = self.region
        if self.dataset:
            out["dataset"] = self.dataset
        if self.missing:
            out["missing"] = list(self.missing)
        if self.action_command:
            out["action_command"] = self.action_command
        return out

    def to_trace_list_dict(self) -> dict[str, Any]:
        """Compact shape embedded in `trace-list/v1` for ACC."""
        out: dict[str, Any] = {
            "state": self.state,
            "backend": self.backend,
        }
        if self.dataset:
            out["dataset"] = self.dataset
        if self.reason:
            out["reason"] = self.reason
        if self.action_command:
            out["action_command"] = self.action_command
        return out


@dataclass(frozen=True)
class BqReadiness:
    """Result of probing BigQuery objects and dataset writer access."""

    missing: list[str] = field(default_factory=list)
    lookup_error: str | None = None


def inspect_bq_readiness(
    api: BigQueryApi,
    *,
    project: str,
    dataset: str,
    writer: str | None,
) -> BqReadiness:
    """Return missing BigQuery objects/permissions, or `lookup_error` on API/auth failures."""
    missing: list[str] = []
    try:
        ds = api.get_dataset(project, dataset)
    except Exception as exc:
        return BqReadiness(lookup_error=str(exc))
    if ds is None:
        return BqReadiness(missing=["dataset"])

    for obj in OBJECTS:
        try:
            tbl = api.get_table(project, dataset, obj)
        except Exception as exc:
            return BqReadiness(lookup_error=str(exc))
        if tbl is None:
            missing.append(obj)

    if writer is None:
        missing.append("writer")
    else:
        wanted = access_entry(writer)
        access = ds.get("access") or []
        has_writer = any(
            isinstance(entry, dict)
            and _same_member(entry, wanted)
            and entry.get("role") in ("WRITER", "OWNER")
            for entry in access
        )
        if not has_writer:
            missing.append("access")
    return BqReadiness(missing=missing)


def check_observability_status(
    *,
    project_dir: Path,
    cfg: ProjectConfig,
    env: str,
    project: str | None,
    region: str | None,
    service_name: str,
    bq_api: BigQueryApi | None = None,
    live: LiveServiceInfo | None = None,
) -> ObservabilityStatus:
    """Compute the 3-state (`off` / `waiting` / `on`) BQAA status for `env`."""
    tf_managed = is_terraform_managed(
        project_dir, env, deployment_target=cfg.deployment_target
    )
    obs = cfg.observability_for_env(env)
    agent_dir = project_dir / cfg.agent_directory
    legacy_bq = obs is None and uses_legacy_bq_analytics(agent_dir)

    if obs is not None and not obs.enabled:
        return ObservabilityStatus(
            state="off",
            backend=obs.backend,
            env=env,
            project=project,
            region=region,
            dataset=obs.dataset,
            source="manifest",
            reason="disabled",
            action_command=f"agents-cli observability enable --environment {env}",
            terraform_managed=tf_managed,
        )

    if obs is None and not legacy_bq:
        return ObservabilityStatus(
            state="off",
            backend=DEFAULT_BACKEND,
            env=env,
            project=project,
            region=region,
            source="none",
            reason="not_configured",
            action_command=f"agents-cli observability enable --environment {env}",
            terraform_managed=tf_managed,
        )

    backend = obs.backend if obs is not None else DEFAULT_BACKEND
    source: Literal["manifest", "legacy_code"] = (
        "manifest" if obs is not None else "legacy_code"
    )
    if backend != DEFAULT_BACKEND:
        return ObservabilityStatus(
            state="off",
            backend=backend,
            env=env,
            project=project,
            region=region,
            source=source,
            reason="unsupported_backend",
            terraform_managed=tf_managed,
        )

    resolved_dataset = (obs.dataset if obs is not None else None) or dataset_name(
        service_name
    )
    if not project or not region:
        return ObservabilityStatus(
            state="waiting",
            backend=backend,
            env=env,
            project=project,
            region=region,
            dataset=resolved_dataset,
            source=source,
            reason="project_unresolved",
            missing=["project"],
            action_command=f"agents-cli deploy --environment {env}",
            terraform_managed=tf_managed,
        )

    if live is None:
        live = inspect_live_service(
            cfg.deployment_target,
            project=project,
            region=region,
            service_name=service_name,
        )

    if live.lookup_error:
        return ObservabilityStatus(
            state="waiting",
            backend=backend,
            env=env,
            project=project,
            region=region,
            dataset=resolved_dataset,
            source=source,
            reason="service_lookup_failed",
            missing=["service"],
            action_command=f"agents-cli observability status --environment {env} --project {project}",
            terraform_managed=tf_managed,
        )

    if not live.deployed:
        action = (
            "terraform apply" if tf_managed else f"agents-cli deploy --environment {env}"
        )
        return ObservabilityStatus(
            state="waiting",
            backend=backend,
            env=env,
            project=project,
            region=region,
            dataset=resolved_dataset,
            source=source,
            reason="not_deployed",
            missing=["not_deployed"],
            action_command=action,
            terraform_managed=tf_managed,
        )

    live_dataset = live.env_vars.get(DATASET_ENV)
    manifest_dataset = obs.dataset if obs is not None else None
    effective_dataset = (
        manifest_dataset
        if (source == "manifest" and manifest_dataset)
        else (live_dataset or resolved_dataset)
    )
    missing: list[str] = []

    if source == "manifest":
        if not is_bq_analytics_env_on(live.env_vars.get(ANALYTICS_ENABLED_ENV)):
            missing.append(f"service_env:{ANALYTICS_ENABLED_ENV}")
        if manifest_dataset and live_dataset != manifest_dataset:
            missing.append(f"service_env:{DATASET_ENV}")
    else:
        if is_bq_analytics_env_off(live.env_vars.get(ANALYTICS_ENABLED_ENV)):
            return ObservabilityStatus(
                state="off",
                backend=backend,
                env=env,
                project=project,
                region=region,
                dataset=effective_dataset,
                source=source,
                reason="disabled_on_service",
                action_command=f"agents-cli observability enable --environment {env}",
                terraform_managed=tf_managed,
            )
        if not live_dataset:
            missing.append(f"service_env:{DATASET_ENV}")

    api = bq_api if bq_api is not None else BigQueryRest()
    readiness = inspect_bq_readiness(
        api, project=project, dataset=effective_dataset, writer=live.writer
    )
    if readiness.lookup_error:
        return ObservabilityStatus(
            state="waiting",
            backend=backend,
            env=env,
            project=project,
            region=region,
            dataset=effective_dataset,
            source=source,
            reason="bq_lookup_failed",
            missing=[*missing, "bigquery"],
            action_command=f"agents-cli observability status --environment {env} --project {project}",
            terraform_managed=tf_managed,
        )
    bq_missing = readiness.missing
    missing.extend(bq_missing)

    if not missing:
        return ObservabilityStatus(
            state="on",
            backend=backend,
            env=env,
            project=project,
            region=region,
            dataset=effective_dataset,
            source=source,
            reason="active",
            terraform_managed=tf_managed,
        )

    if bq_missing:
        if bq_missing == ["access"]:
            reason = "writer_iam_missing"
        elif bq_missing == ["writer"]:
            reason = "writer_identity_unknown"
        else:
            reason = "bq_objects_missing"
        action = setup_command(
            agent=service_name,
            project=project,
            region=region,
            writers=[live.writer] if live.writer else [],
            dataset=effective_dataset,
        )
    else:
        reason = "service_env_missing"
        action = (
            "terraform apply" if tf_managed else f"agents-cli deploy --environment {env}"
        )

    return ObservabilityStatus(
        state="waiting",
        backend=backend,
        env=env,
        project=project,
        region=region,
        dataset=effective_dataset,
        source=source,
        reason=reason,
        missing=missing,
        action_command=action,
        terraform_managed=tf_managed,
    )
