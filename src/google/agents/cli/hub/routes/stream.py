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

"""GET /api/v1/stream?offset=N (L2): the local activity feed as SSE (#915).

`event: activity`, `focus` and `ended`; `id:` is a byte offset into
`activity.jsonl`. `Last-Event-ID` wins over `offset`. Local hub only.
"""

from __future__ import annotations

from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    error_response,
    stream_response,
)
from google.agents.cli.hub.runner import ParamError

MAX_OFFSET_DIGITS = 20


def get_stream(request: ApiRequest) -> ApiResponse:
    feed = request.context.activity
    if request.context.host != "local" or feed is None:
        return error_response(404, "not_found", "No activity stream on this hub.")
    text = request.last_event_id.strip() or request.query.get("offset", ["0"])[0]
    if not (text.isascii() and text.isdigit() and len(text) <= MAX_OFFSET_DIGITS):
        raise ParamError("offset must be a byte offset (0 or more).")
    return stream_response("text/event-stream", feed.stream(int(text)))


ROUTE = Route("GET", "/stream", get_stream)
