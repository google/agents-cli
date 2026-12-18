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

"""GET /api/v1/agents/{agent}/evals/runs/{run_id}/labels (route 11f).

Wraps `agents-cli eval labels list RUN_ID --agent AGENT ... --json`: returns
merged local and GCS human/external trajectory `Label` rows with superseding
resolution without modifying automated run `Score`s.
Query keys: `case`, `trial`, `include_superseded`, `project`, `catalog_project`.
"""

from __future__ import annotations

from google.agents.cli.hub._eval_label_http import (
    validate_bool_query,
    validate_non_neg_int_query,
)
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import EvalLabelsListOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.runner import id_param, name_param, text_param

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = ACTIVITY


def get_eval_run_labels(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    run_id = id_param(request.params["run_id"], "run_id")

    case_values = request.query.get("case")
    case_id = (
        text_param(case_values[0].strip(), "case")
        if case_values and case_values[0]
        else None
    )

    trial_values = request.query.get("trial")
    trial_index = (
        validate_non_neg_int_query(trial_values[0], "trial")
        if trial_values and trial_values[0] != ""
        else None
    )

    inc_values = request.query.get("include_superseded")
    include_superseded = (
        validate_bool_query(inc_values[0], "include_superseded")
        if inc_values and inc_values[0] != ""
        else False
    )

    op = EvalLabelsListOp(
        agent=agent,
        run_id=run_id,
        case_id=case_id,
        trial_index=trial_index,
        include_superseded=include_superseded,
        project=request.query_name("project"),
        catalog_project=request.query_name("catalog_project"),
    )
    return request.run_op(op, FRESHNESS, plan=request.agent_plan(agent))


ROUTE = Route(
    "GET",
    "/agents/{agent}/evals/runs/{run_id}/labels",
    get_eval_run_labels,
)
