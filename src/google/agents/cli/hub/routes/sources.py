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

"""GET /api/v1/sources: readiness of metric sources and signal producers (`source-status/v1`).

Wraps `agents-cli sources status --json`. Query keys passed on as flags:
`project`, `catalog_project`.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.freshness import CATALOG

# Route table row 29 specifies 60 s per person; `?refresh=1` skips the cache.
FRESHNESS = CATALOG.lasting(60)
COMMAND = ("sources", "status")


def get_sources(request: ApiRequest) -> ApiResponse:
    flags = request.query_flags(("project", "catalog_project"))
    return request.run_cli((*COMMAND, *flags, "--json"), FRESHNESS)


ROUTE = Route("GET", "/sources", get_sources, warm=True)
