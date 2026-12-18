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

"""GET /api/v1/agents/{agent}/traces: an environment's trace list (route 7).

Wraps `agents-cli deployments traces --agent AGENT ... --json`.
Query keys passed on as flags: `env`, `project`, `region`, `catalog_project`, `billing_project`, `limit`, `since`, `until`, `page_token`, `search`, `session`, `atif`.
"""

from __future__ import annotations

from collections.abc import Sequence

from google.agents.cli.deployments._trajectory_store import (
    DEFAULT_TRACE_LIMIT,
    filter_trace_doc_by_session,
)
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import AgentTracesOp
from google.agents.cli.hub.freshness import ACTIVITY, UNCACHED
from google.agents.cli.hub.record_check import is_extension_target
from google.agents.cli.hub.runner import CliResult, RunPlan, name_param, resource_param
from google.agents.cli.hub.trace_source import (
    TRACE_BUSY_ERROR_CODE,
    atif_flags,
    local_env_read,
    traces_response,
)

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = ACTIVITY.lasting(30)
NAMES = ("env", "project", "region", "catalog_project", "billing_project", "limit")
TEXTS = ("since", "until", "page_token", "search", "session")
# How long an uncached core trace-list read waits for a per-person slot before answering 429.
WAIT_SECONDS = 10.0
_BUSY = "Too many trace reads at once; try again shortly."


def get_agent_traces(request: ApiRequest) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    env = request.query_name("env")
    project = request.query_name("project")
    region = request.query_name("region")
    catalog_project = request.query_name("catalog_project")
    resource_vals = request.query.get("resource")
    parsed_resource = (
        resource_param(resource_vals[0], "resource") if resource_vals else None
    )
    billing_project = request.query_name("billing_project")
    raw_limit = request.query_name("limit")
    since = request.query_text("since")
    until = request.query_text("until")
    page_token = request.query_text("page_token")
    search = request.query_text("search")
    session = request.query_text("session")
    atif_flag = atif_flags(request)
    atif_value = atif_flag[1] if len(atif_flag) == 2 else None
    owner = request.query_flags(("limit",), ("since", "until"))
    local, refused = local_env_read(request)
    if refused:
        return refused
    parsed_limit: int | None = None
    if raw_limit is not None and raw_limit.isdigit() and 1 <= int(raw_limit) <= 200:
        parsed_limit = int(raw_limit)
    op: AgentTracesOp | None = (
        AgentTracesOp(
            agent=agent,
            env=env,
            project=project,
            region=region,
            catalog_project=catalog_project,
            resource=parsed_resource,
            billing_project=billing_project,
            limit=parsed_limit,
            since=since,
            until=until,
            page_token=page_token,
            search=search,
            session=session,
            atif=atif_value,
        )
        if raw_limit is None or parsed_limit is not None
        else None
    )
    if op is not None:
        args = list(op.to_argv())
    else:
        flags = [
            *request.query_flags(NAMES, TEXTS, renames={"env": "environment"}),
            *(["--resource", parsed_resource] if parsed_resource else []),
            *atif_flag,
        ]
        args = ["deployments", "traces", "--agent", agent, *flags, "--json"]
    env_value = env or ""
    if local:
        # Local files change with each turn: a turn shows in the list as soon as it ends.
        return traces_response(
            request,
            agent,
            core=args,
            owner=owner,
            freshness=UNCACHED,
            core_runner=(
                (lambda _a, plan: request.context.executor.run_op(op, plan))
                if op is not None
                else None
            ),
        )
    slots = request.context.trace_list_semaphore()

    # Only an uncached core read takes a per-person slot: cache hits, joined reads and extension hooks bypass it.
    def run_bounded(args: Sequence[str], plan: RunPlan) -> CliResult:
        if not slots.acquire(timeout=WAIT_SECONDS):
            return CliResult(1, error=_BUSY, error_code=TRACE_BUSY_ERROR_CODE)
        try:
            if op is not None:
                return request.context.executor.run_op(op, plan)
            return request.context.executor.run(args, plan)
        finally:
            slots.release()

    is_extension = is_extension_target(request.query.get("target", [""])[0])
    derive = (
        (
            lambda doc: filter_trace_doc_by_session(
                doc, session, limit=parsed_limit or DEFAULT_TRACE_LIMIT
            )
        )
        if (session and is_extension)
        else None
    )
    return traces_response(
        request,
        agent,
        core=args,
        owner=owner,
        freshness=FRESHNESS,
        derive=derive,
        core_runner=run_bounded,
        missing_catalog_env=env_value,
    )


ROUTE = Route("GET", "/agents/{agent}/traces", get_agent_traces)
