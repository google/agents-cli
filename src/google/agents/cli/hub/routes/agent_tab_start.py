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

"""POST /api/v1/agents/{agent}/tabs/{extension}/{tab}/start: start a tab (route 14).

Wraps `agents-cli hub tabs start EXTENSION/TAB --agent AGENT --json`
(`tab-start/v1`). Local only: the team instance answers `403 writes_refused`.
Query keys passed on as flags: `target`, `driver`.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.runner import name_param

NAMES = ("target", "driver")


def post_agent_tab_start(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal
    agent = name_param(request.params["agent"], "agent")
    extension = name_param(request.params["extension"], "extension")
    tab = name_param(request.params["tab"], "tab")
    flags = request.query_flags(NAMES)
    args = [
        "hub",
        "tabs",
        "start",
        f"{extension}/{tab}",
        "--agent",
        agent,
        *flags,
        "--json",
    ]
    return request.run_cli_for_agent(agent, args)


ROUTE = Route(
    "POST", "/agents/{agent}/tabs/{extension}/{tab}/start", post_agent_tab_start
)
