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

"""GET /api/v1/signals: the signals/v1 feed, or one view of it (route 27).

Wraps `agents-cli hub signals --json`, kept 60 seconds per person (the read
cache keys by person). Query `view`, `agent` and `category` (both repeatable),
`state`, `project` and `catalog_project`. Signals come from user-scope
extensions and core sources, so the read runs in user scope wherever the hub
started. Route 28 drops this cache when a state changes.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace

from google.agents.cli.hub.api import (
    NDJSON,
    ApiRequest,
    ApiResponse,
    Route,
    stream_response,
)
from google.agents.cli.hub.executor import SignalsOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.runner import ExtensionScope, ParamError, name_param
from google.agents.cli.hub.signals.validate import CATEGORIES, STATES
from google.agents.cli.hub.signals.views import VIEWS, ViewFilter

FRESHNESS = ACTIVITY.lasting(60)
# Command prefix route 28 drops after a state change.
SIGNALS_COMMAND = ("hub", "signals")
MAX_AGENTS = 50


def get_signals(request: ApiRequest) -> ApiResponse:
    view = request.query.get("view", ["all"])[0]
    if view not in VIEWS:
        raise ParamError(f"view must be one of {', '.join(VIEWS)}.")
    raw_agents = request.query.get("agent", [])
    if len(raw_agents) > MAX_AGENTS:
        raise ParamError(f"Ask about at most {MAX_AGENTS} agents at once.")
    agents = tuple(name_param(agent, "agent") for agent in raw_agents)
    categories: list[str] = []
    for value in request.query.get("category", []):
        if value not in CATEGORIES:
            raise ParamError(f"category must be one of {', '.join(CATEGORIES)}.")
        categories.append(value)
    states: list[str] = []
    for value in request.query.get("state", []):
        if value not in STATES:
            raise ParamError(f"state must be one of {', '.join(STATES)}.")
        states.append(value)
    project = request.query_name("project")
    catalog_project = request.query_name("catalog_project")
    stream = request.query.get("stream", [""])[0] in ("1", "true")
    user_plan = replace(request.context.fleet_plan(), scope=ExtensionScope.USER)
    # Reuse a warm `view=all` outer cache entry when available, but on a cold
    # cache run `view` directly so view-pruned producers are not polled.
    if (
        not agents
        and not categories
        and not states
        and view != "all"
        and not request.is_refresh
    ):
        all_op = SignalsOp(
            view="all",
            project=project,
            catalog_project=catalog_project,
        )
        warm_all = request.peek_op(all_op, plan=user_plan)
        if warm_all is not None and warm_all.returncode == 0:
            resp = request.run_op(all_op, FRESHNESS, plan=user_plan)
            if resp.status != 200 or not isinstance(resp.body, Mapping):
                return resp
            raw_signals = resp.body.get("signals")
            if not isinstance(raw_signals, list):
                return resp
            filtered = ViewFilter(view).apply_dicts(raw_signals)
            sliced = {**resp.body, "signals": filtered}
            if stream:
                line = json.dumps({"type": "result", "result": sliced}, allow_nan=False)
                return stream_response(NDJSON, iter([f"{line}\n".encode()]))
            return ApiResponse(resp.status, sliced, headers=resp.headers)
    op = SignalsOp(
        view=view,
        agents=agents,
        categories=tuple(categories),
        states=tuple(states),
        project=project,
        catalog_project=catalog_project,
    )
    if stream:
        return request.stream_op(op, FRESHNESS, plan=user_plan)
    return request.run_op(op, FRESHNESS, plan=user_plan)


ROUTE = Route(
    "GET",
    "/signals",
    get_signals,
    warm=True,
    warm_query=(),
)
