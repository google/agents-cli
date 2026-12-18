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

"""Gemini platform SDK types.

Use ``types.EvalCase``, ``types.evals.AgentEvent``, etc. from here rather than
importing ``agentplatform._genai`` directly. ``_sdk_compat`` resolves them
lazily on first attribute access so offline commands (such as local Run Bundle
grading) do not pay the SDK import cost.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from google.agents.cli._sdk_compat import types
else:

    class _LazyTypes:
        """Forward attribute access to ``_sdk_compat.types`` on first use."""

        def _load(self) -> Any:
            from google.agents.cli import _sdk_compat

            return _sdk_compat.types

        def __getattr__(self, name: str) -> Any:
            return getattr(self._load(), name)

        def __dir__(self) -> list[str]:
            return dir(self._load())

    types = _LazyTypes()

__all__ = ["types"]
