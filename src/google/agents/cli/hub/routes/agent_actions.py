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

"""GET /api/v1/agents/{agent}/actions: what the person can do to the agent (route 17).

Wraps `agents-cli hub actions --agent AGENT --json` (`agent-actions/v1`): the
command runs the extensions' actions hooks for the row. Query keys passed on as
flags: `target` and `fleet`, the row's target and the fleet it names. Actions
come from user-scope extensions only, with the repo as the working folder (see
`agent_action_run.py`). On the team instance only the owner of the row's
extension target is asked, as the person, if the admin passes it the person's
ID token, and only the actions it marks `"remote": true` are kept; otherwise the
list is empty with a note saying why (`hub/actions.py`).
"""

from __future__ import annotations

from dataclasses import replace

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import ActionsOp
from google.agents.cli.hub.freshness import LIVE
from google.agents.cli.hub.owners import route_extension_freshness
from google.agents.cli.hub.runner import ExtensionScope, ParamError, name_param

# A row's state changes as actions run; `?refresh=1` skips the cache.
FRESHNESS = LIVE


def get_agent_actions(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    target, fleet = _row_target_and_fleet(request)
    plan = replace(request.agent_plan(agent), scope=ExtensionScope.USER)
    freshness = route_extension_freshness(
        FRESHNESS,
        request.context.user_config_dir,
        hook="actions",
        target=target,
    )
    return request.run_op(
        ActionsOp(agent=agent, target=target, fleet=fleet),
        freshness,
        plan=plan,
    )


def _row_target_and_fleet(request: ApiRequest) -> tuple[str | None, str | None]:
    # Only the owner of the row's target gets the fleet, so a fleet with no target
    # is refused instead of being dropped.
    if request.query.get("fleet") and not request.query.get("target"):
        raise ParamError(
            "fleet needs target: send the row's target with its fleet, so the "
            "fleet reaches the extension that owns the row."
        )
    return request.query_name("target"), request.query_text("fleet")


def row_flags(request: ApiRequest) -> list[str]:
    """`--target` and `--fleet` as the row names them; shared with route 18."""
    target, fleet = _row_target_and_fleet(request)
    flags: list[str] = []
    if target is not None:
        flags += ["--target", target]
    if fleet is not None:
        flags += ["--fleet", fleet]
    return flags


ROUTE = Route("GET", "/agents/{agent}/actions", get_agent_actions)
