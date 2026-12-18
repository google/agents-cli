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

"""GET /api/v1/agents/{agent}/evals/datasets/{dataset_id}: one eval dataset (route 10).

Wraps `agents-cli eval dataset show DATASET_ID --agent AGENT ... --json`.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import EvalDatasetShowOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.runner import id_param, name_param

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = ACTIVITY


def get_eval_dataset(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    dataset_id = id_param(request.params["dataset_id"], "dataset_id")
    return request.run_op(
        EvalDatasetShowOp(agent=agent, dataset_id=dataset_id),
        FRESHNESS,
        plan=request.agent_plan(agent),
    )


ROUTE = Route("GET", "/agents/{agent}/evals/datasets/{dataset_id}", get_eval_dataset)
