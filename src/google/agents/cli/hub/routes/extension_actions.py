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

"""GET /api/v1/extensions/{extension}/actions: local actions for an extension's own pages.

Wraps `agents-cli hub actions --extension EXTENSION --json` (`agent-actions/v1`):
runs the user-scope extension's `hub.<name>.actions` hook with `--scope extension`
on the local hub only, with no agent or fleet behind it.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import ExtensionActionsOp
from google.agents.cli.hub.freshness import LIVE
from google.agents.cli.hub.owners import route_extension_freshness
from google.agents.cli.hub.runner import ExtensionScope, RunPlan, name_param

FRESHNESS = LIVE


def get_extension_actions(request: ApiRequest) -> ApiResponse:
    extension = name_param(request.params["extension"], "extension")
    plan = RunPlan(request.context.project_dir, ExtensionScope.USER)
    freshness = route_extension_freshness(
        FRESHNESS,
        request.context.user_config_dir,
        hook="actions",
        extension=extension,
    )
    return request.run_op(
        ExtensionActionsOp(extension=extension),
        freshness,
        plan=plan,
    )


ROUTE = Route("GET", "/extensions/{extension}/actions", get_extension_actions)
