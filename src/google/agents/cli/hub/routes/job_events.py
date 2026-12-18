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

"""GET /api/v1/jobs/{job_id}/events?offset=N: a job's event log as SSE.

One message per log line: `id:` is the line number and `data:` is the line
(`job-event/v1`). Replays from line N, then follows the job until its
`job_end` line, so a reader that lost its connection resumes with
`offset=<last id + 1>`.
"""

from __future__ import annotations

from collections.abc import Iterator

from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    error_response,
    stream_response,
)
from google.agents.cli.hub.jobs import JobNotFoundError
from google.agents.cli.hub.runner import ParamError, name_param


def get_job_events(request: ApiRequest) -> ApiResponse:
    job_id = name_param(request.params["job_id"], "job_id")
    offset_text = request.query.get("offset", ["0"])[0]
    if not offset_text.isdigit():
        raise ParamError("offset must be a line number (0 or more).")
    jobs = request.context.jobs
    try:
        jobs.state(job_id)
    except JobNotFoundError:
        return error_response(404, "not_found", f"No job {job_id}.")
    return stream_response(
        "text/event-stream", _sse(jobs.events(job_id, int(offset_text)))
    )


def _sse(lines: Iterator[tuple[int, str]]) -> Iterator[bytes]:
    for line_no, text in lines:
        yield f"id: {line_no}\ndata: {text}\n\n".encode()


ROUTE = Route("GET", "/jobs/{job_id}/events", get_job_events)
