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

"""POST /api/v1/agents/{agent}/evals/experiments: save a named experiment (route 11d).

Wraps `agents-cli eval experiment save --agent AGENT [--id ID] --name NAME
[--description TEXT] --run RUN_ID ... [--baseline RUN_ID] [--force] --json`.
Local hub only (`host: remote` answers `403 writes_refused`).
"""

from __future__ import annotations

from typing import Any

from google.agents.cli.hub._eval_experiment_http import (
    experiment_cli_response,
    validate_experiment_text,
    validate_optional_experiment_id,
    validate_optional_id,
    validate_run_ids,
)
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.runner import ParamError, name_param

_ALLOWED_FIELDS = frozenset(
    {
        "experiment_id",
        "display_name",
        "description",
        "run_ids",
        "baseline_run_id",
        "force",
    }
)


def post_eval_experiments(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal

    agent = name_param(request.params["agent"], "agent")
    body = request.json_body()
    experiment_id, display_name, description, run_ids, baseline_run_id, force = (
        _validate_body(body)
    )

    args = [
        "eval",
        "experiment",
        "save",
        "--agent",
        agent,
        "--name",
        display_name,
    ]
    if experiment_id is not None:
        args.extend(["--id", experiment_id])
    if description is not None:
        args.extend(["--description", description])
    for run_id in run_ids:
        args.extend(["--run", run_id])
    if baseline_run_id is not None:
        args.extend(["--baseline", baseline_run_id])
    if force:
        args.append("--force")
    args.append("--json")

    result = request.read_cli(args, plan=request.agent_plan(agent))
    response = experiment_cli_response(
        "agents-cli eval experiment save", result, success_status=201
    )
    if response.status == 201:
        request.context.invalidate_write("eval-experiment-save", agents=(agent,))
    return response


def _validate_body(
    body: dict[str, Any],
) -> tuple[str | None, str, str | None, list[str], str | None, bool]:
    unknown = sorted(set(body) - _ALLOWED_FIELDS)
    if unknown:
        raise ParamError(f"Unknown field(s): {', '.join(unknown)}.")

    experiment_id = validate_optional_experiment_id(
        body.get("experiment_id"), "experiment_id"
    )
    display_name = validate_experiment_text(body.get("display_name"), "display_name")
    assert display_name is not None
    description = validate_experiment_text(
        body.get("description"), "description", allow_null=True
    )
    run_ids = validate_run_ids(body.get("run_ids"))
    baseline_run_id = validate_optional_id(body.get("baseline_run_id"), "baseline_run_id")

    raw_force = body.get("force", False)
    if not isinstance(raw_force, bool):
        raise ParamError("force must be a boolean.")

    return experiment_id, display_name, description, run_ids, baseline_run_id, raw_force


ROUTE = Route("POST", "/agents/{agent}/evals/experiments", post_eval_experiments)
