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

"""GET /api/v1/eval/metrics: the built-in eval metrics (route 12).

Wraps `agents-cli eval metric list --json` (`eval-metric-list/v1`).
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import EvalMetricsListOp
from google.agents.cli.hub.freshness import ACTIVITY, STATIC
from google.agents.cli.hub.runner import name_param

# The built-in list changes only with the installed SDK, so the hub keeps it for a day;
# per-agent reads include the project's eval_config.yaml custom metrics and refresh faster.
FRESHNESS = STATIC
COMMAND = ("eval", "metric", "list", "--json")


def get_eval_metrics(request: ApiRequest) -> ApiResponse:
    raw_agent = request.query.get("agent", [""])[0]
    if raw_agent:
        agent = name_param(raw_agent, "agent")
        return request.run_op(
            EvalMetricsListOp(agent=agent),
            ACTIVITY,
            plan=request.agent_plan(agent),
        )
    return request.run_op(EvalMetricsListOp(), FRESHNESS)


ROUTE = Route("GET", "/eval/metrics", get_eval_metrics, warm=True)
