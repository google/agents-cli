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

"""GET /api/v1/agents/search?q=: agents in ACC that match, as `agents-list/v1`.

Wraps `agents-cli hub agents search Q --json`: Agent Registry search in each
home project, in the regions the fleet read reads, members only, plus local
repos by name. The local hub runs it in process, like the fleet read.
"""

from __future__ import annotations

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import AgentsSearchOp
from google.agents.cli.hub.freshness import CATALOG
from google.agents.cli.hub.runner import text_param

FRESHNESS = CATALOG


def get_search(request: ApiRequest) -> ApiResponse:
    query = text_param(request.query.get("q", [""])[0].strip(), "q")
    return request.run_op(AgentsSearchOp(query=query), FRESHNESS)


ROUTE = Route("GET", "/agents/search", get_search)
