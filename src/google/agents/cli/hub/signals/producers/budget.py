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

"""Monthly budget breach signal producer (`signals/v1`, category `cost`).

Compares each core agent's month-to-date (`spend_mtd`) stock against configured
monthly budgets in `hub.yaml` (`signals.sources.budget`). Never compares lifetime
totals (`spend_to_date`) and never invents a default dollar budget.
"""

from __future__ import annotations

import datetime
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from google.agents.cli._gcp_client import GcpClient
from google.agents.cli._local_repos import read_hub_yaml
from google.agents.cli.deployments.pricing import (
    AgentSpendResult,
    CoreAgentTarget,
    compute_fleet_mtd_spend,
    core_targets_from_rows,
    discover_core_targets,
)
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub.contracts import (
    RequirementHow,
    SignalCategory,
    SignalEvidence,
    SignalLinks,
    SignalRecord,
    SignalScope,
    SourceRequirement,
    SourceScope,
)
from google.agents.cli.hub.signals.config import read_signals_config
from google.agents.cli.hub.signals.context import ProducerContext, iso, signal_id

SOURCE_ID = "budget"
SIGNAL_KIND = "budget.breach"
CATEGORY: SignalCategory = "cost"
_DOCS_URL = "https://google.github.io/adk-docs/"

MtdSpendReader = Callable[
    [GcpClient, Sequence[CoreAgentTarget], datetime.datetime],
    Sequence[AgentSpendResult],
]


@dataclass(frozen=True)
class BudgetConfig:
    """Configured monthly budgets in USD; unset means no budget is enforced."""

    default_monthly_usd: float | None = None
    agents: Mapping[str, float] = field(default_factory=dict)

    @property
    def has_any_budget(self) -> bool:
        return self.default_monthly_usd is not None or bool(self.agents)

    def budget_for(self, agent: str) -> float | None:
        if agent in self.agents:
            return self.agents[agent]
        return self.default_monthly_usd


def load_budget_config(
    *,
    settings: Mapping[str, object] | None = None,
    user_config_dir: Path | None = None,
) -> BudgetConfig:
    """Read monthly budgets from producer settings or `hub.yaml`, with no invented default."""
    raw = settings
    if raw is None:
        config_dir = user_config_dir or user_config_root()
        sig_cfg = read_signals_config(config_dir, [])
        raw = sig_cfg.sources.get(SOURCE_ID)
        if not raw:
            raw = _top_level_budgets(config_dir)
    if not isinstance(raw, Mapping):
        return BudgetConfig()

    default_usd = _positive_float(
        raw.get("default_monthly_usd")
        if "default_monthly_usd" in raw
        else raw.get("default_usd")
    )
    agents: dict[str, float] = {}
    raw_agents = raw.get("agents")
    if isinstance(raw_agents, Mapping):
        for name, val in raw_agents.items():
            if not isinstance(name, str) or not name.strip():
                continue
            parsed = (
                _positive_float(dict(val).get("monthly_usd"))
                if isinstance(val, Mapping)
                else _positive_float(val)
            )
            if parsed is not None:
                agents[name.strip()] = parsed
    return BudgetConfig(default_monthly_usd=default_usd, agents=agents)


