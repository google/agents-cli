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

"""GET /api/v1/extensions/{extension}/status: extension toolbar popup status (route 22).

Wraps `agents-cli hub status --extension EXT [--fleet F] --json`
(`extension-status/v1`). Status hooks run in user scope only, cached 60 s per
person and never served stale (nor kept when `unread` is non-empty). Never run
on `GET /api/v1/session` or page load.
"""

from __future__ import annotations

from dataclasses import replace

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import ExtensionStatusOp
from google.agents.cli.hub.freshness import LIVE
from google.agents.cli.hub.owners import route_extension_freshness
from google.agents.cli.hub.runner import ExtensionScope, name_param

# A status popup shows what is true now: never served stale.
FRESHNESS = LIVE.lasting(60)


def get_extension_status(request: ApiRequest) -> ApiResponse:
    extension = name_param(request.params["extension"], "extension")
    fleet = request.query_text("fleet")
    user_plan = replace(request.context.fleet_plan(), scope=ExtensionScope.USER)
    op = ExtensionStatusOp(extension=extension, fleet=fleet)
    freshness = route_extension_freshness(
        FRESHNESS,
        request.context.user_config_dir,
        hook="status",
        extension=extension,
    )
    return request.run_op(op, freshness, plan=user_plan)


ROUTE = Route("GET", "/extensions/{extension}/status", get_extension_status)
