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

"""Helpers the bundled producers share: text that fits signals/v1, links, row facts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import quote

from google.agents.cli.hub.action_text import CONTROL_CHARS
from google.agents.cli.hub.contracts import (
    SignalCategory,
    SignalRecord,
    SourceRequirement,
    SourceScope,
)

MAX_TITLE = 140
MAX_REASON = 500


def one_line(text: object, limit: int) -> str:
    """`text` as one line of plain text within `limit` characters."""
    flat = " ".join(CONTROL_CHARS.sub(" ", str(text)).split())
    return flat if len(flat) <= limit else f"{flat[: limit - 1]}…"


def agent_route(agent: str, page: str = "") -> str:
    """The ACC route of an agent's page, such as `/agents/billing/deployments`."""
    route = f"/agents/{quote(agent, safe='')}"
    return f"{route}/{page}" if page else route


def https_url(value: object) -> str | None:
    """`value` when it is an https URL signals/v1 accepts, else None."""
    if (
        isinstance(value, str)
        and value.startswith("https://")
        and len(value) <= 2000
        and " " not in value
        and not CONTROL_CHARS.search(value)
    ):
        return value
    return None


def row_time(row: Mapping[str, Any], *keys: str) -> str | None:
    """The first of `keys` on `row` that holds an RFC 3339 time with a zone."""
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and is_time(value):
            return value
    return None


def is_time(value: str) -> bool:
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


class StaticProducer:
    """A producer with fixed requirements and no push events yet.

    `ingest` exists so push sources can land with notifications;
    until then every bundled producer is pulled on read.
    """

    source_id: str = ""
    category: SignalCategory = "reliability"
    requirements: tuple[SourceRequirement, ...] = ()
    emits_kinds: frozenset[str] | None = None
    emits_classes: frozenset[str] | None = None
    ttl_seconds: float | None = None

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        return self.requirements

    def ingest(self, event: Mapping[str, object]) -> Sequence[SignalRecord]:
        return ()
