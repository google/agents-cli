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

"""POST /api/v1/agents/{agent}/actions/{action}/jobs: start a job action (route 18j).

Wraps `agents-cli hub actions run ACTION --agent AGENT --events jsonl` as a hub
job, for an action its hook lists with `result: job` (a long, interactive run
such as publishing an agent to a chat platform). The body is `{"params": {...},
"inputs": {...}}`, both optional: `params` are the action's own, checked as on
route 18; `inputs` are what the person typed into a step that asked for them
(`job-event-v1` `handoff` `fields`), keyed by the handoff's action. Inputs reach
the job only as `ACC_ACTION_INPUT` in its environment: never argv, the job's
files, a log or the audit. Answers `202 {"job_id"}`, `409 job_running` with the
running job's id, or `403 writes_refused` on the team instance. The job's events
are the hook's lines, read with `GET /api/v1/jobs/{id}/events`.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from google.agents.cli._text import CONTROL_CHARS
from google.agents.cli.hub.actions import ACTION_INPUT_ENV
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response
from google.agents.cli.hub.jobs import JobRunningError
from google.agents.cli.hub.routes.agent_action_run import parse_params
from google.agents.cli.hub.routes.agent_actions import row_flags
from google.agents.cli.hub.runner import (
    ExtensionScope,
    ParamError,
    name_param,
    scoped_env,
)

OPERATION = "action"
MAX_INPUT_GROUPS = 4
MAX_INPUT_FIELDS = 8
MAX_INPUT_LENGTH = 4096


def post_agent_action_job(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal
    agent = name_param(request.params["agent"], "agent")
    action = name_param(request.params["action"], "action")
    params, inputs = _body(request.json_body())
    args = ["hub", "actions", "run", action, "--agent", agent, *row_flags(request)]
    for key, value in params.items():
        args += ["--param", f"{key}={value}"]
    args += ["--events", "jsonl"]
    # Actions come from user-scope extensions only; the agent's repo stays the working folder.
    plan = replace(request.agent_plan(agent), scope=ExtensionScope.USER)
    env = scoped_env(plan)
    env.pop(ACTION_INPUT_ENV, None)
    if inputs:
        env[ACTION_INPUT_ENV] = json.dumps(inputs)
    try:
        # One job action at a time per agent so sibling actions (for example two
        # publishes) cannot write the same agent config concurrently. When the job ends,
        # JobManager's on_end invalidates JOB_END_SCOPES on HubContext.cache.
        job_id = request.context.jobs.start(agent, OPERATION, args, plan.cwd, env=env)
    except JobRunningError as e:
        return error_response(409, "job_running", str(e), job_id=e.job_id)
    return ApiResponse(202, {"job_id": job_id})


def _body(body: dict[str, Any]) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    extra = set(body) - {"params", "inputs"}
    if extra:
        raise ParamError(
            f"The body takes only params and inputs, not {', '.join(sorted(extra))}."
        )
    return parse_params(body.get("params", {})), _inputs(body.get("inputs", {}))


def _inputs(raw: Any) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict) or len(raw) > MAX_INPUT_GROUPS:
        raise ParamError(f"inputs must be an object of at most {MAX_INPUT_GROUPS} steps.")
    checked: dict[str, dict[str, str]] = {}
    for step, fields in raw.items():
        name = name_param(step, "input step")
        if not isinstance(fields, dict) or len(fields) > MAX_INPUT_FIELDS:
            raise ParamError(
                f"inputs.{name} must be an object of at most {MAX_INPUT_FIELDS} values."
            )
        checked[name] = {}
        for field, value in fields.items():
            key = name_param(field, "input field")
            # Never quote the value back: it may be a secret.
            if not isinstance(value, str) or not value or len(value) > MAX_INPUT_LENGTH:
                raise ParamError(
                    f"inputs.{name}.{key} must be text of 1 to {MAX_INPUT_LENGTH} characters."
                )
            if CONTROL_CHARS.search(value):
                raise ParamError(
                    f"inputs.{name}.{key} must not contain control characters."
                )
            checked[name][key] = value
    return checked


ROUTE = Route("POST", "/agents/{agent}/actions/{action}/jobs", post_agent_action_job)
