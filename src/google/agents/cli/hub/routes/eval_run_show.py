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

"""GET /api/v1/agents/{agent}/evals/runs/{run_id}: one eval run bundle (route 11).

Wraps `agents-cli eval runs show RUN_ID --agent AGENT ... --json`.
Query keys passed on as flags: `project`, `catalog_project`.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import EvalRunShowOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.runner import id_param, name_param

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = ACTIVITY
# Opening a run reads each of its trials: past its fresh time the kept answer is
# served stale while a background run replaces it.


def get_eval_run_show(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    run_id = id_param(request.params["run_id"], "run_id")
    op = EvalRunShowOp(
        agent=agent,
        run_id=run_id,
        project=request.query_name("project"),
        catalog_project=request.query_name("catalog_project"),
    )
    return request.run_op(op, FRESHNESS, plan=request.agent_plan(agent))


ROUTE = Route("GET", "/agents/{agent}/evals/runs/{run_id}", get_eval_run_show)
