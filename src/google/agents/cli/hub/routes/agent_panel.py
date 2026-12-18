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

"""GET /api/v1/agents/{agent}/panels/{panel_id}: one extension panel (route 20).

Wraps `agents-cli hub panels --agent AGENT --panel PANEL_ID --json`
(`agent-panels/v1` with `panel` set). Query keys as route 19: `target`, `fleet`; plus `item`, the key of one item of the
panel (an opaque id, as a trace id), passed on as `--item`.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.panels import panel_id_param
from google.agents.cli.hub.routes.agent_panels import panels_response
from google.agents.cli.hub.runner import id_param, name_param


def get_agent_panel(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    panel_id = panel_id_param(request.params["panel_id"])
    items = request.query.get("item")
    # An empty item query value names no item, so the panel itself is read.
    item = id_param(items[0], "item") if items and items[0] else None
    return panels_response(request, agent, panel=panel_id, item=item)


ROUTE = Route("GET", "/agents/{agent}/panels/{panel_id}", get_agent_panel)
