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

"""GET /api/v1/health?cli=VERSION (L1): is a hub here, which one, and version skew.

Needs no token and reads no credentials, so it answers on a machine with no ADC.
"""

from __future__ import annotations

import os
import re

from google.agents.cli import __version__
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response

# A release or dev version string; anything else is not worth a notice or a slot in the set.
VERSION_SHAPE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,31}")


def get_health(request: ApiRequest) -> ApiResponse:
    context = request.context
    if context.host != "local":
        return error_response(404, "not_found", "No health route on the team instance.")
    body: dict[str, object] = {"status": "ok", "version": __version__, "pid": os.getpid()}
    cli = request.query.get("cli", [""])[0]
    if (
        VERSION_SHAPE.fullmatch(cli)
        and cli != __version__
        and context.first_ask_from(cli)
    ):
        body["notice"] = (
            f"agents-cli {cli} is using the ACC hub {__version__}; "
            "run `agents-cli hub restart` to update it."
        )
    return ApiResponse(200, body)


ROUTE = Route("GET", "/health", get_health)
