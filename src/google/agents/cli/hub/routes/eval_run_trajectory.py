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

"""GET /api/v1/agents/{agent}/evals/runs/{run_id}/trajectories/{trajectory_id} (route 11c).

Wraps `agents-cli eval runs trajectory RUN_ID TRAJECTORY_ID --agent AGENT ... --json`:
one case's trajectory, read when the person opens the case.
Query keys passed on as flags: `project`, `catalog_project`; `events=1` adds
`--events`, for the trial's ADK events (the Playground's read-only eval session).
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import EvalRunTrajectoryOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.runner import id_param, name_param

# A finished trial's trajectory does not change; a running one's grows, so it
# is read again after a minute, served stale meanwhile.
FRESHNESS = ACTIVITY.lasting(60)
# A trajectory can be 16 MB; only small ones are kept, so the cache stays small.
MAX_CACHE_BYTES = 2 * 1024 * 1024


def get_eval_run_trajectory(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    run_id = id_param(request.params["run_id"], "run_id")
    trajectory_id = id_param(request.params["trajectory_id"], "trajectory_id")
    op = EvalRunTrajectoryOp(
        agent=agent,
        run_id=run_id,
        trajectory_id=trajectory_id,
        project=request.query_name("project"),
        catalog_project=request.query_name("catalog_project"),
        events=request.query.get("events", [""])[0] in ("1", "true"),
    )
    return request.run_op(
        op,
        FRESHNESS,
        plan=request.agent_plan(agent),
        max_cache_bytes=MAX_CACHE_BYTES,
    )


ROUTE = Route(
    "GET",
    "/agents/{agent}/evals/runs/{run_id}/trajectories/{trajectory_id}",
    get_eval_run_trajectory,
)
