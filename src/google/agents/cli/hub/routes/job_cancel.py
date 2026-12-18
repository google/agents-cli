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

"""POST /api/v1/jobs/{job_id}/cancel: stop a job.

Signals the job's process group (SIGINT, then SIGTERM, then SIGKILL) and
answers its current state; the event log ends with `job_end` once it stops.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response
from google.agents.cli.hub.jobs import JobNotFoundError
from google.agents.cli.hub.runner import name_param


def post_job_cancel(request: ApiRequest) -> ApiResponse:
    job_id = name_param(request.params["job_id"], "job_id")
    try:
        state = request.context.jobs.cancel(job_id)
    except JobNotFoundError:
        return error_response(404, "not_found", f"No job {job_id}.")
    return ApiResponse(200, {"job_id": job_id, "state": state["state"]})


ROUTE = Route("POST", "/jobs/{job_id}/cancel", post_job_cancel)
