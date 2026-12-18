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

"""PUT /api/v1/settings/project: make a project the one ACC reads (local hub only).

Body `{"project": "my-project"}`. The project becomes the first of hub.yaml's
`projects:`, which `GET /api/v1/session` sends first in `catalog_projects`, so the
choice outlives a reload. Answers with the session, and drops the kept session
and fleet reads so the next ones read the new project. The team instance answers
`403 writes_refused`: there each person's choice stays in their browser.
"""

from __future__ import annotations

import click

from google.agents.cli._local_repos import set_home_project
from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    error_response,
)
from google.agents.cli.hub.record_check import PROJECT_ID
from google.agents.cli.hub.routes.session import get_session


def put_project(request: ApiRequest) -> ApiResponse:
    refused = request.refuse_writes()
    if refused is not None:
        return refused
    project = request.json_body().get("project")
    if not isinstance(project, str) or not PROJECT_ID.fullmatch(project):
        return error_response(
            400,
            "bad_project",
            "project must be a Google Cloud project id, such as my-project-123.",
        )
    try:
        set_home_project(request.context.user_config_dir, project)
    except click.ClickException as e:
        return error_response(409, "config_unreadable", e.message)
    request.context.invalidate_write("settings-project")
    return get_session(request)


ROUTE = Route("PUT", "/settings/project", put_project)
