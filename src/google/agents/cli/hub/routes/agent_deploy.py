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

"""POST /api/v1/agents/{agent}/deploy: start an agent deploy as a job.

Wraps `agents-cli deploy --yes --events jsonl` in the agent's repo, which
`agents-cli hub agents path` names, so the job log holds its `deploy/v1`
progress, log and result lines. Body accepts optional deploy flags
(`target`, `env`, `project`, `region`, `service_name`, `cluster_name`,
`agent_identity`, `update_only`, `ingress`, `iap`). Answers `202 {"job_id"}`, or
`409 job_running` with the running job's id.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from google.agents.cli._project import has_manifest
from google.agents.cli._targets import (
    CLOUD_RUN,
    DEPLOYABLE_TARGETS,
    deploy_option_targets,
    target_deploy_option_supported,
)
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response
from google.agents.cli.hub.jobs import JobRunningError
from google.agents.cli.hub.runner import (
    ExtensionScope,
    ParamError,
    RunPlan,
    name_param,
    scoped_env,
    text_param,
)

OPERATION = "deploy"
_TARGETS = DEPLOYABLE_TARGETS
_ALLOWED_KEYS = frozenset(
    {
        "target",
        "env",
        "project",
        "region",
        "service_name",
        "cluster_name",
        "agent_identity",
        "update_only",
        "ingress",
        "iap",
    }
)
_INGRESS_VALUES = ("all", "internal", "internal-and-cloud-load-balancing")


def post_agent_deploy(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal
    agent = name_param(request.params["agent"], "agent")
    options = request.json_body()

    located = request.run_cli_for_agent(agent, ("hub", "agents", "path", agent, "--json"))
    if located.status != 200:
        return located
    repo = located.body.get("path") if isinstance(located.body, dict) else None
    if not repo:
        return error_response(404, "not_found", f"No local repo for agent {agent}.")

    deploy_cwd = Path(repo)
    if not has_manifest(deploy_cwd) and not (deploy_cwd / "Dockerfile").exists():
        subfolder = (deploy_cwd / Path(*agent.split("."))).resolve()
        if (
            subfolder.is_relative_to(deploy_cwd.resolve())
            and subfolder.is_dir()
            and (
                (subfolder / "agent.py").is_file()
                or (subfolder / "__init__.py").is_file()
            )
        ):
            deploy_cwd = subfolder

    args = ["deploy", "--agent", agent, "--yes", "--events", "jsonl", *_flags(options)]
    # The job runs as if typed in the repo, with the repo's own extensions.
    plan = RunPlan(deploy_cwd, ExtensionScope.REPO)
    try:
        job_id = request.context.jobs.start(
            agent, OPERATION, args, deploy_cwd, env=scoped_env(plan)
        )
    except JobRunningError as e:
        return error_response(409, "job_running", str(e), job_id=e.job_id)
    return ApiResponse(202, {"job_id": job_id})


def _flags(options: dict[str, Any]) -> list[str]:
    unknown = sorted(set(options) - _ALLOWED_KEYS)
    if unknown:
        allowed = ", ".join(sorted(_ALLOWED_KEYS))
        raise ParamError(f"Unknown option {unknown[0]}. Use {allowed}.")

    flags: list[str] = []
    target = _optional_str(options, "target")
    if target is not None:
        if target not in _TARGETS:
            raise ParamError(f"target must be one of {', '.join(_TARGETS)}.")
        flags += ["--deployment-target", target]

    for key, cli_flag in (
        ("env", "--environment"),
        ("project", "--project"),
        ("region", "--region"),
    ):
        value = _optional_str(options, key)
        if value is not None:
            flags += [cli_flag, name_param(value, key)]

    service_name = _optional_str(options, "service_name")
    if service_name is not None:
        if not target_deploy_option_supported(target, "service_name"):
            raise ParamError(f"service_name is not supported for {target} targets.")
        checked_service = (
            name_param(service_name, "service_name")
            if target == CLOUD_RUN
            else text_param(service_name, "service_name")
        )
        flags += ["--service-name", checked_service]

    cluster_name = _optional_str(options, "cluster_name")
    if cluster_name is not None:
        if not target_deploy_option_supported(target, "cluster_name"):
            supported = ", ".join(deploy_option_targets("cluster_name"))
            raise ParamError(f"cluster_name applies only to {supported} targets.")
        flags += ["--cluster-name", name_param(cluster_name, "cluster_name")]

    agent_identity = _optional_bool(options, "agent_identity")
    if agent_identity is not None:
        if not target_deploy_option_supported(target, "agent_identity"):
            supported = ", ".join(deploy_option_targets("agent_identity"))
            raise ParamError(f"agent_identity applies only to {supported} targets.")
        flags.append("--agent-identity" if agent_identity else "--no-agent-identity")

    update_only = _optional_bool(options, "update_only")
    if update_only is not None:
        if not target_deploy_option_supported(target, "update_only"):
            supported = ", ".join(deploy_option_targets("update_only"))
            raise ParamError(f"update_only applies only to {supported} targets.")
        if update_only:
            flags.append("--update-only")

    ingress = _optional_str(options, "ingress")
    if ingress is not None:
        if not target_deploy_option_supported(target, "ingress"):
            supported = ", ".join(deploy_option_targets("ingress"))
            raise ParamError(f"ingress applies only to {supported} targets.")
        if ingress not in _INGRESS_VALUES:
            raise ParamError(f"ingress must be one of {', '.join(_INGRESS_VALUES)}.")
        flags += ["--ingress", ingress]

    iap = _optional_bool(options, "iap")
    if iap is not None:
        if not target_deploy_option_supported(target, "iap"):
            supported = ", ".join(deploy_option_targets("iap"))
            raise ParamError(f"iap applies only to {supported} targets.")
        if iap:
            flags.append("--iap")

    return flags


def _optional_str(options: dict[str, Any], key: str) -> str | None:
    value = options.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ParamError(f"{key} must be a string.")
    return value


def _optional_bool(options: dict[str, Any], key: str) -> bool | None:
    value = options.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ParamError(f"{key} must be a boolean.")
    return value


ROUTE = Route("POST", "/agents/{agent}/deploy", post_agent_deploy)
