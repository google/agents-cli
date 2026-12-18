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

"""GET /api/v1/session: who the hub reads as, as `hub-session/v1` (route 3).

Wraps `agents-cli hub session --json`.
"""

from __future__ import annotations

from dataclasses import replace

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.brand import with_brand
from google.agents.cli.hub.freshness import LIVE

# Reused this long, never served stale: a kept session could still say signed in
# after signing out. `?refresh=1` skips the cache (after signing in, for example).
FRESHNESS = LIVE.lasting(30)
COMMAND = ("hub", "session", "--json")


def get_session(request: ApiRequest) -> ApiResponse:
    if request.is_refresh and request.context.host == "local":
        request.context.credentials.reset()
    response = request.run_cli(COMMAND, FRESHNESS)
    # The command runs in a child that knows nothing of this hub's logo.
    if response.status == 200 and isinstance(response.body, dict):
        return replace(response, body=with_brand(response.body, request.context.logo))
    return response


# Only local startup warms `/session`: the team instance serves it in-process from the cookie.
ROUTE = Route("GET", "/session", get_session, warm=True, warm_hosts=("local",))
