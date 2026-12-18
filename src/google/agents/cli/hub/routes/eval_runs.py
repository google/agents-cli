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

"""GET /api/v1/agents/{agent}/evals/runs: the agent's eval run bundles (route 11).

Wraps `agents-cli eval runs list --agent AGENT ... --json`.
Query keys passed on as flags: `project`, `catalog_project`. `?cases=1`
adds `--cases`: the newest 25 runs' case results, so the UI needs no show call
per run.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import EvalRunsListOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.runner import name_param

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = ACTIVITY
# A listing walks every job's top-level files: past its fresh time the kept answer
# is served stale while a background run replaces it.


def get_eval_runs(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    op = EvalRunsListOp(
        agent=agent,
        project=request.query_name("project"),
        catalog_project=request.query_name("catalog_project"),
        cases=request.query.get("cases", [""])[0] in ("1", "true"),
    )
    return request.run_op(op, FRESHNESS, plan=request.agent_plan(agent))


ROUTE = Route("GET", "/agents/{agent}/evals/runs", get_eval_runs)
