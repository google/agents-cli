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

"""GET /api/v1/agents/{agent}/traces/{trace_id}: one trace as an ATIF document (route 8).

Wraps `agents-cli deployments trace TRACE_ID --agent AGENT ... --json`.
Query keys passed on as flags: `env`, `project`, `region`, `catalog_project`, `billing_project`, `atif`
(`2`, the default, serves ATIF 2.0 for BigQuery, local, GCS, file and extension documents; `1` keeps 1.x un-upgraded for legacy readers).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli.deployments._local_traces import LOCAL_ENV, find_session_file
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.freshness import ACTIVITY, UNCACHED
from google.agents.cli.hub.runner import id_param, name_param
from google.agents.cli.hub.trace_source import (
    atif_flags,
    local_env_read,
    traces_response,
)

# Read results are reused this long; `?refresh=1` skips the cache.
FRESHNESS = ACTIVITY.lasting(300)
# A bigger document is not kept in the hub's memory (the CLI keeps closed sessions on disk).
MAX_CACHE_BYTES = 4 * 1024 * 1024
NAMES = ("env", "project", "region", "catalog_project", "billing_project")
TEXTS = ()
# `?refresh=1` also makes the CLI skip its kept trajectories, not just the hub's cache.
REFRESH_ARGS = ("--refresh",)
_TARGET_KEYS = (*NAMES, "target")


def _implicit_local_repo(request: ApiRequest, agent: str) -> Path | None:
    """The local repo root when a local hub gets a trace read with no env/target qualifiers."""
    if request.context.host != "local":
        return None
    if any(request.query.get(key, [""])[0] for key in _TARGET_KEYS):
        return None
    found = scan_local_workspace(
        request.context.project_dir, request.context.user_config_dir
    ).find(agent, request.repo)
    return found.root if found is not None else None


def trace_response(
    request: ApiRequest, derive: Callable[[dict[str, Any]], dict[str, Any]] | None = None
) -> ApiResponse:
    """Route 8's read; the outline and steps routes pass `derive` to slice the same document."""
    agent = name_param(request.params["agent"], "agent")
    trace_id = id_param(request.params["trace_id"], "trace_id")
    local, refused = local_env_read(request)
    if refused:
        return refused
    flags = [
        *request.query_flags(NAMES, TEXTS, renames={"env": "environment"}),
        *atif_flags(request),
    ]
    local_root = None if local else _implicit_local_repo(request, agent)
    if local_root is not None and find_session_file(local_root, trace_id) is not None:
        # Unqualified request for a session on local disk: read it locally instead of failing deployment resolution.
        flags = ["--environment", LOCAL_ENV, *flags]
        local = True
    args = ["deployments", "trace", trace_id, "--agent", agent, *flags, "--json"]
    # A local session file grows with each turn: never reuse an earlier read.
    return traces_response(
        request,
        agent,
        core=args,
        owner=["--trace-id", trace_id, *atif_flags(request)],
        freshness=UNCACHED if local else FRESHNESS,
        max_cache_bytes=MAX_CACHE_BYTES,
        refresh_args=REFRESH_ARGS,
        derive=derive,
        local_missing_trace_id=trace_id
        if (not local and local_root is not None)
        else None,
    )


def get_agent_trace(request: ApiRequest) -> ApiResponse:
    return trace_response(request)


ROUTE = Route("GET", "/agents/{agent}/traces/{trace_id}", get_agent_trace)
