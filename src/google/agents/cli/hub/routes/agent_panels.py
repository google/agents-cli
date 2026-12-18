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

"""GET /api/v1/agents/{agent}/panels: the agent's extension panels (route 19).

Wraps `agents-cli hub panels --agent AGENT --json` (`agent-panels/v1`). Query
keys passed on as flags: `target` and `fleet`, as the row names them (route 20 also `item`). Panels
come from the user-scope extension that owns the row's target and any
user-scope extension declaring `bindings` + `panels` that binds the agent, so
the run is in user scope wherever the agent's repo is.
"""

from __future__ import annotations

from dataclasses import replace

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import PanelsOp
from google.agents.cli.hub.freshness import CATALOG
from google.agents.cli.hub.owners import route_extension_freshness
from google.agents.cli.hub.runner import ExtensionScope, name_param

# Reused per person, then served stale while it refreshes; `?refresh=1` skips it.
FRESHNESS = CATALOG


def panels_response(
    request: ApiRequest,
    agent: str,
    panel: str | None = None,
    item: str | None = None,
) -> ApiResponse:
    """Run `hub panels` for the row in user scope; shared with route 20."""
    target = request.query_name("target")
    op = PanelsOp(
        agent=agent,
        target=target,
        fleet=request.query_text("fleet"),
        panel=panel,
        item=item,
    )
    plan = replace(request.agent_plan(agent), scope=ExtensionScope.USER)
    freshness = route_extension_freshness(
        FRESHNESS,
        request.context.user_config_dir,
        hook="panels",
        target=target,
    )
    return request.run_op(op, freshness, plan=plan)


def get_agent_panels(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    return panels_response(request, agent)


ROUTE = Route("GET", "/agents/{agent}/panels", get_agent_panels)
