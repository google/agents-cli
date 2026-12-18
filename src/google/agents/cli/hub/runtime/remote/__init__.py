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

"""Deployed runtime reverse proxy (`ANY /api/v1/agents/{agent}/envs/{env}/runtime/*`)."""

from __future__ import annotations

from google.agents.cli.hub.runtime.remote.proxy import RemoteRuntimeProxy, mount
from google.agents.cli.hub.runtime.remote.transport import (
    RemoteTransport,
    UpstreamResponse,
)

__all__ = [
    "RemoteRuntimeProxy",
    "RemoteTransport",
    "UpstreamResponse",
    "mount",
]
