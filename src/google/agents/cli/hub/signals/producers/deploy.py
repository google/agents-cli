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

"""Failed or missing deploys: a core row whose live resource failed or is gone.

The fleet read already probes each catalog record's Cloud Run service or Agent
Runtime engine as the signed-in person (`hub/fleet.py`), so this producer reads
the rows and calls nothing. The id carries the row's revision (or update time),
so a later failure after a good deploy is a new, open signal.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from google.agents.cli.hub.contracts import (
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
)
from google.agents.cli.hub.row_state import classify_row_state
from google.agents.cli.hub.signals.base import (
    MAX_REASON,
    MAX_TITLE,
    StaticProducer,
    agent_route,
    https_url,
    one_line,
    row_time,
)
from google.agents.cli.hub.signals.context import ProducerContext, iso, signal_id

SOURCE_ID = "deploy"
_STATES = {
    "failed": ("deploy.failed", "failed", "Its last deploy failed."),
    "missing": ("deploy.missing", "is missing", "Its deployed resource is gone."),
}


class DeployProducer(StaticProducer):
    source_id = SOURCE_ID
    category = "deploy"
    emits_kinds = frozenset(kind for kind, _, _ in _STATES.values())
    emits_classes = frozenset()

    def __init__(self, context: ProducerContext) -> None:
        self._context = context

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        now = iso(self._context.now)
        return [
            _signal(row, kind, now)
            for row in self._context.rows
            if (kind := classify_row_state(row)) in _STATES
            and not row.get("extension")
            and isinstance(row.get("agent"), str)
            and (not scope.agents or row["agent"] in scope.agents)
        ]


def _signal(row: Mapping[str, Any], state_kind: str, now: str) -> SignalRecord:
    kind, verb, fallback = _STATES[state_kind]
    agent, env = str(row["agent"]), row.get("env")
    env_text = f" ({env})" if isinstance(env, str) and env else ""
    attention = row.get("attention")
    reason = attention if isinstance(attention, str) and attention.strip() else fallback
    occurrence = row.get("active_revision") or row.get("update_time")
    first = row_time(row, "update_time") or now
    return SignalRecord(
        id=signal_id(kind, agent, env, row.get("target"), occurrence),
        agent=agent,
        env=env if isinstance(env, str) and env else None,
        category="deploy",
        kind=kind,
        severity="high",
        title=one_line(f"{agent}{env_text} deploy {verb}", MAX_TITLE),
        reason=one_line(reason, MAX_REASON),
        links=SignalLinks(
            fix_route=agent_route(agent, "deployments"),
            console_url=https_url(row.get("console_url")),
        ),
        source=SOURCE_ID,
        first_seen=first,
        last_seen=now,
    )


def producers(context: ProducerContext) -> Sequence[SignalProducer]:
    return (DeployProducer(context),)
