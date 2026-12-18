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

"""GET /api/v1/evals/summary?agent=A&agent=B: eval runs for many agents (route 11b).

Wraps `agents-cli eval runs summary --agent A --agent B ... --json`. Agents
whose rows run in the same folder with the same extensions share one command,
so the team instance starts one child for the whole fleet instead of one per
agent. The hub only concatenates the commands' `agents`, `errors` and `unread`.
Query keys passed on as flags: `project`, `catalog_project`.
"""

from __future__ import annotations

from typing import Any

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, cli_response
from google.agents.cli.hub.executor import EvalRunsSummaryOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.runner import CliResult, ParamError, RunPlan, name_param

# Home's figures and the nav's Eval dot are a dashboard: a read is reused a minute per person,
# then served stale while a background run replaces it, as the eval run reads are.
# `?refresh=1` skips the cache; a read with `unread` is never kept.
FRESHNESS = ACTIVITY.lasting(60)
# Keeps the request line well under proxy limits; the UI sends larger fleets in parts.
MAX_AGENTS = 200
# Local repos each get their own command; a few run at once.
_MAX_PARALLEL = 4
SCHEMA = "eval-runs-summary/v1"


def get_evals_summary(request: ApiRequest) -> ApiResponse:
    agents = sorted({name_param(a, "agent") for a in request.query.get("agent", [])})
    if not agents:
        raise ParamError("Send at least one agent, as ?agent=NAME.")
    if len(agents) > MAX_AGENTS:
        raise ParamError(f"Send at most {MAX_AGENTS} agents per request.")
    project = request.query_name("project")
    catalog_project = request.query_name("catalog_project")
    groups: dict[RunPlan, list[str]] = {}
    for agent in agents:
        groups.setdefault(request.context.agent_plan(agent), []).append(agent)

    items = [
        (
            EvalRunsSummaryOp(
                agents=tuple(names),
                project=project,
                catalog_project=catalog_project,
            ),
            plan,
        )
        for plan, names in groups.items()
    ]
    results = request.read_ops_parallel(items, FRESHNESS, max_workers=_MAX_PARALLEL)

    docs: list[Any] = []
    errors: list[Any] = []
    unread: list[Any] = []
    failed: tuple[tuple[str, ...], CliResult] | None = None
    for (args, result), names in zip(results, groups.values(), strict=True):
        payload = result.payload
        if result.returncode != 0 or result.timed_out or not isinstance(payload, dict):
            message = result.error or "The command did not print a JSON object."
            if failed is None:
                # A run that exited 0 without a JSON object still fails the route.
                failed = (
                    args,
                    result if result.returncode else CliResult(1, error=message),
                )
            errors += [{"agent": name, "message": message} for name in names]
            continue
        docs += payload.get("agents", [])
        errors += payload.get("errors", [])
        unread += [u for u in payload.get("unread", []) if u not in unread]
    if failed is not None and not docs:
        return cli_response(*failed)
    body: dict[str, Any] = {"schema": SCHEMA, "agents": docs, "errors": errors}
    if unread:
        body["unread"] = unread
    return ApiResponse(200, body)


ROUTE = Route("GET", "/evals/summary", get_evals_summary)
