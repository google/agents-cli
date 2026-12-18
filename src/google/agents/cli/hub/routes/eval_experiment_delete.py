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

"""DELETE /api/v1/agents/{agent}/evals/experiments/{experiment_id}: delete a saved experiment (route 11d).

Wraps `agents-cli eval experiment delete EXPERIMENT_ID --agent AGENT --yes --json`.
Local hub only (`host: remote` answers `403 writes_refused`).
"""

from __future__ import annotations

from google.agents.cli.hub._eval_experiment_http import (
    experiment_cli_response,
    experiment_id_argv,
    require_existing_experiment_id_param,
)
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.runner import name_param


def delete_eval_experiment(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal

    agent = name_param(request.params["agent"], "agent")
    experiment_id = require_existing_experiment_id_param(
        request.params["experiment_id"], "experiment_id"
    )
    args = experiment_id_argv(
        "delete",
        experiment_id,
        ["--agent", agent, "--yes", "--json"],
    )
    result = request.read_cli(args, plan=request.agent_plan(agent))
    response = experiment_cli_response(
        "agents-cli eval experiment delete", result, success_status=200
    )
    if response.status == 200:
        request.context.invalidate_write("eval-experiment-delete", agents=(agent,))
    return response


ROUTE = Route(
    "DELETE",
    "/agents/{agent}/evals/experiments/{experiment_id}",
    delete_eval_experiment,
)
