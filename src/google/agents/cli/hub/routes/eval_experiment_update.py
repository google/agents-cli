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

"""PATCH /api/v1/agents/{agent}/evals/experiments/{experiment_id}: update a saved experiment (route 11d).

Wraps `agents-cli eval experiment update EXPERIMENT_ID --agent AGENT ... --json`.
Local hub only (`host: remote` answers `403 writes_refused`).
"""

from __future__ import annotations

from typing import Any

from google.agents.cli.hub._eval_experiment_http import (
    experiment_cli_response,
    experiment_id_argv,
    require_existing_experiment_id_param,
    validate_experiment_text,
    validate_optional_id,
    validate_run_ids,
)
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.runner import ParamError, name_param

_ALLOWED_FIELDS = frozenset({"display_name", "description", "run_ids", "baseline_run_id"})


def patch_eval_experiment(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal

    agent = name_param(request.params["agent"], "agent")
    experiment_id = require_existing_experiment_id_param(
        request.params["experiment_id"], "experiment_id"
    )
    body = request.json_body()
    flags = _build_update_flags(body)

    args = experiment_id_argv(
        "update",
        experiment_id,
        ["--agent", agent, *flags, "--json"],
    )

    result = request.read_cli(args, plan=request.agent_plan(agent))
    response = experiment_cli_response(
        "agents-cli eval experiment update", result, success_status=200
    )
    if response.status == 200:
        request.context.invalidate_write("eval-experiment-update", agents=(agent,))
    return response


def _build_update_flags(body: dict[str, Any]) -> list[str]:
    unknown = sorted(set(body) - _ALLOWED_FIELDS)
    if unknown:
        raise ParamError(f"Unknown field(s): {', '.join(unknown)}.")
    if not body:
        raise ParamError(
            "Specify at least one field to update: "
            "display_name, description, run_ids, or baseline_run_id."
        )

    flags: list[str] = []
    if "display_name" in body:
        display_name = validate_experiment_text(body["display_name"], "display_name")
        assert display_name is not None
        flags.extend(["--name", display_name])

    if "description" in body:
        description = validate_experiment_text(
            body["description"], "description", allow_null=True
        )
        if description is None:
            flags.append("--clear-description")
        else:
            flags.extend(["--description", description])

    if "run_ids" in body:
        for run_id in validate_run_ids(body["run_ids"]):
            flags.extend(["--run", run_id])

    if "baseline_run_id" in body:
        baseline_run_id = validate_optional_id(body["baseline_run_id"], "baseline_run_id")
        if baseline_run_id is None:
            flags.append("--clear-baseline")
        else:
            flags.extend(["--baseline", baseline_run_id])

    return flags


ROUTE = Route(
    "PATCH",
    "/agents/{agent}/evals/experiments/{experiment_id}",
    patch_eval_experiment,
)
