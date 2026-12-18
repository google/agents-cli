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

"""DELETE /api/v1/settings/onboarding: clear the on-disk onboarding marker (local hub only).

Used by Settings -> "Show onboarding again". Removes `<user_config_dir>/hub/onboarded`
so future loads reopen the welcome wizard. The team instance answers `403 writes_refused`.
"""

from __future__ import annotations

import logging

from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    error_response,
)
from google.agents.cli.hub.onboarding import clear_onboarding

logger = logging.getLogger(__name__)


def delete_onboarding(request: ApiRequest) -> ApiResponse:
    refused = request.refuse_writes()
    if refused is not None:
        return refused
    try:
        clear_onboarding(request.context.user_config_dir)
    except OSError as e:
        logger.warning("Could not clear onboarding marker: %s", e)
        return error_response(
            500,
            "onboarding_clear_failed",
            "Could not clear onboarding state.",
        )
    return ApiResponse(200, {"onboarded": False})


ROUTE = Route("DELETE", "/settings/onboarding", delete_onboarding)
