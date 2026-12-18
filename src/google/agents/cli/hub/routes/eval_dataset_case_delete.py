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

"""DELETE /api/v1/agents/{agent}/evals/datasets/{dataset_id}/cases/{case_id}.

Wraps `agents-cli eval dataset remove-case <dataset_id> <case_id> --agent AGENT --json`.
Local hub only (`host: remote` answers `403 writes_refused`).
"""

from __future__ import annotations

from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    cli_response,
)
from google.agents.cli.hub.runner import id_param, name_param


def delete_eval_dataset_case(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal

    agent = name_param(request.params["agent"], "agent")
    dataset_id = id_param(request.params["dataset_id"], "dataset_id")
    case_id = id_param(request.params["case_id"], "case_id")

    args = [
        "eval",
        "dataset",
        "remove-case",
        dataset_id,
        case_id,
        "--agent",
        agent,
        "--json",
    ]
    result = request.read_cli(args, plan=request.agent_plan(agent))
    response = cli_response(
        args,
        result,
        success_status=200,
        command_label="agents-cli eval dataset remove-case",
        usage_message="Invalid dataset or case parameters.",
    )
    if response.status == 200:
        request.context.invalidate_write("eval-dataset-remove-case", agents=(agent,))
    return response


ROUTE = Route(
    "DELETE",
    "/agents/{agent}/evals/datasets/{dataset_id}/cases/{case_id}",
    delete_eval_dataset_case,
)
