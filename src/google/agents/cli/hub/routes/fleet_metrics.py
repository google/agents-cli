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

"""GET /api/v1/fleet/metrics: fleet rollups with basis and coverage.

Wraps `agents-cli hub fleet-metrics --range R [--agent A ...] --json`
(`fleet-metrics/v1`), 7d by default. Query keys: `range`, `agent`
(repeatable, at most 200; the UI sends larger fleets in parts), and
`project`, `catalog_project` passed on as flags.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import FleetMetricsOp
from google.agents.cli.hub.fleet_metrics import DEFAULT_RANGE, MAX_AGENTS, RANGES
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.runner import ParamError, name_param

# A dashboard read: reused a minute per person, then served stale while it refreshes.
FRESHNESS = ACTIVITY.lasting(60)


def get_fleet_metrics(request: ApiRequest) -> ApiResponse:
    range_id = request.query.get("range", [DEFAULT_RANGE])[0] or DEFAULT_RANGE
    if range_id not in RANGES:
        raise ParamError(f"range must be one of {', '.join(RANGES)}.")
    agents = tuple(
        sorted({name_param(a, "agent") for a in request.query.get("agent", [])})
    )
    if len(agents) > MAX_AGENTS:
        raise ParamError(f"Send at most {MAX_AGENTS} agents per request.")
    op = FleetMetricsOp(
        range_id=range_id,
        agents=agents,
        project=request.query_name("project"),
        catalog_project=request.query_name("catalog_project"),
    )
    return request.run_op(op, FRESHNESS)


ROUTE = Route("GET", "/fleet/metrics", get_fleet_metrics, warm=True)
