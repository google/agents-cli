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

"""Actionable eval lifecycle blockers as persistent `signals/v1` records.

One producer (`source_id = "eval"`; `signals.muted: [eval_lifecycle]` remains an
alias in `hub/signals/config.py`) emits actionable eval lifecycle blockers from
`hub/lifecycle.py` (`eval.regression`, `eval.below_gate`, `eval.inconclusive`),
keyed by `lifecycle:<agent>:<kind>:<run_id>` so dismissal persists per run.

Cache-key alignment: lifecycle reads and `/evals/summary` key `HubCache` with
`project=None`, so this producer makes one
`summarize_evals(agents, None, catalog_project)` call and shares that cached
entry.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import urlencode

from google.agents.cli.hub.contracts import (
    SignalEvidence,
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
    SignalSeverity,
)
from google.agents.cli.hub.lifecycle import (
    EVAL_BELOW_GATE,
    EVAL_INCONCLUSIVE,
    REGRESSION,
    EvalAttentionBlocker,
    eval_attention_blockers,
    managed_agents,
)
from google.agents.cli.hub.signals.base import (
    MAX_REASON,
    MAX_TITLE,
    StaticProducer,
    agent_route,
    is_time,
    one_line,
)
from google.agents.cli.hub.signals.context import ProducerContext, iso

SOURCE_ID = "eval"
SummaryReader = Callable[[Sequence[str]], Mapping[str, Any]]

_LIFECYCLE_TITLES: Mapping[str, str] = {
    EVAL_BELOW_GATE: "{agent} fails its evals",
    EVAL_INCONCLUSIVE: "{agent}'s latest eval is inconclusive",
}
_DEFAULT_LIFECYCLE_TITLE = "{agent} regressed on its eval"


class EvalSignalProducer(StaticProducer):
    source_id = SOURCE_ID
    category = "quality"
    emits_kinds = frozenset({REGRESSION, EVAL_BELOW_GATE, EVAL_INCONCLUSIVE})
    emits_classes = frozenset()

    def __init__(
        self, context: ProducerContext, read_summary: SummaryReader | None = None
    ) -> None:
        self._context = context
        self._read_summary = read_summary
        self.notes: list[str] = []

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        agents = [
            agent
            for agent in managed_agents(self._context.rows)
            if not scope.agents or agent in scope.agents
        ]
        # In unit tests with no client and no injected reader, avoid network/GCP calls for non-local managed agents.
        if (
            self._read_summary is None
            and self._context.summarize_evals is None
            and self._context.client is None
        ):
            local_agents = {
                str(r["agent"])
                for r in self._context.rows
                if r.get("target") == "local"
                and isinstance(r.get("repo"), str)
                and r["repo"]
            }
            agents = [a for a in agents if a in local_agents]

        if not agents:
            return []

        docs = self._load_docs(agents)
        now = iso(self._context.now)
        records: list[SignalRecord] = []
        for agent in agents:
            doc = docs.get(agent)
            if doc is None:
                continue
            for blocker in eval_attention_blockers(agent, doc):
                records.append(_lifecycle_signal(agent, blocker, now))
        return records

    def _load_docs(self, agents: Sequence[str]) -> dict[str, Mapping[str, Any]]:
        if self._read_summary is not None:
            return self._extract_docs(self._read_summary(agents))

        scope = self._context.scope
        catalog_project = scope.catalog_projects[0] if scope.catalog_projects else None
        # Keys match: one summarize shared with lifecycle and /evals/summary.
        return self._extract_docs(
            self._summarize(agents, project=None, catalog_project=catalog_project)
        )

    def _extract_docs(self, summary: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
        self.notes += [
            f"Could not read the eval runs of {e['agent']}: {e['message']}"
            for e in summary.get("errors", [])
            if isinstance(e, Mapping) and "agent" in e and "message" in e
        ]
        return {
            str(doc["agent"]): doc
            for doc in summary.get("agents", [])
            if isinstance(doc, Mapping) and isinstance(doc.get("agent"), str)
        }

    def _summarize(
        self,
        agents: Sequence[str],
        *,
        project: str | None,
        catalog_project: str | None,
    ) -> Mapping[str, Any]:
        if self._context.summarize_evals is not None:
            return self._context.summarize_evals(agents, project, catalog_project)
        # The eval readers pull in the trajectory stack; only a read with agents pays for it.
        from google.agents.cli.eval._bundles import summarize_eval_runs

        return summarize_eval_runs(
            agents,
            project=project,
            catalog_project=catalog_project,
            cwd=self._context.cwd,
            user_config_dir=self._context.user_config_dir,
            client=self._context.client,
        )


def _run_route(
    agent: str,
    run_id: Any,
    *,
    kind: str = "",
    baseline_run_id: Any = None,
) -> str:
    """The agent's Eval runs page, opening Compare for regressions with a baseline, else the run."""
    route = agent_route(agent, "eval-runs")
    if (
        kind == REGRESSION
        and isinstance(baseline_run_id, str)
        and baseline_run_id
        and isinstance(run_id, str)
        and run_id
    ):
        return f"{route}?{urlencode({'compare': f'{baseline_run_id},{run_id}'})}"
    if isinstance(run_id, str) and run_id:
        return f"{route}?{urlencode({'run': run_id})}"
    return route


def _lifecycle_signal(
    agent: str, blocker: EvalAttentionBlocker, now: str
) -> SignalRecord:
    severity: SignalSeverity = "medium" if blocker.kind == EVAL_INCONCLUSIVE else "high"
    title_template = _LIFECYCLE_TITLES.get(blocker.kind, _DEFAULT_LIFECYCLE_TITLE)
    first_seen = (
        blocker.created_at if blocker.created_at and is_time(blocker.created_at) else now
    )
    evidence = (
        SignalEvidence(
            metric="agent_errors",
            value=blocker.all_errored_trials,
            detail=blocker.run_id,
        )
        if blocker.all_errored_trials is not None
        else SignalEvidence(
            metric="eval_verdict",
            value=blocker.kind,
            detail=blocker.run_id,
        )
    )
    return SignalRecord(
        id=blocker.signal_id,
        agent=agent,
        env=None,
        category="quality",
        kind=blocker.kind,
        severity=severity,
        title=one_line(title_template.format(agent=agent), MAX_TITLE),
        reason=one_line(blocker.reason, MAX_REASON),
        links=SignalLinks(
            fix_route=_run_route(
                agent,
                blocker.run_id,
                kind=blocker.kind,
                baseline_run_id=blocker.baseline_run_id,
            )
        ),
        source=SOURCE_ID,
        first_seen=first_seen,
        last_seen=now,
        evidence=evidence,
    )


def producers(context: ProducerContext) -> Sequence[SignalProducer]:
    return (EvalSignalProducer(context),)
