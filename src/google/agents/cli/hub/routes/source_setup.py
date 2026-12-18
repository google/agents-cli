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

"""POST /api/v1/sources/{source}/setup: run free, reversible source setup as a job.

Wraps `agents-cli sources setup SOURCE --yes --events jsonl`. Body accepts
optional `{"project": "..."}`. Answers `202 {"job_id"}`, `409 job_running` with
the running job's id, or `403 writes_refused` on `host: remote`.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response
from google.agents.cli.hub.jobs import JobRunningError
from google.agents.cli.hub.runner import (
    ExtensionScope,
    ParamError,
    RunPlan,
    name_param,
    scoped_env,
)

OPERATION = "source-setup"
_ALLOWED_KEYS = frozenset({"project"})


def post_source_setup(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal
    source = name_param(request.params["source"], "source")
    options = request.json_body()
    flags = _flags(options)

    args = ["sources", "setup", source, "--yes", "--events", "jsonl", *flags]
    plan = RunPlan(request.context.project_dir, ExtensionScope.USER)
    try:
        job_id = request.context.jobs.start(
            source,
            OPERATION,
            args,
            request.context.project_dir,
            env=scoped_env(plan),
        )
    except JobRunningError as e:
        return error_response(409, "job_running", str(e), job_id=e.job_id)
    return ApiResponse(202, {"job_id": job_id})


def _flags(options: dict[str, object]) -> list[str]:
    unknown = sorted(set(options) - _ALLOWED_KEYS)
    if unknown:
        raise ParamError(f"Unknown option {unknown[0]}. Use project.")
    project = options.get("project")
    if project is None:
        return []
    if not isinstance(project, str):
        raise ParamError("project must be a string.")
    return ["--project", name_param(project, "project")]


ROUTE = Route("POST", "/sources/{source}/setup", post_source_setup)
