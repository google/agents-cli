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

"""GET /api/v1/jobs/{job_id}: a job's state. No command: the job's file."""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response
from google.agents.cli.hub.jobs import JobNotFoundError
from google.agents.cli.hub.runner import name_param


def get_job(request: ApiRequest) -> ApiResponse:
    job_id = name_param(request.params["job_id"], "job_id")
    try:
        return ApiResponse(200, request.context.jobs.state(job_id))
    except JobNotFoundError:
        return error_response(404, "not_found", f"No job {job_id}.")


ROUTE = Route("GET", "/jobs/{job_id}", get_job)
