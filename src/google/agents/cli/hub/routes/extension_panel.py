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

"""GET /api/v1/extensions/{extension}/panels/{panel_id}: one of an extension's own pages (route 20x).

Wraps `agents-cli hub panels --extension EXTENSION --panel PANEL_ID --json`
(`extension-panels/v1` with `panel` set), as route 19x lists them.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.panels import panel_id_param
from google.agents.cli.hub.routes.extension_panels import extension_panels_response
from google.agents.cli.hub.runner import name_param


def get_extension_panel(request: ApiRequest) -> ApiResponse:
    extension = name_param(request.params["extension"], "extension")
    panel_id = panel_id_param(request.params["panel_id"])
    return extension_panels_response(request, extension, panel=panel_id)


ROUTE = Route("GET", "/extensions/{extension}/panels/{panel_id}", get_extension_panel)
