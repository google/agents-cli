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

"""GET /api/v1/extensions/{extension}/settings: extension settings and resolved values (route 24)."""

from __future__ import annotations

from google.agents.cli.extension._settings import (
    SettingValidationError,
    validate_extension_id,
)
from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    cli_response,
)
from google.agents.cli.hub.runner import ParamError, name_param


def get_extension_settings(request: ApiRequest) -> ApiResponse:
    extension = name_param(request.params["extension"], "extension")
    try:
        validate_extension_id(extension)
    except SettingValidationError as e:
        raise ParamError(str(e)) from e

    flags = request.query_flags(("agent",), ("fleet",))
    agent_values = request.query.get("agent")
    plan = (
        request.agent_plan(agent_values[0])
        if agent_values
        else request.context.fleet_plan()
    )
    args = ["extension", "config", "list", extension, *flags, "--json"]
    result = request.read_cli(args, plan=plan)
    return cli_response(args, result, usage_message="Invalid extension settings query.")


ROUTE = Route("GET", "/extensions/{extension}/settings", get_extension_settings)
