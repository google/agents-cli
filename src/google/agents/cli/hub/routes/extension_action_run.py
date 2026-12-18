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

"""POST /api/v1/extensions/{extension}/actions/{action}: run a local extension-scoped action.

Wraps `agents-cli hub actions run ACTION --extension EXTENSION --json`
(`agent-action-result/v1`). Runs only on the local hub; remote team instances
refuse with 403 `writes_refused` so nothing leaves the user's machine.
"""

from __future__ import annotations

from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    error_response,
)
from google.agents.cli.hub.routes.agent_action_run import _body, _by_outcome
from google.agents.cli.hub.runner import ExtensionScope, RunPlan, name_param


def post_extension_action(request: ApiRequest) -> ApiResponse:
    if request.context.host != "local":
        return error_response(
            403,
            "writes_refused",
            "Extension actions run only on the local hub.",
        )
    params, confirmed = _body(request.json_body())
    extension = name_param(request.params["extension"], "extension")
    action = name_param(request.params["action"], "action")
    args = ["hub", "actions", "run", action, "--extension", extension]
    for key, value in params.items():
        args += ["--param", f"{key}={value}"]
    if confirmed:
        args.append("--confirmed")
    plan = RunPlan(request.context.project_dir, ExtensionScope.USER)
    response = request.run_cli([*args, "--json"], plan=plan)
    request.context.invalidate_write("action-run")
    if response.status != 200:
        return response
    return _by_outcome(response.body)


ROUTE = Route("POST", "/extensions/{extension}/actions/{action}", post_extension_action)
