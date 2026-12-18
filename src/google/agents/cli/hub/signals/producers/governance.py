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

"""Governance model-policy signals (`signals/v1`, category `governance`).

Evaluates listed agent rows whose `model` is populated against `approved_models`
when explicitly configured in `hub.yaml` (`governance.approved_models`). Reads
only the rows in `ProducerContext` with zero network calls.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.agents.cli.hub.contracts import (
    SignalCategory,
    SignalEvidence,
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
    SourceRequirement,
    SourceScope,
)
from google.agents.cli.hub.governance import (
    GovernanceConfig,
    governance_config_from_mapping,
    load_governance_config,
    model_policy_requirement,
    unapproved_models,
)
from google.agents.cli.hub.row_state import is_unlisted_row
from google.agents.cli.hub.signals.base import (
    MAX_REASON,
    MAX_TITLE,
    StaticProducer,
    agent_route,
    one_line,
)
from google.agents.cli.hub.signals.context import ProducerContext, iso, signal_id

SOURCE_ID = "governance"
SIGNAL_KIND = "model.unapproved"
CATEGORY: SignalCategory = "governance"


class GovernanceProducer(StaticProducer):
    """Emits `model.unapproved` signals for listed rows outside `approved_models`."""

    source_id = SOURCE_ID
    category = CATEGORY
    emits_kinds = frozenset({SIGNAL_KIND})
    emits_classes = frozenset()

    def __init__(
        self,
        context: ProducerContext | None = None,
        *,
        config: GovernanceConfig | None = None,
        user_config_dir: Path | None = None,
    ) -> None:
        self._context = context
        self._explicit_config = config
        self._user_config_dir = user_config_dir

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        config_dir = self._user_config_dir or scope.user_config_dir
        cfg = _resolve_config(self._context, self._explicit_config, config_dir)
        return (model_policy_requirement(cfg, config_dir=config_dir),)

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        rows = self._context.rows if self._context is not None else ()
        listed = [
            r
            for r in rows
            if isinstance(r, Mapping)
            and not is_unlisted_row(r)
            and r.get("kind") not in ("group", "fleet")
            and (not scope.agents or r.get("agent") in scope.agents)
        ]
        if not listed:
            return ()
        cfg = _resolve_config(self._context, self._explicit_config, self._user_config_dir)
        if not cfg.model_policy_configured:
            return ()
        now = iso(self._context.now if self._context is not None else datetime.now(UTC))
        env_by_agent = _primary_env_by_agent(listed)
        return [
            _signal(item["agent"], item["model"], env_by_agent.get(item["agent"]), now)
            for item in unapproved_models(listed, cfg)
        ]


def producers(context: ProducerContext) -> Sequence[SignalProducer]:
    """Discoverable `hub.signals.producers` factory."""
    return (GovernanceProducer(context),)


def _resolve_config(
    context: ProducerContext | None,
    explicit: GovernanceConfig | None,
    user_config_dir: Path | None,
) -> GovernanceConfig:
    base = (
        explicit
        if explicit is not None
        else load_governance_config(user_config_dir=user_config_dir)
    )
    if context is None:
        return base
    settings = context.settings(SOURCE_ID)
    if not settings or "approved_models" not in settings:
        return base
    return governance_config_from_mapping({"governance": settings})


def _primary_env_by_agent(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    envs: dict[str, str] = {}
    for row in rows:
        agent = row.get("agent")
        env = row.get("env")
        if isinstance(agent, str) and isinstance(env, str) and env and agent not in envs:
            envs[agent] = env
    return envs


def _signal(agent: str, model: str, env: str | None, now: str) -> SignalRecord:
    return SignalRecord(
        id=signal_id(SIGNAL_KIND, agent, model),
        agent=agent,
        env=env,
        category=CATEGORY,
        kind=SIGNAL_KIND,
        severity="medium",
        title=one_line(f"Unapproved model {model}", MAX_TITLE),
        reason=one_line(
            f"{agent} uses {model}, which is outside approved_models.", MAX_REASON
        ),
        links=SignalLinks(fix_route=agent_route(agent)),
        source=SOURCE_ID,
        first_seen=now,
        last_seen=now,
        evidence=SignalEvidence(metric="model", value=model),
    )
