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

"""PUT /api/v1/settings/onboarding: record that onboarding completed (local hub only).

Body `{"onboarded": true}` or `{}` (legacy `{"mode": "builder"|"manager"}` is also
accepted). Writes `<user_config_dir>/hub/onboarded` so the local hub injects the
skip-onboarding meta tag on future page loads across ports and browsers. The team
instance answers `403 writes_refused`.
"""

from __future__ import annotations

import logging

from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    error_response,
)
from google.agents.cli.hub.onboarding import (
    ONBOARDING_MODES,
    write_onboarding_completed,
)

logger = logging.getLogger(__name__)


def put_onboarding(request: ApiRequest) -> ApiResponse:
    refused = request.refuse_writes()
    if refused is not None:
        return refused
    body = request.json_body()
    if "onboarded" in body and body["onboarded"] is not True:
        return error_response(
            400,
            "bad_param",
            "onboarded must be true.",
        )
    has_mode = "mode" in body
    mode = body.get("mode") if has_mode else None
    if has_mode and (not isinstance(mode, str) or mode not in ONBOARDING_MODES):
        return error_response(
            400,
            "bad_param",
            "mode must be builder or manager.",
        )
    try:
        write_onboarding_completed(request.context.user_config_dir, mode=mode)
    except OSError as e:
        logger.warning("Could not write onboarding marker: %s", e)
        return error_response(
            500,
            "onboarding_write_failed",
            "Could not save onboarding state.",
        )
    response: dict[str, object] = {"onboarded": True}
    if mode is not None:
        response["mode"] = mode
    return ApiResponse(200, response)


ROUTE = Route("PUT", "/settings/onboarding", put_onboarding)
