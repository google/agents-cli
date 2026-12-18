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

"""POST /api/v1/agents/{agent}/actions/{action}: run an action on an agent (route 18).

Wraps `agents-cli hub actions run ACTION --agent AGENT --json`
(`agent-action-result/v1`). The body is `{"params": {"name": "value"},
"confirmed": true}`, both optional. The route can't tell a free-text param from
an id, so it only bounds each value (not empty, at most 1024 characters, no
control characters); the command checks each by the rule its action lists. The command runs the action only if the
agent's own list offers it; the route stays explicit: it never asks, so the UI
confirms a destructive action first and sends `confirmed`. Query keys passed on
as flags: `target` and `fleet`.

On the team instance the command runs the action only on an extension's own
agent, as the person, when the admin passes that extension the person's ID
token and its hook marks the action `"remote": true` (`hub/actions.py`), and
needs `confirmed` for a destructive one. The team host lets the POST through
only when some extension gets the ID token and the request comes from ACC's own page
(`team/host.py`). Each call there writes one audit line (`team/audit.py`).

The result's `outcome` sets the status: `ok` 200, `refused` 403, `not_found`
404, `conflict` and `needs_update` 409, `unknown_action` and `bad_params` 400,
`failed` 502, `timeout` 504. Another person's agent is offered no action but an approval
action, for approvals the extension says the person may answer, so anything
else on it is `unknown_action`.

Actions come from user-scope extensions only: they write, and a project's own
extensions have not been added by the person. The repo stays the working folder.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from google.agents.cli._credentials import current_person
from google.agents.cli._internal_loader import load_internal
from google.agents.cli.hub.action_text import value_problem
from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    error_response,
)
from google.agents.cli.hub.routes.agent_actions import row_flags
from google.agents.cli.hub.runner import (
    ExtensionScope,
    ParamError,
    name_param,
)

logger = logging.getLogger(__name__)

MAX_PARAMS = 8
_STATUS = {
    "ok": 200,
    "refused": 403,
    "not_found": 404,
    "conflict": 409,
    "needs_update": 409,
    "unknown_action": 400,
    "bad_params": 400,
    "timeout": 504,
}
_CODES = {
    "refused": "forbidden",
    "not_found": "not_found",
    "conflict": "conflict",
    "needs_update": "needs_update",
    "unknown_action": "unknown_action",
    "bad_params": "bad_param",
    "failed": "action_failed",
    "timeout": "command_timeout",
}


def post_agent_action(request: ApiRequest) -> ApiResponse:
    if request.context.host == "local":
        params, confirmed = _body(request.json_body())
        response = _run(request, params, confirmed)
        if isinstance(response.body, dict) and "callback" in response.body:
            body = {k: v for k, v in response.body.items() if k != "callback"}
            return replace(response, body=body)
        return response
    started = time.monotonic()
    parsed_params: dict[str, str] = {}
    if current_person() is None:
        # The team host admits only a signed-in person; without one nothing acts as anyone.
        try:
            parsed_params, _ = _body(request.json_body())
        except ParamError:
            parsed_params = {}
        response = error_response(
            403, "writes_refused", "Sign in to ACC to run an action as you."
        )
        _audit(request, response, started, parsed_params)
        return response
    # Answered here, not by the server, so a refusal or a failure is audited too.
    try:
        parsed_params, confirmed = _body(request.json_body())
        response = _run(request, parsed_params, confirmed)
    except ParamError as e:
        response = error_response(400, "bad_param", str(e))
    except Exception:
        logger.exception(
            "POST /agents/%s/actions/%s failed",
            request.params.get("agent"),
            request.params.get("action"),
        )
        response = error_response(500, "internal", "The route failed. See the hub log.")
    _audit(request, response, started, parsed_params)
    return response


def _run(request: ApiRequest, params: Mapping[str, str], confirmed: bool) -> ApiResponse:
    agent = name_param(request.params["agent"], "agent")
    action = name_param(request.params["action"], "action")
    args = ["hub", "actions", "run", action, "--agent", agent, *row_flags(request)]
    for key, value in params.items():
        args += ["--param", f"{key}={value}"]
    if confirmed:
        args.append("--confirmed")
    plan = request.agent_plan(agent)
    response = request.run_cli(
        [*args, "--json"], plan=replace(plan, scope=ExtensionScope.USER)
    )
    # An action can change the fleet for every viewer (pause an actor) and this person's panels/actions.
    request.context.invalidate_write("action-run", agents=(agent,))
    if response.status != 200:
        return response
    return _by_outcome(response.body)


def _body(body: dict[str, Any]) -> tuple[dict[str, str], bool]:
    extra = set(body) - {"params", "confirmed"}
    if extra:
        raise ParamError(
            f"The body takes only params and confirmed, not {', '.join(sorted(extra))}."
        )
    confirmed = body.get("confirmed", False)
    if not isinstance(confirmed, bool):
        raise ParamError("confirmed must be true or false.")
    return parse_params(body.get("params", {})), confirmed


def parse_params(raw: Any) -> dict[str, str]:
    """An action's `params` body field, each value bounded (route 18 and its job route)."""
    if not isinstance(raw, dict) or len(raw) > MAX_PARAMS:
        raise ParamError(f"params must be an object of at most {MAX_PARAMS} values.")
    params: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(value, str):
            raise ParamError(f"params.{key} must be a string.")
        problem = value_problem(value)
        if problem:
            raise ParamError(f"params.{key} {problem}")
        params[name_param(key, "param name")] = value
    return params


def _by_outcome(result: Any) -> ApiResponse:
    outcome = result.get("outcome") if isinstance(result, dict) else None
    if outcome == "ok":
        return ApiResponse(200, result)
    if outcome not in _CODES:
        return error_response(
            502, "action_failed", "The action's hook printed no known outcome."
        )
    # The result rides along, so a caller keeps the extension and action it names.
    return ApiResponse(
        _STATUS.get(outcome, 502),
        {
            "error": {"code": _CODES[outcome], "message": result.get("message", "")},
            "result": result,
        },
    )


def _audit(
    request: ApiRequest,
    response: ApiResponse,
    started: float,
    params: Mapping[str, str],
) -> None:
    internal = load_internal()
    if internal is None:
        return
    person = current_person()
    internal.team_audit().log_action(
        person=person.email if person else "",
        agent=request.params.get("agent", ""),
        action=request.params.get("action", ""),
        target=request.query.get("target", [""])[0],
        fleet=request.query.get("fleet", [""])[0],
        outcome=_outcome(response),
        status=response.status,
        duration_ms=round((time.monotonic() - started) * 1000),
        params=list(params),
        decision=params.get("decision"),
    )


def _outcome(response: ApiResponse) -> str:
    """The result's outcome, else the error code: what the audit line calls it."""
    if response.status == 200:
        return "ok"
    body = response.body if isinstance(response.body, dict) else {}
    for key, field in (("result", "outcome"), ("error", "code")):
        part = body.get(key)
        if isinstance(part, dict) and isinstance(part.get(field), str):
            return part[field]
    return "failed"


ROUTE = Route("POST", "/agents/{agent}/actions/{action}", post_agent_action)
