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

"""GET /api/v1/agents/{agent}/logs: an environment's logs (route 9).

Wraps `agents-cli deployments logs --agent AGENT ... --json`.
Query keys passed on as flags: `env`, `project`, `region`, `catalog_project`, `resource`, `revision`, `severity`, `limit`, `since`, `until`, `query`, `page_token`.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.freshness import LIVE
from google.agents.cli.hub.runner import name_param, resource_param

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = LIVE.lasting(10)
NAMES = ("env", "project", "region", "catalog_project", "revision", "severity", "limit")
TEXTS = ("since", "until", "query", "page_token")


def get_agent_logs(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    flags = request.query_flags(NAMES, TEXTS, renames={"env": "environment"})
    resource_vals = request.query.get("resource")
    if resource_vals:
        flags += ["--resource", resource_param(resource_vals[0], "resource")]
    args = ["deployments", "logs", "--agent", agent, *flags, "--json"]
    return request.run_cli_for_agent(agent, args, FRESHNESS)


ROUTE = Route("GET", "/agents/{agent}/logs", get_agent_logs)
