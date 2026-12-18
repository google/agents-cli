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

"""GET /api/v1/extensions/{extension}/bindings: extension shape and agent bindings (route 23).

Runs the user-scope extension's `hub.<ext>.bindings` hook (`hub/bindings.py`)
and caches successful reads per person (`FRESHNESS`). Query keys passed
on as flags: `agent` and `fleet`.
"""

from __future__ import annotations

from collections.abc import Sequence

from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, cli_response
from google.agents.cli.hub.bindings import (
    read_extension_bindings,
    run_user_scope_extension_hook,
)
from google.agents.cli.hub.freshness import CATALOG
from google.agents.cli.hub.owners import route_extension_freshness
from google.agents.cli.hub.runner import CliResult, ExtensionScope, RunPlan, name_param

FRESHNESS = CATALOG


def get_extension_bindings(request: ApiRequest) -> ApiResponse:
    extension = name_param(request.params["extension"], "extension")
    flags = request.query_flags(("agent",), ("fleet",))
    agent = request.query["agent"][0] if request.query.get("agent") else None
    fleet = request.query["fleet"][0] if request.query.get("fleet") else None
    # Prefix with ("hub", "bindings") so `CacheScope.BINDINGS` invalidates every extension's read.
    args = ["hub", "bindings", extension, *flags, "--json"]
    plan = RunPlan(request.context.project_dir, ExtensionScope.USER)

    def run_bindings(args: Sequence[str], plan: RunPlan) -> CliResult:
        del args, plan
        specs = extension_set(None, request.context.user_config_dir).extensions
        result = read_extension_bindings(
            extension,
            specs,
            lambda hook_args: run_user_scope_extension_hook(
                hook_args,
                user_config_dir=request.context.user_config_dir,
            ),
            agent=agent,
            fleet=fleet,
        )
        return CliResult(0, payload=result.document())

    freshness = route_extension_freshness(
        FRESHNESS,
        request.context.user_config_dir,
        hook="bindings",
        extension=extension,
    )
    result = request.read_cli(
        args,
        freshness,
        plan=plan,
        cache_variant=str(request.context.user_config_dir),
        runner=run_bindings,
    )
    return cli_response(args, result)


ROUTE = Route("GET", "/extensions/{extension}/bindings", get_extension_bindings)
