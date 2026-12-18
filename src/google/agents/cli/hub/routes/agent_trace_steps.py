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

"""GET /api/v1/agents/{agent}/traces/{trace_id}/steps/{steps}: the full content of some steps (route 8c, Q12 of #672).

`steps` is `N` or `N-M` (ASCII step ids from the outline, at most 100 steps). Runs route 8's
command (same argv and `HubCache` entry) and answers with `steps_of` of its document, so
every range of a trace slices one kept read. Same query keys, cache and `?refresh=1` as route 8.
"""

from __future__ import annotations

from google.agents.cli.deployments._atif import (
    InvalidStepRangeError,
    InvalidTrajectoryError,
    TrajectoryDocument,
)
from google.agents.cli.deployments._atif_outline import parse_step_range
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.routes.agent_trace import trace_response
from google.agents.cli.hub.routes.agent_trace_outline import trajectory_of
from google.agents.cli.hub.runner import ParamError


def get_agent_trace_steps(request: ApiRequest) -> ApiResponse:
    try:
        wanted = parse_step_range(request.params["steps"])
    except InvalidStepRangeError as exc:
        raise ParamError(str(exc)) from exc
    trajectory_id = trajectory_of(request)

    def checked(doc):
        try:
            return TrajectoryDocument.from_dict(doc).steps(wanted, trajectory_id)
        except (InvalidTrajectoryError, InvalidStepRangeError) as exc:
            raise ParamError(str(exc)) from exc

    return trace_response(request, checked)


ROUTE = Route(
    "GET", "/agents/{agent}/traces/{trace_id}/steps/{steps}", get_agent_trace_steps
)
