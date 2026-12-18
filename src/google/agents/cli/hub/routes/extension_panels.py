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

"""GET /api/v1/extensions/{extension}/panels: an extension's own pages (route 19x).

Wraps `agents-cli hub panels --extension EXTENSION [--panel PANEL_ID] --json`
(`extension-panels/v1`): the `builder` and `manager` pages a user-scope
extension's `hub.<name>.panels` hook lists with `--scope extension`, with no
agent or fleet behind them. ACC draws them as tabs on the extension's page,
before its Agents tab, and reads an `overview: true` one for its Home module.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import ExtensionPanelsOp
from google.agents.cli.hub.freshness import CATALOG
from google.agents.cli.hub.owners import route_extension_freshness
from google.agents.cli.hub.runner import ExtensionScope, RunPlan, name_param

# Reused per person, then served stale while it refreshes; `?refresh=1` skips it.
FRESHNESS = CATALOG


def extension_panels_response(
    request: ApiRequest,
    extension: str,
    panel: str | None = None,
) -> ApiResponse:
    """Run `hub panels --extension` in user scope; shared with route 20x."""
    op = ExtensionPanelsOp(extension=extension, panel=panel)
    plan = RunPlan(request.context.project_dir, ExtensionScope.USER)
    freshness = route_extension_freshness(
        FRESHNESS,
        request.context.user_config_dir,
        hook="panels",
        extension=extension,
    )
    return request.run_op(op, freshness, plan=plan)


def get_extension_panels(request: ApiRequest) -> ApiResponse:
    extension = name_param(request.params["extension"], "extension")
    return extension_panels_response(request, extension)


ROUTE = Route("GET", "/extensions/{extension}/panels", get_extension_panels)
