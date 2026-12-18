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

"""Approvals waiting on the signed-in person: `approvals_waiting` on an agent's row.

An extension's agents-list hook counts the approvals its own API says the
person may answer (agents-list/v1). Each row with one or more is one signal
whose fix is the agent's page, where the approval action answers them.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from google.agents.cli.hub.contracts import (
    SignalEvidence,
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
)
from google.agents.cli.hub.signals.base import (
    MAX_REASON,
    MAX_TITLE,
    StaticProducer,
    agent_route,
    one_line,
)
from google.agents.cli.hub.signals.context import ProducerContext, iso, signal_id

SOURCE_ID = "approvals"
KIND = "approvals.waiting"


class ApprovalsProducer(StaticProducer):
    source_id = SOURCE_ID
    category = "governance"
    emits_kinds = frozenset({KIND})
    emits_classes = frozenset()

    def __init__(self, context: ProducerContext) -> None:
        self._context = context

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        now = iso(self._context.now)
        return [
            _signal(row, now)
            for row in self._context.rows
            if _waiting(row) > 0
            and isinstance(row.get("agent"), str)
            and (not scope.agents or row["agent"] in scope.agents)
        ]


def _waiting(row: Mapping[str, Any]) -> int:
    count = row.get("approvals_waiting")
    return count if isinstance(count, int) and not isinstance(count, bool) else 0


def _signal(row: Mapping[str, Any], now: str) -> SignalRecord:
    agent, count = str(row["agent"]), _waiting(row)
    label = row.get("extension_label") or row.get("extension") or "Its extension"
    plural = "approval" if count == 1 else "approvals"
    env = row.get("env")
    return SignalRecord(
        id=signal_id(KIND, agent, row.get("fleet") or env),
        agent=agent,
        env=env if isinstance(env, str) and env else None,
        category="governance",
        kind=KIND,
        severity="medium",
        title=one_line(f"{count} {plural} waiting on you for {agent}", MAX_TITLE),
        reason=one_line(
            f"{label} is holding {count} tool {plural} for your answer.", MAX_REASON
        ),
        links=SignalLinks(fix_route=agent_route(agent)),
        source=SOURCE_ID,
        first_seen=now,
        last_seen=now,
        evidence=SignalEvidence(metric="approvals_waiting", value=count),
    )


def producers(context: ProducerContext) -> Sequence[SignalProducer]:
    return (ApprovalsProducer(context),)
