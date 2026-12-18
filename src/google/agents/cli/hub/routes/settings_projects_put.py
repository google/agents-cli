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

"""PUT /api/v1/settings/projects: update active or pinned projects in hub.yaml (local hub only).

Body `{"projects"?: ["my-project"], "pinned_projects"?: ["my-project", ...]}`.
Delegates to `agents-cli hub projects set --json`, invalidates session/fleet/projects
caches, and answers with `hub-session/v1`. The team instance answers `403 writes_refused`.
"""

from __future__ import annotations

from typing import Any

from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    cli_response,
    error_response,
)
from google.agents.cli.hub.record_check import PROJECT_ID

_ALLOWED_FIELDS = frozenset({"projects", "pinned_projects"})


def _parse_project_list(value: Any, *, allow_empty: bool) -> list[str] | None:
    if not isinstance(value, list):
        return None
    if not allow_empty and not value:
        return None
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not PROJECT_ID.fullmatch(item):
            return None
        if item not in out:
            out.append(item)
    return out


def put_projects(request: ApiRequest) -> ApiResponse:
    refused = request.refuse_writes()
    if refused is not None:
        return refused
    body = request.json_body()
    unknown = sorted(set(body) - _ALLOWED_FIELDS)
    if unknown:
        return error_response(
            400,
            "bad_project",
            f"Unknown field(s): {', '.join(unknown)}.",
        )
    has_projects = "projects" in body
    has_pinned = "pinned_projects" in body
    if not has_projects and not has_pinned:
        return error_response(
            400,
            "bad_project",
            "Pass projects and/or pinned_projects.",
        )

    args = ["hub", "projects", "set"]
    if has_projects:
        projects = _parse_project_list(body["projects"], allow_empty=False)
        if projects is None:
            return error_response(
                400,
                "bad_project",
                "projects must be a non-empty list of Google Cloud project ids, such as my-project-123.",
            )
        for project in projects:
            args.extend(["--project", project])

    if has_pinned:
        pinned = _parse_project_list(body["pinned_projects"], allow_empty=True)
        if pinned is None:
            return error_response(
                400,
                "bad_project",
                "pinned_projects must be a list of Google Cloud project ids, such as my-project-123.",
            )
        if pinned:
            for project in pinned:
                args.extend(["--pinned", project])
        else:
            args.append("--clear-pinned")

    args.append("--json")
    result = request.read_cli(args)
    response = cli_response(
        args,
        result,
        command_label="agents-cli hub projects set",
        usage_message="Invalid project settings.",
    )
    if response.status == 200:
        request.context.invalidate_write("settings-project")
    return response


ROUTE = Route("PUT", "/settings/projects", put_projects)
