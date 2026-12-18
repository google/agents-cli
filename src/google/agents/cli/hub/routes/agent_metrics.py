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

"""GET /api/v1/agents/{agent}/metrics: an environment's Cloud Monitoring metrics (route 9b, #142).

Wraps `agents-cli deployments metrics --agent AGENT ... --json`.
Query keys passed on as flags: `env`, `project`, `region`, `catalog_project`, `range`, `revision`,
plus `target` when it names a core target. Extension targets (`is_extension_target(target)`) return
an empty 200 `deployment-metrics/v1` document without invoking core's catalog command.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import AgentMetricsOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.record_check import TARGETS, is_extension_target
from google.agents.cli.hub.runner import (
    ParamError,
    name_param,
    resource_param,
    text_param,
)

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = ACTIVITY.lasting(60)
_RANGES = ("1h", "6h", "1d", "7d", "30d")


def _unmeasured_response(
    *,
    agent: str,
    env: str | None,
    range_id: str,
    note: str,
) -> ApiResponse:
    from google.agents.cli.deployments._cloud_monitoring import (
        empty_deployment_metrics_doc,
        resolve_metrics_window,
    )

    window = resolve_metrics_window(range_id)
    doc = empty_deployment_metrics_doc(
        agent=agent,
        env=env,
        window=window,
        notes=[note],
    )
    return ApiResponse(200, doc)


def get_agent_metrics(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    raw_range = request.query.get("range", [""])[0]
    if raw_range and raw_range not in _RANGES:
        raise ParamError("range must be 1h, 6h, 1d, 7d or 30d.")
    range_id = raw_range or "1d"

    raw_env = request.query.get("env", [""])[0]
    env = name_param(raw_env, "env") if raw_env else None

    raw_fleet = request.query.get("fleet", [""])[0]
    if raw_fleet:
        text_param(raw_fleet, "fleet")

    raw_target = request.query.get("target", [""])[0]
    if raw_target:
        target = name_param(raw_target, "target")
        if is_extension_target(target):
            return _unmeasured_response(
                agent=agent,
                env=env,
                range_id=range_id,
                note=f"Cloud Monitoring metrics do not apply to extension target '{target}'.",
            )
        if target == "local":
            return _unmeasured_response(
                agent=agent,
                env=env or "local",
                range_id=range_id,
                note="Cloud Monitoring metrics apply to deployed Cloud Run and Agent Runtime environments, not local runs.",
            )
        if target == "none":
            return _unmeasured_response(
                agent=agent,
                env=env,
                range_id=range_id,
                note=f"Agent '{agent}' has no endpoint, so Cloud Monitoring metrics do not apply.",
            )
        if target not in TARGETS:
            raise ParamError(f"Unknown target '{target}'.")

    if env == "local":
        return _unmeasured_response(
            agent=agent,
            env="local",
            range_id=range_id,
            note="Cloud Monitoring metrics apply to deployed Cloud Run and Agent Runtime environments, not local runs.",
        )

    resource_vals = request.query.get("resource")
    parsed_resource = (
        resource_param(resource_vals[0], "resource") if resource_vals else None
    )
    op = AgentMetricsOp(
        agent=agent,
        env=request.query_name("env"),
        project=request.query_name("project"),
        region=request.query_name("region"),
        catalog_project=request.query_name("catalog_project"),
        resource=parsed_resource,
        range_id=request.query_name("range"),
        revision=request.query_name("revision"),
        target=name_param(raw_target, "target") if raw_target else None,
    )
    return request.run_op(op, FRESHNESS, plan=request.agent_plan(agent))


ROUTE = Route("GET", "/agents/{agent}/metrics", get_agent_metrics)
