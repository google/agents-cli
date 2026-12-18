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

"""Inspect and patch live Cloud Run and Agent Runtime services for observability."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

import click

from google.agents.cli._runner import run
from google.agents.cli._tools import require_tool

_CLOUD_RUN = "cloud_run"
_AGENT_RUNTIME = "agent_runtime"


@dataclass(frozen=True)
class LiveServiceInfo:
    """Snapshot of a deployed service's env vars and runtime identity."""

    deployed: bool
    resource: str | None = None
    url: str | None = None
    env_vars: dict[str, str] = field(default_factory=dict)
    writer: str | None = None
    lookup_error: str | None = None


def _format_writer(identity: str | None) -> str | None:
    if not identity:
        return None
    if identity.startswith(
        ("principal://", "principalSet://", "serviceAccount:", "user:", "group:")
    ):
        return identity
    return f"serviceAccount:{identity}"


def inspect_live_service(
    target: str,
    *,
    project: str,
    region: str,
    service_name: str,
) -> LiveServiceInfo:
    """Read live env vars and runtime writer identity for a deployed service.

    Returns `deployed=False` when the service does not exist yet. Network/auth
    failures are returned in `lookup_error` rather than crashing status checks.
    """
    if target == _CLOUD_RUN:
        from google.agents.cli.deploy.cloud_run import (
            live_cloud_run_service,
            service_env_vars,
            service_runtime_account,
        )

        try:
            service = live_cloud_run_service(project, region, service_name)
        except Exception as e:
            return LiveServiceInfo(deployed=False, lookup_error=str(e))
        if service is None:
            return LiveServiceInfo(deployed=False)
        env = service_env_vars(service)
        account = service_runtime_account(service, project)
        resource = (
            str(service.get("name"))
            if service.get("name")
            else f"projects/{project}/locations/{region}/services/{service_name}"
        )
        url = str(service.get("uri")) if service.get("uri") else None
        return LiveServiceInfo(
            deployed=True,
            resource=resource,
            url=url,
            env_vars=env,
            writer=_format_writer(account),
        )

    if target == _AGENT_RUNTIME:
        from google.agents.cli._agent_platform import AgentPlatformClient
        from google.agents.cli.deploy.agent_runtime import (
            _resolve_target_agent,
            agent_runtime_writer,
            existing_plain_env_vars,
        )

        try:
            client = AgentPlatformClient(
                project=project, location=region, api_version="v1beta1"
            )
            matching = _resolve_target_agent(
                client, service_name, project=project, location=region
            )
            if not matching:
                return LiveServiceInfo(deployed=False)
            engine = client.runtimes.get(name=matching[0].api_resource.name)
        except Exception as e:
            return LiveServiceInfo(deployed=False, lookup_error=str(e))

        env = existing_plain_env_vars(engine)
        writer = agent_runtime_writer(engine, None)
        resource = str(engine.api_resource.name) if engine.api_resource else None
        return LiveServiceInfo(
            deployed=True,
            resource=resource,
            env_vars=env,
            writer=writer,
        )

    return LiveServiceInfo(deployed=False)


def patch_live_service_env(
    target: str,
    *,
    project: str,
    region: str,
    service_name: str,
    updates: Mapping[str, str],
    removals: Sequence[str] = (),
) -> None:
    """Update env vars on an already-deployed Cloud Run or Agent Runtime service."""
    if target == _CLOUD_RUN:
        gcloud = require_tool("gcloud")
        cmd = [
            gcloud,
            "run",
            "services",
            "update",
            service_name,
            "--project",
            project,
            "--region",
            region,
            "--quiet",
        ]
        if updates:
            pairs = ",".join(f"{k}={v}" for k, v in updates.items())
            cmd.extend(["--update-env-vars", pairs])
        if removals:
            cmd.extend(["--remove-env-vars", ",".join(removals)])
        run(cmd, check=True)
        return

    if target == _AGENT_RUNTIME:
        from google.agents.cli._agent_platform import AgentPlatformClient
        from google.agents.cli.deploy._utils import parse_secret_refs
        from google.agents.cli.deploy.agent_runtime import (
            _existing_secrets,
            _resolve_target_agent,
            existing_plain_env_vars,
        )

        client = AgentPlatformClient(
            project=project, location=region, api_version="v1beta1"
        )
        matching = _resolve_target_agent(
            client, service_name, project=project, location=region
        )
        if not matching:
            raise click.ClickException(
                f"Agent Runtime '{service_name}' was not found in {project}/{region}."
            )
        engine_name = matching[0].api_resource.name
        engine = client.runtimes.get(name=engine_name)
        merged: dict[str, object] = dict(existing_plain_env_vars(engine))
        for key in removals:
            merged.pop(key, None)
        merged.update(updates)
        # Re-send existing secrets so aiplatform >= 2.10 does not clear secret_env.
        for key, ref in parse_secret_refs(_existing_secrets(engine)).items():
            if key not in updates and key not in removals:
                merged[key] = ref
        logging.info("Updating env vars on Agent Runtime %s", engine_name)
        try:
            client.runtimes.update(name=engine_name, config={"env_vars": merged})
        except ValueError as e:
            if "env_vars" in str(e):
                raise click.ClickException(
                    f"Live env-var patching on Agent Runtime '{service_name}' requires "
                    "google-cloud-aiplatform>=2.10. Run `agents-cli deploy` to apply "
                    "the updated manifest instead."
                ) from e
            raise
        return

    raise click.ClickException(
        f"Live observability updates are not supported for deployment target '{target}'."
    )
