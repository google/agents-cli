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

"""GET /api/v1/agents/{agent}/tabs: the agent's extension tabs (route 13).

Wraps `agents-cli hub tabs --agent AGENT --json` (`agent-tabs/v1`): the
command runs the extensions' tabs hooks and resolves `replaces`.
Query keys passed on as flags: `target`, `driver`, and `fleet` for a fleet-backed row.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import TabsOp
from google.agents.cli.hub.freshness import CATALOG
from google.agents.cli.hub.owners import route_extension_freshness
from google.agents.cli.hub.runner import name_param

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = CATALOG


def get_agent_tabs(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    target = request.query_name("target")
    op = TabsOp(
        agent=agent,
        target=target,
        driver=request.query_name("driver"),
        fleet=request.query_text("fleet"),
    )
    freshness = route_extension_freshness(
        FRESHNESS,
        request.context.user_config_dir,
        hook="tabs",
        target=target,
    )
    return request.run_op(op, freshness, plan=request.agent_plan(agent))


ROUTE = Route("GET", "/agents/{agent}/tabs", get_agent_tabs)
