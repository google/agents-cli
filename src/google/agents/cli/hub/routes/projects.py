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

"""GET /api/v1/projects: the Google Cloud projects the person can choose, as `hub-projects/v1`.

Wraps `agents-cli hub projects --json`. Query keys passed on as flags: `query`, `limit`.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.freshness import CATALOG

# A search as the person types reuses a recent answer; `?refresh=1` skips the cache.
FRESHNESS = CATALOG.lasting(60)
COMMAND = ("hub", "projects")


def get_projects(request: ApiRequest) -> ApiResponse:
    flags = request.query_flags(("limit",), ("query",))
    return request.run_cli((*COMMAND, *flags, "--json"), FRESHNESS)


ROUTE = Route("GET", "/projects", get_projects)
