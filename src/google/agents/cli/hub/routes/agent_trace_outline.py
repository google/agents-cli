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

"""GET /api/v1/agents/{agent}/traces/{trace_id}/outline: every step of one trace, light fields only (route 8b, Q12 of #672).

Runs route 8's command (same argv, so the same `HubCache` entry, per person) and answers with
`outline_of` of its document: the wire shrinks, the read does not. Same query keys, cache and
`?refresh=1` as route 8, plus `?trajectory=<id>` to pick one trajectory of an ATIF 2.0 bundle (the root by default).
"""

from __future__ import annotations

from google.agents.cli.deployments._atif import (
    InvalidTrajectoryError,
    TrajectoryDocument,
)
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.routes.agent_trace import trace_response
from google.agents.cli.hub.runner import ParamError, id_param


def trajectory_of(request: ApiRequest) -> str | None:
    """`?trajectory=<id>`: which trajectory of an ATIF 2.0 bundle (the root by default)."""
    value = request.query.get("trajectory", [""])[0]
    return id_param(value, "trajectory") if value else None


def get_agent_trace_outline(request: ApiRequest) -> ApiResponse:
    trajectory_id = trajectory_of(request)

    def checked(doc):
        try:
            return TrajectoryDocument.from_dict(doc).outline(trajectory_id)
        except InvalidTrajectoryError as exc:
            raise ParamError(str(exc)) from exc

    return trace_response(request, checked)


ROUTE = Route("GET", "/agents/{agent}/traces/{trace_id}/outline", get_agent_trace_outline)
