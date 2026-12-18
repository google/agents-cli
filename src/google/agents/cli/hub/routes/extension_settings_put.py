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

"""PUT /api/v1/extensions/{extension}/settings: write one scoped extension setting (route 25)."""

from __future__ import annotations

import json
import math
from typing import Any

from google.agents.cli.extension._settings import (
    SETTING_SCOPES,
    SettingValidationError,
    validate_extension_id,
    validate_setting_key,
)
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, cli_response
from google.agents.cli.hub.runner import ParamError, name_param

_SCOPES = frozenset(SETTING_SCOPES)
_ALLOWED_FIELDS = frozenset({"key", "value", "scope", "agent"})


def put_extension_settings(request: ApiRequest) -> ApiResponse:
    refused = request.refuse_writes()
    if refused is not None:
        return refused
    extension = name_param(request.params["extension"], "extension")
    try:
        validate_extension_id(extension)
    except SettingValidationError as e:
        raise ParamError(str(e)) from e

    body = request.json_body()
    unknown = sorted(set(body) - _ALLOWED_FIELDS)
    if unknown:
        raise ParamError(f"Unknown setting field(s): {', '.join(unknown)}.")
    for required in ("key", "scope", "value"):
        if required not in body:
            raise ParamError(f"{required} is required.")

    raw_key = body["key"]
    if not isinstance(raw_key, str) or not raw_key:
        raise ParamError("key must be a non-empty string.")
    try:
        key = validate_setting_key(raw_key)
    except SettingValidationError as e:
        raise ParamError(str(e)) from e

    scope = body["scope"]
    if not isinstance(scope, str) or scope not in _SCOPES:
        raise ParamError(f"scope must be one of {', '.join(sorted(_SCOPES))}.")

    raw_agent = body.get("agent")
    agent: str | None = None
    if scope == "agent":
        if not isinstance(raw_agent, str) or not raw_agent:
            raise ParamError("agent is required when scope is 'agent'.")
        agent = name_param(raw_agent, "agent")
    elif raw_agent is not None:
        raise ParamError("agent is only valid when scope is 'agent'.")

    value = body["value"]
    args = ["extension", "config", "set", extension, key, "--scope", scope]
    if agent is not None:
        args.extend(["--agent", agent])
    if value is None:
        args.append("--unset")
    else:
        _validate_body_value(value)
        args.extend(["--value-json", json.dumps(value)])
    args.append("--json")

    plan = (
        request.agent_plan(agent) if agent is not None else request.context.fleet_plan()
    )
    result = request.read_cli(args, plan=plan)
    if result.timed_out or result.returncode != 0:
        return cli_response(
            args,
            result,
            command_label="agents-cli extension config set",
            usage_message="Invalid extension setting.",
        )
    # `read_cli` runs with AGENTS_CLI_ACC=0, so invalidate here from the write table.
    request.context.invalidate_write(
        "extension-settings",
        agents=(agent,) if agent is not None else (),
    )
    return ApiResponse(200, result.payload)


def _validate_body_value(value: Any) -> None:
    if isinstance(value, (bool, str)):
        return
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ParamError("value must be a finite number.")
        return
    if isinstance(value, list):
        if any(not isinstance(item, str) or not item for item in value):
            raise ParamError("value list items must be non-empty strings.")
        return
    raise ParamError("value must be a string, number, boolean, string array, or null.")


ROUTE = Route("PUT", "/extensions/{extension}/settings", put_extension_settings)
