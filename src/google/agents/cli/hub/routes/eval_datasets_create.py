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

"""POST /api/v1/agents/{agent}/evals/datasets: create an eval dataset.

Wraps `agents-cli eval dataset create DATASET_ID --agent AGENT [--format FMT]
[--name NAME] [--description TEXT] [--overwrite] --json`.
Local hub only (`host: remote` answers `403 writes_refused`).
"""

from __future__ import annotations

from typing import Any

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, cli_response
from google.agents.cli.hub.runner import ParamError, id_param, name_param, text_param

_ALLOWED_FIELDS = frozenset(
    {
        "dataset_id",
        "format",
        "name",
        "description",
        "overwrite",
    }
)
_ALLOWED_FORMATS = frozenset({"agents-cli", "adk-evalset"})


def _validate_optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ParamError(f"{field} must be a non-empty string or null.")
    stripped = value.strip()
    if not stripped:
        return None
    return text_param(stripped, field)


def _validate_dataset_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ParamError("dataset_id must be a non-empty string.")
    stripped = value.strip()
    if not stripped:
        raise ParamError("dataset_id must be a non-empty string.")
    if (
        stripped.startswith("-")
        or "/" in stripped
        or "\\" in stripped
        or ".." in stripped
    ):
        raise ParamError(
            "dataset_id must be a simple dataset identifier without path separators."
        )
    return id_param(stripped, "dataset_id")


def _validate_body(
    body: dict[str, Any],
) -> tuple[str, str | None, str | None, str | None, bool]:
    unknown = sorted(set(body) - _ALLOWED_FIELDS)
    if unknown:
        raise ParamError(f"Unknown field(s): {', '.join(unknown)}.")

    dataset_id = _validate_dataset_id(body.get("dataset_id"))

    raw_format = body.get("format")
    fmt: str | None = None
    if raw_format is not None:
        if not isinstance(raw_format, str) or raw_format.lower() not in _ALLOWED_FORMATS:
            raise ParamError("format must be 'agents-cli' or 'adk-evalset'.")
        fmt = raw_format.lower()

    name = _validate_optional_text(body.get("name"), "name")
    description = _validate_optional_text(body.get("description"), "description")

    raw_overwrite = body.get("overwrite", False)
    if not isinstance(raw_overwrite, bool):
        raise ParamError("overwrite must be a boolean.")

    return dataset_id, fmt, name, description, raw_overwrite


def post_eval_datasets_create(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal

    agent = name_param(request.params["agent"], "agent")
    body = request.json_body()
    dataset_id, fmt, name, description, overwrite = _validate_body(body)

    args = [
        "eval",
        "dataset",
        "create",
        dataset_id,
        "--agent",
        agent,
    ]
    if fmt is not None:
        args.extend(["--format", fmt])
    if name is not None:
        args.extend(["--name", name])
    if description is not None:
        args.extend(["--description", description])
    if overwrite:
        args.append("--overwrite")
    args.append("--json")

    result = request.read_cli(args, plan=request.agent_plan(agent))
    response = cli_response(
        (),
        result,
        success_status=201,
        command_label="agents-cli eval dataset create",
        usage_message="Invalid dataset parameters.",
    )
    if response.status == 201:
        request.context.invalidate_write("eval-dataset-create", agents=(agent,))
    return response


ROUTE = Route("POST", "/agents/{agent}/evals/datasets", post_eval_datasets_create)
