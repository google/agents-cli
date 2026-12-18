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

"""POST /api/v1/agents/{agent}/alerts/sync: sync managed alert presets as a job (J7)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response
from google.agents.cli.hub.jobs import JobRunningError
from google.agents.cli.hub.runner import (
    ExtensionScope,
    ParamError,
    RunPlan,
    name_param,
    scoped_env,
)

OPERATION = "alerts-sync"
_ALLOWED_KEYS = frozenset({"env", "preset", "project", "region"})
_PRESETS = ("error-rate", "latency-p95")


def post_agent_alerts_sync(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal
    agent = name_param(request.params["agent"], "agent")
    options = request.json_body()
    flags = _flags(options)

    located = request.run_cli_for_agent(agent, ("hub", "agents", "path", agent, "--json"))
    if located.status != 200:
        return located
    repo = located.body.get("path") if isinstance(located.body, dict) else None
    if repo:
        cwd = Path(repo)
        plan = RunPlan(cwd, ExtensionScope.REPO)
    else:
        cwd = request.context.project_dir
        plan = request.context.fleet_plan()

    args = [
        "deployments",
        "alerts",
        "sync",
        "--agent",
        agent,
        *flags,
        "--events",
        "jsonl",
    ]
    try:
        job_id = request.context.jobs.start(
            agent, OPERATION, args, cwd, env=scoped_env(plan)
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
    for key, cli_flag in (
        ("env", "--environment"),
        ("project", "--project"),
        ("region", "--region"),
    ):
        value = _optional_str(options, key)
        if value is not None:
            flags += [cli_flag, name_param(value, key)]

    preset = _optional_str(options, "preset")
    if preset is not None:
        if preset not in _PRESETS:
            raise ParamError(f"preset must be one of {', '.join(_PRESETS)}.")
        flags += ["--preset", preset]
    return flags


def _optional_str(options: dict[str, Any], key: str) -> str | None:
    value = options.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ParamError(f"{key} must be a string.")
    return value


ROUTE = Route("POST", "/agents/{agent}/alerts/sync", post_agent_alerts_sync)
