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

"""GET /api/v1/agents: the fleet as `agents-list/v1` (route 1).

Wraps `agents-cli hub agents list --json`: the agents in ACC, in every region
their records and the local repos name, plus global; the UI filters by region.
`?unlisted=1` adds `--unlisted`: registry entries without the marker, in every
Agent Registry location, and Cloud Run services that look like agents, as
`unlisted` rows; that read is slow, so it is kept longer. `?all=1` adds
`--all`: those and the project's other services, marked `other_service`.
`?extensions=0` adds `--no-extensions`, the rows without the extension hooks'
(much faster), so the UI can show them before the full read; it answers with
this person's kept full read when there is one. `?stream=1` runs the command with `--events jsonl` and
answers NDJSON: a `rows` line per source as it finishes, then the `result`
(`agents-list-events/v1`); only the result is kept, and a kept one answers alone.
"""

from __future__ import annotations

from dataclasses import replace

from google.agents.cli.hub.api import (
    AGENTS_LIST_COMMAND,
    ApiRequest,
    ApiResponse,
    Route,
    cli_response,
)
from google.agents.cli.hub.executor import AgentsListOp
from google.agents.cli.hub.freshness import CATALOG

# The read takes 10 s or more against a real project: reused, then served stale
# while a background run replaces it, here and on the team instance.
# `?refresh=1` lists again now; a job ending or an action running drops it.
FRESHNESS = CATALOG
# The unlisted read lists every Agent Registry location (about 50), so it is
# kept longer; a person asks for it only to see what is not in ACC.
UNLISTED_FRESHNESS = CATALOG.lasting(300)
COMMAND = (*AGENTS_LIST_COMMAND, "--json")


def get_agents(request: ApiRequest) -> ApiResponse:
    show_all = request.query.get("all", [""])[0] in ("1", "true")
    unlisted = request.query.get("unlisted", [""])[0] in ("1", "true")
    lifecycle = request.query.get("lifecycle", [""])[0] in ("1", "true")
    extensions_off = request.query.get("extensions", [""])[0] in ("0", "false")
    freshness = UNLISTED_FRESHNESS if unlisted or show_all else FRESHNESS
    op = AgentsListOp(
        include_all=show_all,
        include_unlisted=unlisted,
        with_lifecycle=lifecycle,
        extension_rows=not extensions_off,
    )
    if request.query.get("stream", [""])[0] in ("1", "true"):
        return request.stream_op(op, freshness)
    if extensions_off and not request.is_refresh:
        full_op = replace(op, extension_rows=True)
        kept = request.peek_op(full_op)
        if kept is not None:
            return cli_response(full_op.to_argv(), kept)
    return request.run_op(op, freshness)


ROUTE = Route("GET", "/agents", get_agents, warm=True, warm_leader=True)
