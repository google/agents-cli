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

"""Spend spike signal producer (`signals/v1`, category `cost`).

Flags when an agent's last 24 h spend is strictly greater than `multiplier`
(default 3x) times its 7-day daily average AND at least `floor_usd` (default
$25/day), both overridable in `hub.yaml` (`signals.sources.spend_spike`).
"""

from __future__ import annotations

import datetime
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from google.agents.cli._gcp_client import GcpClient
from google.agents.cli._local_repos import read_hub_yaml
from google.agents.cli.deployments.pricing import (
    AgentSpikeWindow,
    CoreAgentTarget,
    compute_agent_spike_windows,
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

SOURCE_ID = "spend_spike"
SIGNAL_KIND = "spend.spike"
CATEGORY: SignalCategory = "cost"
DEFAULT_SPIKE_MULTIPLIER = 3.0
DEFAULT_SPIKE_FLOOR_USD = 25.0
_DOCS_URL = "https://google.github.io/adk-docs/"

SpikeWindowReader = Callable[
    [GcpClient, Sequence[CoreAgentTarget], datetime.datetime],
    Sequence[AgentSpikeWindow],
]


@dataclass(frozen=True)
class SpendSpikeConfig:
    """Spend-spike detection thresholds overridable via `hub.yaml`."""

    multiplier: float = DEFAULT_SPIKE_MULTIPLIER
    floor_usd: float = DEFAULT_SPIKE_FLOOR_USD


def load_spend_spike_config(
    *,
    settings: Mapping[str, object] | None = None,
    user_config_dir: Path | None = None,
) -> SpendSpikeConfig:
    """Load `multiplier` and `floor_usd` from producer settings or `hub.yaml`."""
    raw = settings
    if raw is None:
        config_dir = user_config_dir or user_config_root()
        sig_cfg = read_signals_config(config_dir, [])
        raw = sig_cfg.sources.get(SOURCE_ID)
        if not raw:
            raw = _top_level_spike(config_dir)
    if not isinstance(raw, Mapping):
        return SpendSpikeConfig()

    multiplier = _positive_float(raw.get("multiplier"))
    floor_raw = raw.get("floor_usd") if "floor_usd" in raw else raw.get("min_daily_usd")
    floor_usd = _non_negative_float(floor_raw)
    return SpendSpikeConfig(
        multiplier=multiplier if multiplier is not None else DEFAULT_SPIKE_MULTIPLIER,
        floor_usd=floor_usd if floor_usd is not None else DEFAULT_SPIKE_FLOOR_USD,
    )


class SpendSpikeProducer:
    """Emits `spend.spike` signals when 24 h spend spikes above average and floor."""

    source_id = SOURCE_ID
    label = "Spend spikes"
    category: SignalCategory = CATEGORY
    feeds: tuple[str, ...] = ("spikes", "needs_attention")
    emits_kinds = frozenset({SIGNAL_KIND})
    emits_classes: frozenset[str] = frozenset()

    def __init__(
        self,
        *,
        context: ProducerContext | None = None,
        config: SpendSpikeConfig | None = None,
        user_config_dir: Path | None = None,
        cwd: Path | None = None,
        client: GcpClient | None = None,
        spike_reader: SpikeWindowReader | None = None,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self._context = context
        self._explicit_config = config
        self._user_config_dir = user_config_dir
        self._cwd = cwd
        self._client = client
        self._spike_reader = spike_reader
        self._clock = clock

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        del scope
        cfg = self._config()
        return (
            SourceRequirement(
                kind="config",
                id="hub.spend_spike",
                label=(
                    f"Spend spike thresholds ({cfg.multiplier:g}x 7-day avg, "
                    f"${cfg.floor_usd:g}/day min)"
                ),
                satisfied=True,
                who="self",
                self_serve=False,
                how=RequirementHow(docs_url=_DOCS_URL),
            ),
        )

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        cfg = self._config()
        now = self._now()
        now_iso = iso(now)
        client = self._effective_client()
        targets = self._targets(client, scope)
        if not targets:
            return ()

        windows = self._read_windows(client, targets, now)
        by_agent: dict[str, list[AgentSpikeWindow]] = {}
        for item in windows:
            by_agent.setdefault(item.agent, []).append(item)

        signals: list[SignalRecord] = []
        for agent, items in sorted(by_agent.items()):
            measured = [
                w
                for w in items
                if w.spend_24h_usd is not None and w.spend_7d_usd is not None
            ]
            if not measured:
                continue
            spend_24h = round(
                sum(w.spend_24h_usd for w in measured if w.spend_24h_usd is not None), 6
            )
            spend_7d = round(
                sum(w.spend_7d_usd for w in measured if w.spend_7d_usd is not None), 6
            )
            daily_avg = round(spend_7d / 7.0, 6)
            if not _is_spike(spend_24h, daily_avg, cfg):
                continue
            envs = {w.env for w in measured if w.env}
            env = next(iter(envs)) if len(envs) == 1 else None
            incomplete = any(not w.complete for w in measured)
            signals.append(
                _spike_signal(
                    agent=agent,
                    env=env,
                    spend_24h=spend_24h,
                    daily_avg=daily_avg,
                    cfg=cfg,
                    timestamp=now_iso,
                    incomplete=incomplete,
                )
            )
        return tuple(signals)

    def ingest(self, event: Mapping[str, object]) -> Sequence[SignalRecord]:
        agent = event.get("agent")
        if not isinstance(agent, str) or not agent.strip():
            return ()
        agent = agent.strip()
        spend_24h = _non_negative_float(event.get("spend_24h"))
        if spend_24h is None:
            return ()
        daily_avg = _non_negative_float(event.get("daily_avg_7d"))
        if daily_avg is None:
            spend_7d = _non_negative_float(event.get("spend_7d"))
            if spend_7d is None:
                return ()
            daily_avg = round(spend_7d / 7.0, 6)

        cfg = self._config()
        if not _is_spike(spend_24h, daily_avg, cfg):
            return ()

        raw_ts = event.get("timestamp")
        ts = (
            raw_ts.strip()
            if isinstance(raw_ts, str) and raw_ts.strip()
            else iso(self._now())
        )
        raw_env = event.get("env")
        env = raw_env.strip() if isinstance(raw_env, str) and raw_env.strip() else None
        return (
            _spike_signal(
                agent=agent,
                env=env,
                spend_24h=spend_24h,
                daily_avg=daily_avg,
                cfg=cfg,
                timestamp=ts,
                incomplete=False,
            ),
        )

    def _config(self) -> SpendSpikeConfig:
        if self._explicit_config is not None:
            return self._explicit_config
        settings = (
            self._context.settings(SOURCE_ID) if self._context is not None else None
        )
        if settings:
            return load_spend_spike_config(settings=settings)
        return load_spend_spike_config(user_config_dir=self._user_config_dir)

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

    def _read_windows(
        self,
        client: GcpClient,
        targets: Sequence[CoreAgentTarget],
        now: datetime.datetime,
    ) -> Sequence[AgentSpikeWindow]:
        if self._spike_reader is not None:
            return self._spike_reader(client, targets, now)
        return compute_agent_spike_windows(client, targets, now=now)


def producers(context: ProducerContext) -> tuple[SpendSpikeProducer, ...]:
    """Discoverable `hub.signals.producers` factory."""
    return (SpendSpikeProducer(context=context),)


def _is_spike(spend_24h: float, daily_avg: float, cfg: SpendSpikeConfig) -> bool:
    return spend_24h >= cfg.floor_usd and spend_24h > cfg.multiplier * daily_avg


def _spike_signal(
    *,
    agent: str,
    env: str | None,
    spend_24h: float,
    daily_avg: float,
    cfg: SpendSpikeConfig,
    timestamp: str,
    incomplete: bool,
) -> SignalRecord:
    ratio = spend_24h / daily_avg if daily_avg > 0 else float("inf")
    ratio_text = f"{ratio:.1f}x" if math.isfinite(ratio) else "above zero baseline"
    threshold = round(max(cfg.floor_usd, cfg.multiplier * daily_avg), 4)
    detail = f"7-day daily avg ${daily_avg:,.2f}/day ({ratio_text})"
    if incomplete:
        detail += "; 7-day trace read reached page cap"
    return SignalRecord(
        id=signal_id("spend-spike", agent),
        agent=agent,
        env=env,
        category=CATEGORY,
        kind=SIGNAL_KIND,
        severity="high",
        title=f"24h spend spike (${spend_24h:,.2f} vs ${daily_avg:,.2f}/day avg)",
        reason=(
            f"Last 24 h spend (${spend_24h:,.2f}) exceeded {cfg.multiplier:g}x "
            f"the 7-day daily average (${daily_avg:,.2f}/day) and the "
            f"${cfg.floor_usd:,.2f}/day minimum."
        ),
        evidence=SignalEvidence(
            metric="spend_24h",
            value=round(spend_24h, 4),
            threshold=threshold,
            detail=detail,
        ),
        links=SignalLinks(fix_route=f"/agents/{agent}/monitoring"),
        source=SOURCE_ID,
        first_seen=timestamp,
        last_seen=timestamp,
    )


def _top_level_spike(config_dir: Path) -> Mapping[str, object] | None:
    data = read_hub_yaml(config_dir)
    raw = data.get("spend_spike")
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
