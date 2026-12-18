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

"""GET /api/v1/agents/{agent}/traces/series: an environment's turns per time bucket (#155).

Wraps `agents-cli deployments trace-series --agent AGENT ... --json`.
Query keys passed on as flags: `env`, `project`, `region`, `catalog_project`, `billing_project`, `bucket`, `align`, `since`, `until` (plus `target` and `fleet` for extension-owned targets).
The server prefers this literal path over `/traces/{trace_id}`, so `series` is never read as a trace id.
"""

from __future__ import annotations

from dataclasses import replace

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import AgentTraceSeriesOp
from google.agents.cli.hub.freshness import ACTIVITY, UNCACHED
from google.agents.cli.hub.record_check import is_extension_target
from google.agents.cli.hub.runner import ExtensionScope, name_param, resource_param
from google.agents.cli.hub.trace_source import local_env_read

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = ACTIVITY.lasting(60)
NAMES = (
    "env",
    "project",
    "region",
    "catalog_project",
    "billing_project",
    "bucket",
    "align",
)
TEXTS = ("since", "until")


def get_agent_trace_series(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    local, refused = local_env_read(request)
    if refused:
        return refused
    resource_vals = request.query.get("resource")
    parsed_resource = (
        resource_param(resource_vals[0], "resource") if resource_vals else None
    )
    target = request.query.get("target", [""])[0]
    if is_extension_target(target):
        flags = [
            *request.query_flags(NAMES, TEXTS, renames={"env": "environment"}),
            *(["--resource", parsed_resource] if parsed_resource else []),
            *request.query_flags(("target",), ("fleet",)),
        ]
        args = ["deployments", "trace-series", "--agent", agent, *flags, "--json"]
        plan = replace(request.agent_plan(agent), scope=ExtensionScope.USER)
        return request.run_cli(args, FRESHNESS, plan=plan)
    op = AgentTraceSeriesOp(
        agent=agent,
        env=request.query_name("env"),
        project=request.query_name("project"),
        region=request.query_name("region"),
        catalog_project=request.query_name("catalog_project"),
        resource=parsed_resource,
        billing_project=request.query_name("billing_project"),
        bucket=request.query_name("bucket"),
        align=request.query_name("align"),
        since=request.query_text("since"),
        until=request.query_text("until"),
    )
    return request.run_op(
        op,
        UNCACHED if local else FRESHNESS,
        plan=request.agent_plan(agent),
    )


ROUTE = Route("GET", "/agents/{agent}/traces/series", get_agent_trace_series)
