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

"""What `agents-cli deploy --json` and `--events jsonl` report (`deploy/v1`).

contracts/proposed-cli/commands/deploy.schema.json is the contract.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from google.agents.cli._project import ProjectConfig
from google.agents.cli.deployments._live_status import resource_console_url

DEPLOY_SCHEMA = "deploy/v1"

# deployed: the deploy finished. started: --no-wait started it. dry_run: nothing
# was deployed. ready, in_progress, cleared: what --status found (cleared: a stale
# claim from a deploy that no longer runs was removed).
DeployStatus = Literal[
    "deployed", "started", "dry_run", "ready", "in_progress", "cleared"
]


@dataclass(frozen=True, kw_only=True)
class DeployResult:
    """One deploy, `--status` check or dry run. Fields are null when unknown."""

    schema: str = field(default=DEPLOY_SCHEMA, init=False)
    agent: str
    env: str | None
    target: str
    project: str
    region: str
    service_name: str
    status: DeployStatus
    resource: str | None
    url: str | None
    console_url: str | None
    operation: str | None
    record: str | None
    trajectories: str | None
    record_warning: str | None = None
    observability: str | None = None


def deploy_result(
    *,
    cfg: ProjectConfig,
    project: str,
    region: str,
    service_name: str,
    env: str | None,
    status: DeployStatus,
    resource: str | None = None,
    url: str | None = None,
    operation: str | None = None,
    record: str | None = None,
    trajectories: str | None = None,
    record_warning: str | None = None,
    observability: str | None = None,
    agent: str | None = None,
) -> DeployResult:
    """The result for `cfg`'s agent, with the console page of `resource` when it has one."""
    console_url = (
        resource_console_url(
            cfg.deployment_target, project, region, resource.rsplit("/", 1)[-1]
        )
        if resource
        else None
    )
    return DeployResult(
        agent=agent or cfg.project_name or service_name,
        env=env,
        target=cfg.deployment_target,
        project=project,
        region=region,
        service_name=service_name,
        status=status,
        resource=resource,
        url=url,
        console_url=console_url,
        operation=operation,
        record=record,
        trajectories=trajectories,
        record_warning=record_warning,
        observability=observability,
    )
