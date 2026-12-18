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

"""GET /api/v1/signals/detail: on-demand vulnerability details for one signal (route 27b)."""

from __future__ import annotations

from dataclasses import replace

from google.agents.cli._text import CONTROL_CHARS
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import SignalDetailOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.runner import ExtensionScope, ParamError, name_param

FRESHNESS = ACTIVITY.lasting(60)
MAX_SIGNAL_ID = 300


def get_signal_detail(request: ApiRequest) -> ApiResponse:
    raw_ids = request.query.get("id", [])
    signal_id = raw_ids[0].strip() if raw_ids and isinstance(raw_ids[0], str) else ""
    if not 1 <= len(signal_id) <= MAX_SIGNAL_ID or CONTROL_CHARS.search(signal_id):
        raise ParamError(f"id must be 1 to {MAX_SIGNAL_ID} characters of text.")
    raw_agent = request.query.get("agent", [None])[0]
    agent = name_param(raw_agent, "agent") if raw_agent is not None else None
    project = request.query_name("project")
    catalog_project = request.query_name("catalog_project")
    user_plan = replace(request.context.fleet_plan(), scope=ExtensionScope.USER)
    op = SignalDetailOp(
        signal_id=signal_id,
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        refresh=request.is_refresh,
    )
    return request.run_op(op, FRESHNESS, plan=user_plan)


ROUTE = Route("GET", "/signals/detail", get_signal_detail)
