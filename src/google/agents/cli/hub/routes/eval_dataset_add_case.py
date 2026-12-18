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

"""POST /api/v1/agents/{agent}/evals/datasets/{dataset_id}/cases: add a case from a session or trace.

Wraps `agents-cli eval dataset add-case DATASET_ID --agent AGENT ... --json`.
Accepts either `session_id` (read from the agent's local session store) or inline
`session_data` (ADK Session JSON, ADK Event list, or ATIF trajectory JSON staged to
a temporary file for `--session-file`).
Local hub only (`host: remote` answers `403 writes_refused`).
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, cli_response
from google.agents.cli.hub.runner import ParamError, id_param, name_param, text_param

_ALLOWED_FIELDS = frozenset(
    {
        "session_id",
        "session_data",
        "prompt",
        "expected_response",
        "user_id",
        "app_name",
        "case_id",
        "turns",
        "tags",
        "create",
        "format",
        "overwrite",
    }
)
_ALLOWED_FORMATS = frozenset({"agents-cli", "adk-evalset"})
_MAX_TURNS = 100
_MAX_TAGS = 20


def _validate_optional_id(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ParamError(f"{field} must be a non-empty string or null.")
    stripped = value.strip()
    if not stripped:
        return None
    return id_param(stripped, field)


def _validate_body(
    body: dict[str, Any],
) -> dict[str, Any]:
    unknown = sorted(set(body) - _ALLOWED_FIELDS)
    if unknown:
        raise ParamError(f"Unknown field(s): {', '.join(unknown)}.")

    session_id = _validate_optional_id(body.get("session_id"), "session_id")
    session_data = body.get("session_data")
    if session_data is not None and not isinstance(session_data, (dict, list)):
        raise ParamError("session_data must be a JSON object or array.")
    raw_prompt = body.get("prompt")
    prompt: str | None = None
    if raw_prompt is not None:
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            raise ParamError("prompt must be a non-empty string.")
        prompt = raw_prompt.strip()
    raw_expected = body.get("expected_response")
    expected_response: str | None = None
    if raw_expected is not None:
        if not isinstance(raw_expected, str):
            raise ParamError("expected_response must be a string or null.")
        if raw_expected.strip():
            expected_response = raw_expected.strip()
    if raw_expected is not None and prompt is None:
        raise ParamError("expected_response requires prompt.")
    if prompt is not None and (session_id is not None or session_data is not None):
        raise ParamError(
            "Specify either prompt or a session source (session_id / session_data), not both."
        )
    if session_id is None and session_data is None and prompt is None:
        raise ParamError("Specify session_id, session_data, or prompt.")

    user_id = _validate_optional_id(body.get("user_id"), "user_id")
    app_name = _validate_optional_id(body.get("app_name"), "app_name")
    case_id = _validate_optional_id(body.get("case_id"), "case_id")

    raw_turns = body.get("turns")
    turns: list[int] = []
    if raw_turns is not None:
        if not isinstance(raw_turns, list) or len(raw_turns) > _MAX_TURNS:
            raise ParamError(
                f"turns must be a list of at most {_MAX_TURNS} non-negative integers."
            )
        for t in raw_turns:
            if isinstance(t, bool) or not isinstance(t, int) or t < 0:
                raise ParamError("turns items must be non-negative integers.")
            turns.append(t)

    raw_tags = body.get("tags")
    tags: list[str] = []
    if raw_tags is not None:
        if not isinstance(raw_tags, list) or len(raw_tags) > _MAX_TAGS:
            raise ParamError(f"tags must be a list of at most {_MAX_TAGS} strings.")
        for tag in raw_tags:
            if not isinstance(tag, str) or not tag.strip():
                raise ParamError("tags items must be non-empty strings.")
            tags.append(text_param(tag.strip(), "tags"))

    raw_create = body.get("create", False)
    if not isinstance(raw_create, bool):
        raise ParamError("create must be a boolean.")

    raw_format = body.get("format")
    fmt: str | None = None
    if raw_format is not None:
        if not isinstance(raw_format, str) or raw_format.lower() not in _ALLOWED_FORMATS:
            raise ParamError("format must be 'agents-cli' or 'adk-evalset'.")
        fmt = raw_format.lower()

    raw_overwrite = body.get("overwrite", False)
    if not isinstance(raw_overwrite, bool):
        raise ParamError("overwrite must be a boolean.")

    return {
        "session_id": session_id,
        "session_data": session_data,
        "prompt": prompt,
        "expected_response": expected_response,
        "user_id": user_id,
        "app_name": app_name,
        "case_id": case_id,
        "turns": turns,
        "tags": tags,
        "create": raw_create,
        "format": fmt,
        "overwrite": raw_overwrite,
    }


def post_eval_dataset_add_case(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal

    agent = name_param(request.params["agent"], "agent")
    dataset_id = id_param(request.params["dataset_id"], "dataset_id")
    parsed = _validate_body(request.json_body())

    tmp_path: str | None = None
    try:
        args = [
            "eval",
            "dataset",
            "add-case",
            dataset_id,
            "--agent",
            agent,
        ]
        if parsed["session_data"] is not None or parsed["prompt"] is not None:
            payload_to_stage = (
                parsed["session_data"]
                if parsed["session_data"] is not None
                else {
                    "prompt": parsed["prompt"],
                    **(
                        {"expected_response": parsed["expected_response"]}
                        if parsed["expected_response"] is not None
                        else {}
                    ),
                    **(
                        {"app_name": parsed["app_name"]}
                        if parsed["app_name"] is not None
                        else {}
                    ),
                    **(
                        {"user_id": parsed["user_id"]}
                        if parsed["user_id"] is not None
                        else {}
                    ),
                }
            )
            fd, tmp_path = tempfile.mkstemp(prefix="acc-session-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload_to_stage, fh)
            args.extend(["--session-file", tmp_path])
        else:
            args.extend(["--session", parsed["session_id"]])

        if parsed["user_id"] is not None:
            args.extend(["--user-id", parsed["user_id"]])
        if parsed["app_name"] is not None:
            args.extend(["--app", parsed["app_name"]])
        if parsed["case_id"] is not None:
            args.extend(["--case-id", parsed["case_id"]])
        for turn in parsed["turns"]:
            args.extend(["--turn", str(turn)])
        for tag in parsed["tags"]:
            args.extend(["--tag", tag])
        if parsed["create"]:
            args.append("--create")
        if parsed["format"] is not None:
            args.extend(["--format", parsed["format"]])
        if parsed["overwrite"]:
            args.append("--overwrite")
        args.append("--json")

        result = request.read_cli(args, plan=request.agent_plan(agent))
        response = cli_response(
            (),
            result,
            success_status=201,
            command_label="agents-cli eval dataset add-case",
            usage_message="Invalid dataset case parameters.",
        )
        if response.status == 201:
            request.context.invalidate_write("eval-dataset-add-case", agents=(agent,))
        return response
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


ROUTE = Route(
    "POST",
    "/agents/{agent}/evals/datasets/{dataset_id}/cases",
    post_eval_dataset_add_case,
)
