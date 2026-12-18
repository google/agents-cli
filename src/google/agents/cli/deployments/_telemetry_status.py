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

"""Deployment telemetry diagnostics for empty Trace and Log streams."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import click

from google.agents.cli.deployments._gcp import (
    CLOUD_RUN_API_BASE,
    GcpClient,
    GcpHttpError,
    ResolvedDeployment,
)

CLOUD_TRACE_API = "cloudtrace.googleapis.com"
CLOUD_LOGGING_API = "logging.googleapis.com"

_FALSY = frozenset({"0", "false", "no", "off"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})


class ServiceDisabledError(click.ClickException):
    """Raised when a required Google Cloud API is disabled in the target project."""

    def __init__(self, api: str, project: str) -> None:
        self.api = api
        self.project = project
        super().__init__(
            f"{api} is disabled in project '{project}'. "
            f"Enable it with: gcloud services enable {api} --project={project}"
        )


def api_disabled_telemetry(api: str, project: str) -> dict[str, Any]:
    """Telemetry payload when the underlying Cloud API is disabled."""
    return {
        "state": "off",
        "reason": "api_disabled",
        "api": api,
        "project": project,
        "enable_command": f"gcloud services enable {api} --project={project}",
    }


def enabled_telemetry(*, project: str, api: str | None = None) -> dict[str, Any]:
    """Telemetry payload when API and deployment configuration look healthy."""
    out: dict[str, Any] = {
        "state": "enabled",
        "reason": "none",
        "project": project,
    }
    if api:
        out["api"] = api
    return out


def unknown_telemetry() -> dict[str, Any]:
    """Fail-soft telemetry payload when configuration cannot be verified."""
    return {"state": "unknown", "reason": "unknown"}


def _env_map(raw_env: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw_env, list):
        return out
    for item in raw_env:
        if not isinstance(item, Mapping):
            continue
        name = item.get("name")
        value = item.get("value")
        if isinstance(name, str) and name and isinstance(value, str):
            out[name] = value
    return out


def _probe_agent_runtime(
    client: GcpClient, resolved: ResolvedDeployment
) -> dict[str, Any]:
    url = f"https://{resolved.region}-aiplatform.googleapis.com/v1/{resolved.resource}"
    engine = client.get_json(resolved.project, url)
    spec = engine.get("spec") if isinstance(engine, Mapping) else None
    dep_spec = spec.get("deploymentSpec") if isinstance(spec, Mapping) else None
    env = _env_map(dep_spec.get("env") if isinstance(dep_spec, Mapping) else None)
    redeploy = f"agents-cli deploy --agent {resolved.agent} --environment {resolved.env}"
    if env.get("OTEL_SDK_DISABLED", "").strip().lower() in _TRUTHY:
        return {
            "state": "off",
            "reason": "otel_sdk_disabled",
            "project": resolved.project,
            "enable_command": redeploy,
        }
    enable_var = env.get("GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY", "").strip().lower()
    if not enable_var or enable_var in _FALSY:
        return {
            "state": "off",
            "reason": "agent_telemetry_disabled",
            "project": resolved.project,
            "enable_command": redeploy,
        }
    return enabled_telemetry(project=resolved.project)


def _probe_cloud_run(client: GcpClient, resolved: ResolvedDeployment) -> dict[str, Any]:
    url = f"{CLOUD_RUN_API_BASE}/{resolved.resource}"
    svc = client.get_json(resolved.project, url)
    tmpl = svc.get("template") if isinstance(svc, Mapping) else None
    containers = (
        tmpl.get("containers")
        if isinstance(tmpl, Mapping)
        else (svc.get("containers") if isinstance(svc, Mapping) else None)
    )
    first = (
        containers[0]
        if isinstance(containers, list)
        and containers
        and isinstance(containers[0], Mapping)
        else {}
    )
    env = _env_map(first.get("env"))
    base_update = (
        f"gcloud run services update {resolved.service_name} "
        f"--region={resolved.region} --project={resolved.project}"
    )
    if env.get("OTEL_SDK_DISABLED", "").strip().lower() in _TRUTHY:
        return {
            "state": "off",
            "reason": "otel_sdk_disabled",
            "project": resolved.project,
            "enable_command": f"{base_update} --remove-env-vars=OTEL_SDK_DISABLED",
        }
    enable_var = env.get("GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY", "").strip().lower()
    if enable_var and enable_var in _FALSY:
        return {
            "state": "off",
            "reason": "agent_telemetry_disabled",
            "project": resolved.project,
            "enable_command": (
                f"{base_update} --update-env-vars="
                "GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=true"
            ),
        }
    return enabled_telemetry(project=resolved.project)


def probe_trace_telemetry(
    client: GcpClient, resolved: ResolvedDeployment
) -> dict[str, Any]:
    """Probe deployment configuration on an empty trace list; fails soft to `unknown`."""
    try:
        if resolved.target == "agent_runtime":
            return _probe_agent_runtime(client, resolved)
        if resolved.target == "cloud_run":
            return _probe_cloud_run(client, resolved)
    except (GcpHttpError, OSError, ValueError, RuntimeError):
        return unknown_telemetry()
    return unknown_telemetry()