class BudgetProducer:
    """Emits `budget.breach` signals when `spend_mtd` exceeds a configured monthly budget."""

    source_id = SOURCE_ID
    label = "Monthly budgets"
    category: SignalCategory = CATEGORY
    feeds: tuple[str, ...] = ("limits", "needs_attention")
    emits_kinds = frozenset({SIGNAL_KIND})
    emits_classes: frozenset[str] = frozenset()

    def __init__(
        self,
        *,
        context: ProducerContext | None = None,
        config: BudgetConfig | None = None,
        user_config_dir: Path | None = None,
        cwd: Path | None = None,
        client: GcpClient | None = None,
        mtd_reader: MtdSpendReader | None = None,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self._context = context
        self._explicit_config = config
        self._user_config_dir = user_config_dir
        self._cwd = cwd
        self._client = client
        self._mtd_reader = mtd_reader
        self._clock = clock

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        del scope
        cfg = self._config()
        return (
            SourceRequirement(
                kind="config",
                id="hub.budgets",
                label="Configure monthly agent budgets in hub.yaml",
                satisfied=cfg.has_any_budget,
                who="self",
                self_serve=False,
                how=RequirementHow(
                    docs_url=_DOCS_URL,
                ),
            ),
        )

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        cfg = self._config()
        if not cfg.has_any_budget:
            return ()

        now = self._now()
        now_iso = iso(now)
        month_key = now.strftime("%Y-%m")
        client = self._effective_client()
        targets = self._targets(client, scope)
        budgeted = [t for t in targets if cfg.budget_for(t.agent) is not None]
        if not budgeted:
            return ()

        results = self._read_mtd(client, budgeted, now)
        by_agent: dict[str, list[AgentSpendResult]] = {}
        for item in results:
            by_agent.setdefault(item.agent, []).append(item)

        signals: list[SignalRecord] = []
        for agent, items in sorted(by_agent.items()):
            budget_usd = cfg.budget_for(agent)
            if budget_usd is None:
                continue
            measured = [r for r in items if r.spend_mtd_usd is not None]
            if not measured:
                continue
            spend_mtd = round(
                sum(r.spend_mtd_usd for r in measured if r.spend_mtd_usd is not None), 6
            )
            if spend_mtd <= budget_usd:
                continue
            envs = {r.env for r in measured if r.env}
            env = next(iter(envs)) if len(envs) == 1 else None
            signals.append(
                _breach_signal(
                    agent=agent,
                    env=env,
                    spend_mtd=spend_mtd,
                    budget_usd=budget_usd,
                    month_key=month_key,
                    timestamp=now_iso,
                    basis_label=measured[0].mtd_basis.label,
                )
            )
        return tuple(signals)

    def ingest(self, event: Mapping[str, object]) -> Sequence[SignalRecord]:
        agent = event.get("agent")
        if not isinstance(agent, str) or not agent.strip():
            return ()
        agent = agent.strip()
        # Monthly budgets compare `spend_mtd` only; never fall back to lifetime `spend_to_date`.
        spend_mtd = _non_negative_float(event.get("spend_mtd"))
        if spend_mtd is None:
            return ()
        cfg = self._config()
        budget_usd = _positive_float(event.get("budget_usd")) or cfg.budget_for(agent)
        if budget_usd is None or spend_mtd <= budget_usd:
            return ()

        raw_ts = event.get("timestamp")
        now = self._now()
        ts = raw_ts.strip() if isinstance(raw_ts, str) and raw_ts.strip() else iso(now)
        month_key = ts[:7] if len(ts) >= 7 else now.strftime("%Y-%m")
        raw_env = event.get("env")
        env = raw_env.strip() if isinstance(raw_env, str) and raw_env.strip() else None
        return (
            _breach_signal(
                agent=agent,
                env=env,
                spend_mtd=spend_mtd,
                budget_usd=budget_usd,
                month_key=month_key,
                timestamp=ts,
                basis_label=None,
            ),
        )

    def _config(self) -> BudgetConfig:
        if self._explicit_config is not None:
            return self._explicit_config
        settings = (
            self._context.settings(SOURCE_ID) if self._context is not None else None
        )
        if settings:
            return load_budget_config(settings=settings)
        return load_budget_config(user_config_dir=self._user_config_dir)

    def _now(self) -> datetime.datetime:
        if self._clock is not None:
            dt = self._clock()
        elif self._context is not None:
            dt = self._context.now
        else:
            dt = datetime.datetime.now(datetime.UTC)
        return (
            dt.replace(tzinfo=datetime.UTC)
            if dt.tzinfo is None
            else dt.astimezone(datetime.UTC)
        )

    def _effective_client(self) -> GcpClient:
        if self._client is not None:
            return self._client
        if self._context is not None and self._context.client is not None:
            return self._context.client
        return GcpClient()

    def _targets(
        self, client: GcpClient, scope: SignalScope
    ) -> tuple[CoreAgentTarget, ...]:
        if self._context is not None and self._context.rows:
            targets = core_targets_from_rows(
                self._context.rows,
                catalog_project=scope.project,
                cwd=self._cwd or self._context.cwd,
                user_config_dir=self._user_config_dir or self._context.user_config_dir,
            )
            if scope.agents:
                allowed = set(scope.agents)
                return tuple(t for t in targets if t.agent in allowed)
            return targets
        return discover_core_targets(
            client,
            project=scope.project,
            catalog_projects=scope.catalog_projects,
            agents=scope.agents,
            cwd=self._cwd,
            user_config_dir=self._user_config_dir,
        )

    def _read_mtd(
        self,
        client: GcpClient,
        targets: Sequence[CoreAgentTarget],
        now: datetime.datetime,
    ) -> Sequence[AgentSpendResult]:
        if self._mtd_reader is not None:
            return self._mtd_reader(client, targets, now)
        return compute_fleet_mtd_spend(client, targets, now=now)


def producers(context: ProducerContext) -> tuple[BudgetProducer, ...]:
    """Discoverable `hub.signals.producers` factory."""
    return (BudgetProducer(context=context),)


def _breach_signal(
    *,
    agent: str,
    env: str | None,
    spend_mtd: float,
    budget_usd: float,
    month_key: str,
    timestamp: str,
    basis_label: str | None,
) -> SignalRecord:
    pct = round((spend_mtd / budget_usd) * 100)
    severity = "critical" if spend_mtd >= 1.5 * budget_usd else "high"
    detail = (
        f"Month-to-date spend ({basis_label})" if basis_label else "Month-to-date spend"
    )
    return SignalRecord(
        id=signal_id(SOURCE_ID, agent, month_key),
        agent=agent,
        env=env,
        category=CATEGORY,
        kind=SIGNAL_KIND,
        severity=severity,
        title=f"Monthly budget exceeded (${spend_mtd:,.2f} / ${budget_usd:,.2f})",
        reason=(
            f"Month-to-date spend (${spend_mtd:,.2f}) exceeded the "
            f"${budget_usd:,.2f} monthly budget ({pct}%)."
        ),
        evidence=SignalEvidence(
            metric="spend_mtd",
            value=round(spend_mtd, 4),
            threshold=round(budget_usd, 4),
            detail=detail,
        ),
        links=SignalLinks(fix_route=f"/agents/{agent}/monitoring"),
        source=SOURCE_ID,
        first_seen=timestamp,
        last_seen=timestamp,
    )


def _top_level_budgets(config_dir: Path) -> Mapping[str, object] | None:
    data = read_hub_yaml(config_dir)
    raw = data.get("budgets")
    return raw if isinstance(raw, Mapping) else None


def _positive_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) and num > 0 else None


def _non_negative_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) and num >= 0 else None
