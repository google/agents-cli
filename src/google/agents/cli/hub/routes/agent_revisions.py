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

"""GET /api/v1/agents/{agent}/revisions: an environment's revisions (route 6).

Wraps `agents-cli deployments revisions --agent AGENT ... --json`.
Query keys passed on as flags: `env`, `project`, `region`, `catalog_project`, `resource`
(a canonical Cloud Run service or Agent Runtime engine path, for an unlisted deployment).
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import AgentRevisionsOp
from google.agents.cli.hub.freshness import CATALOG
from google.agents.cli.hub.runner import name_param, resource_param

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = CATALOG


def get_agent_revisions(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    resource_vals = request.query.get("resource")
    parsed_resource = (
        resource_param(resource_vals[0], "resource") if resource_vals else None
    )
    op = AgentRevisionsOp(
        agent=agent,
        env=request.query_name("env"),
        project=request.query_name("project"),
        region=request.query_name("region"),
        catalog_project=request.query_name("catalog_project"),
        resource=parsed_resource,
    )
    return request.run_op(op, FRESHNESS, plan=request.agent_plan(agent))


ROUTE = Route("GET", "/agents/{agent}/revisions", get_agent_revisions)
