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

"""The per-agent `lifecycle` block of `agents-list/v1`.

Four stages in order, Build, Evaluate, Ship and Operate, one per agent: the
furthest stage whose entry gate passes. Gates are advisory and read only facts
that stay true while the agent keeps them (it exists, it has a dataset and a
finished run, it serves in an environment). A problem on the current stage (a
regression, a stale eval, a missing alert policy) is a blocker, never a stage
drop.

The return step from Operate back to Build, "Production feeds evals", is `loop`:
closed when an eval ran on production trajectories after the current production
revision went live; `lap` counts production revisions.

Agents ACC did not build (unlisted rows, extension rows) get `stage: null`.

Pure: the rows come from the listing and the eval documents from
`summarize_eval_runs`; `read_lifecycle_policy` reads the optional `lifecycle:`
key of `hub.yaml`.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from google.agent_eval.verdicts import (
    BELOW_GATE,
    REGRESSED,
    Verdict,
    agent_verdict,
    all_agent_errors_count,
    failed_case_counts,
    has_judge_errors,
    metrics_meet_thresholds,
    run_passed,
)
from google.agents.cli._local_repos import HUB_CONFIG_FILE, read_hub_yaml
from google.agents.cli._targets import NONE
from google.agents.cli.eval._verdict import (
    DEFAULT_COVERAGE_DAYS,
    parse_time,
)
from google.agents.cli.hub.eval_coverage import (
    is_finished_run as _is_finished_run,
)
from google.agents.cli.hub.eval_coverage import (
    is_managed_row as _managed,
)
from google.agents.cli.hub.eval_coverage import (
    row_eval_coverage as _row_eval_coverage,
)
from google.agents.cli.hub.eval_coverage import (
    unjudged_only as _unjudged_only,
)
from google.agents.cli.hub.row_state import (
    is_deployed_row,
    is_serving_row,
)
from google.agents.cli.hub.signals.context import signal_id
from google.agents.cli.hub.tiers import (
    DEV,
    PROD,
    PROMO_RANK,
    STAGING,
    TIERS,
    default_tier,
    env_key,
    parse_order,
    promotion_sort_key,
    row_tier,
)

BUILD = "Build"
EVALUATE = "Evaluate"
SHIP = "Ship"
OPERATE = "Operate"
STAGES = (BUILD, EVALUATE, SHIP, OPERATE)

# What a gate can require. Evaluate reads the agent's runs; Ship and Operate are
# checked per environment (Operate's are the prod-tier ones).
DATASET = "dataset"
FINISHED_RUN = "finished_run"
PASSING_RUN = "passing_run"
SERVING = "serving"
_ALLOWED = {
    EVALUATE: frozenset({DATASET, FINISHED_RUN, PASSING_RUN}),
    SHIP: frozenset({SERVING}),
    OPERATE: frozenset({SERVING}),
}
_LIFECYCLE_KEY = "lifecycle"

REGRESSION = "eval.regression"
EVAL_BELOW_GATE = "eval.below_gate"
EVAL_INCONCLUSIVE = "eval.inconclusive"
EVAL_READ_FAILED = "eval.read_failed"
STALE = "eval.stale"
ALERT_MISSING = "alert.missing"

_COMPLETED = "COMPLETED"
_FAILED = "FAILED"


_GATE_BLOCKER_NO_EVAL = "no-eval"
_GATE_BLOCKER_NOT_DEPLOYED = "not-deployed"
# Cloud Run names a revision `<service>-<generation>-<suffix>`; the generation
# counts the service's revisions.
_CLOUD_RUN_REVISION = re.compile(r"-(\d{5})-[a-z0-9]{3}$")
# Labels that mark a run as graded on production trajectories.
_PRODUCTION_LABELS = (("trajectory_source", "production"), ("source", "production"))


@dataclass(frozen=True)
class LifecyclePolicy:
    """What each stage's gate requires, and how recent a covering run must be."""

    evaluate: frozenset[str] = frozenset({DATASET, FINISHED_RUN, PASSING_RUN})
    ship: frozenset[str] = frozenset({SERVING})
    operate: frozenset[str] = frozenset({SERVING})
    coverage_days: int = DEFAULT_COVERAGE_DAYS


def read_lifecycle_policy(user_config_dir: Path, notes: list[str]) -> LifecyclePolicy:
    """The `lifecycle:` key of `hub.yaml`, over the defaults; a bad value adds a note.

    ```yaml
    lifecycle:
      gates:
        evaluate: [dataset, finished_run, passing_run]
        ship: [serving]
        operate: [serving]
      coverage_days: 30
    ```
    """
    path = user_config_dir / HUB_CONFIG_FILE
    data = read_hub_yaml(user_config_dir)
    section = data.get(_LIFECYCLE_KEY) if data else None
    if section is None:
        return LifecyclePolicy()
    if not isinstance(section, Mapping):
        notes.append(f"Ignored {_LIFECYCLE_KEY}: in {path}: expected a mapping.")
        return LifecyclePolicy()
    defaults = LifecyclePolicy()
    gates = section.get("gates") or {}
    if not isinstance(gates, Mapping):
        notes.append(f"Ignored {_LIFECYCLE_KEY}.gates in {path}: expected a mapping.")
        gates = {}
    chosen = {
        stage: _requirements(gates, stage, getattr(defaults, stage.lower()), path, notes)
        for stage in _ALLOWED
    }
    days = section.get("coverage_days", defaults.coverage_days)
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        notes.append(
            f"Ignored {_LIFECYCLE_KEY}.coverage_days in {path}: expected a whole "
            "number of days, 1 or more."
        )
        days = defaults.coverage_days
    return LifecyclePolicy(
        evaluate=chosen[EVALUATE],
        ship=chosen[SHIP],
        operate=chosen[OPERATE],
        coverage_days=days,
    )


def _requirements(
    gates: Mapping[str, Any],
    stage: str,
    default: frozenset[str],
    path: Path,
    notes: list[str],
) -> frozenset[str]:
    value = gates.get(stage.lower())
    if value is None:
        return default
    allowed = _ALLOWED[stage]
    if not isinstance(value, list) or any(v not in allowed for v in value):
        notes.append(
            f"Ignored {_LIFECYCLE_KEY}.gates.{stage.lower()} in {path}: expected a "
            f"list of {', '.join(sorted(allowed))}."
        )
        return default
    return frozenset(str(v) for v in value)


def managed_agents(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """The agents ACC built (a local repo or a catalog record), in row order."""
    return list(dict.fromkeys(str(r["agent"]) for r in rows if _managed(r)))


def attach_lifecycle(
    rows: Sequence[Mapping[str, Any]],
    evals: Mapping[str, Mapping[str, Any]],
    *,
    policy: LifecyclePolicy,
    now: datetime.datetime,
    alerts: Mapping[str, bool] | None = None,
    eval_errors: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """The rows, each with its agent's `lifecycle` block.

    `evals` holds each agent's `eval-runs-list/v1` document; a managed agent
    without one (its read failed) gets `stage: None` with an `eval.read_failed`
    blocker so callers distinguish read failure from loading.
    `alerts` says whether an alert policy covers each agent, when known.
    """
    by_agent: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        by_agent.setdefault(str(row["agent"]), []).append(row)
    blocks: dict[str, dict[str, Any]] = {}
    for agent, agent_rows in by_agent.items():
        if not any(_managed(r) for r in agent_rows):
            blocks[agent] = _unstaged()
        elif agent in evals:
            blocks[agent] = lifecycle_block(
                agent_rows,
                evals[agent],
                policy=policy,
                now=now,
                alerts_covered=(alerts or {}).get(agent),
            )
        else:
            reason = (eval_errors or {}).get(agent) or "Could not read eval runs."
            blocks[agent] = {
                **_unstaged(),
                "blockers": [
                    {
                        "kind": EVAL_READ_FAILED,
                        "signal_id": None,
                        "reason": reason,
                    }
                ],
            }
    return [{**row, "lifecycle": blocks[str(row["agent"])]} for row in rows]


def lifecycle_block(
    rows: Sequence[Mapping[str, Any]],
    evals: Mapping[str, Any],
    *,
    policy: LifecyclePolicy,
    now: datetime.datetime,
    alerts_covered: bool | None = None,
) -> dict[str, Any]:
    """One agent's `lifecycle` block from its rows and its `eval-runs-list/v1` document."""
    if not any(_managed(r) for r in rows):
        return _unstaged()
    facts = _Facts.read(rows, evals)
    evaluate_gate = _evaluate_gate(facts, policy.evaluate)
    gates = [
        _build_gate(rows),
        evaluate_gate,
        *_env_gates(facts, SHIP, policy.ship, facts.ship_envs()),
        *_env_gates(facts, OPERATE, policy.operate, facts.prod_envs()),
    ]
    stage = max((STAGES.index(g["stage"]) for g in gates if g["passed"]), default=None)
    agent = str(rows[0]["agent"]) if rows and rows[0].get("agent") else ""
    blockers = _blockers(agent, facts, policy, now, alerts_covered)
    loop = _loop(facts)
    stage_name = STAGES[stage] if stage is not None else None
    return {
        "stage": stage_name,
        "entered_at": _entered_at(stage_name, gates),
        "gates": [{k: v for k, v in g.items() if k != "_at"} for g in gates],
        "blockers": blockers,
        "next_action": _next_action(
            stage_name,
            facts,
            blockers,
            loop,
            eval_passed=bool(evaluate_gate["passed"]),
        ),
        "loop": loop,
    }


@dataclass(frozen=True)
class _Facts:
    """What the gates, blockers and loop read about one agent."""

    runs: tuple[Mapping[str, Any], ...]
    completed: tuple[Mapping[str, Any], ...]
    deployed: Mapping[str, Mapping[str, Any]]
    serving: Mapping[str, Mapping[str, Any]]
    tiers: Mapping[str, str | None]
    orders: Mapping[str, int]
    declared: tuple[tuple[str, str | None, int], ...]
    deployable: bool
    has_evals: bool
    has_traces: bool
    verdict: Verdict

    @classmethod
    def read(cls, rows: Sequence[Mapping[str, Any]], evals: Mapping[str, Any]) -> _Facts:
        deployed: dict[str, Mapping[str, Any]] = {}
        serving: dict[str, Mapping[str, Any]] = {}
        tiers: dict[str, str | None] = {}
        orders: dict[str, int] = {}
        declared_list: list[tuple[str, str | None, int]] = []
        for row in rows:
            if row.get("target") == "local" and _managed(row) and not declared_list:
                raw_envs: Any = row.get("environments")
                if isinstance(raw_envs, list):
                    for idx, entry in enumerate(raw_envs):
                        if not isinstance(entry, Mapping):
                            continue
                        item: Any = entry
                        raw_name = item.get("name")
                        name = raw_name.strip() if isinstance(raw_name, str) else ""
                        if not name:
                            continue
                        if "tier" in item:
                            raw_tier = item.get("tier")
                            tier = (
                                raw_tier
                                if isinstance(raw_tier, str) and raw_tier in TIERS
                                else (None if raw_tier is None else default_tier(name))
                            )
                        else:
                            tier = default_tier(name)
                        declared_list.append((name, tier, idx))
                        tiers.setdefault(name, tier)
                        orders.setdefault(name, idx)
            env = row.get("env")
            if not isinstance(env, str) or not env or not _managed(row):
                continue
            tier = row_tier(row)
            if tier is not None:
                tiers[env] = tier
            elif env not in tiers and not any(
                env_key(name) == env_key(env) for name in tiers
            ):
                tiers[env] = None
            order = parse_order(row.get("order"))
            if order is not None:
                orders.setdefault(env, order)
            if is_deployed_row(row):
                deployed.setdefault(env, row)
            if is_serving_row(row):
                serving.setdefault(env, row)
        runs = tuple(r for r in evals.get("runs") or [] if isinstance(r, Mapping))
        managed_rows = [r for r in rows if _managed(r)]
        return cls(
            runs=runs,
            completed=tuple(r for r in runs if _is_finished_run(r)),
            deployed=deployed,
            serving=serving,
            tiers=tiers,
            orders=orders,
            declared=tuple(declared_list),
            deployable=any(r.get("target") != NONE for r in managed_rows),
            has_evals=any(bool(r.get("has_evals")) for r in managed_rows),
            has_traces=any(bool(r.get("has_traces")) for r in managed_rows),
            verdict=agent_verdict(evals),
        )

    def tier(self, env: str) -> str | None:
        if env in self.tiers:
            return self.tiers[env]
        key = env_key(env)
        for name, tier in self.tiers.items():
            if env_key(name) == key:
                return tier
        return default_tier(env)

    def is_deployed(self, env: str) -> bool:
        if env in self.deployed:
            return True
        key = env_key(env)
        return any(env_key(e) == key for e in self.deployed)

    def ship_envs(self) -> list[str]:
        return sorted(
            self.deployed,
            key=lambda e: promotion_sort_key(e, self.tier(e), self.orders.get(e)),
        )

    def prod_envs(self) -> list[str]:
        return [e for e in self.ship_envs() if self.tier(e) == PROD]

    def declared_prod_env(self) -> str | None:
        return next((name for name, tier, _ in self.declared if tier == PROD), None)

    def primary_prod_env(self) -> str | None:
        prod = [e for e in self.deployed if self.tier(e) == PROD]
        if not prod:
            return None
        return min(
            prod,
            key=lambda e: promotion_sort_key(e, self.tier(e), self.orders.get(e)),
        )

    def next_target_env(self) -> str | None:
        """Next promotion target using declared manifest environments (#1936), else dev/staging/prod."""
        if self.primary_prod_env() is not None:
            return None
        if self.declared:
            ordered = sorted(
                self.declared,
                key=lambda item: promotion_sort_key(item[0], item[1], item[2]),
            )
            if not self.deployed:
                return next(
                    (
                        name
                        for name, tier, _ in ordered
                        if tier == DEV or env_key(name) == DEV
                    ),
                    DEV,
                )
            deployed_ranks = [
                PROMO_RANK[t]
                for e in self.deployed
                if (t := self.tier(e)) is not None and t in PROMO_RANK
            ]
            highest_rank = max(deployed_ranks, default=-1)
            last_idx = max(
                (
                    i
                    for i, (name, tier, _) in enumerate(ordered)
                    if tier is not None and self.is_deployed(name)
                ),
                default=-1,
            )
            if last_idx >= 0:
                next_env = next(
                    (
                        name
                        for name, tier, _ in ordered[last_idx + 1 :]
                        if tier is not None and PROMO_RANK[tier] >= highest_rank
                    ),
                    None,
                )
                if next_env is not None:
                    return next_env
            else:
                next_above = (
                    next((name for name, tier, _ in ordered if tier == PROD), None)
                    if highest_rank < 0
                    else next(
                        (
                            name
                            for name, tier, _ in ordered
                            if tier is not None and PROMO_RANK[tier] > highest_rank
                        ),
                        None,
                    )
                )
                if next_above is not None:
                    return next_above
        if not self.deployed:
            return DEV
        deployed_tiers = {t for e in self.deployed if (t := self.tier(e)) is not None}
        if PROD in deployed_tiers:
            return None
        if STAGING in deployed_tiers:
            return self.declared_prod_env() or PROD
        if DEV in deployed_tiers:
            return STAGING
        return self.declared_prod_env() or PROD

    def target_ship_env(self) -> str:
        if self.deployed:
            return min(
                self.deployed,
                key=lambda e: promotion_sort_key(e, self.tier(e), self.orders.get(e)),
            )
        return self.next_target_env() or DEV

    def target_prod_env(self) -> str:
        return self.primary_prod_env() or self.declared_prod_env() or PROD

    def gate_blocker(self, stage: str, env: str | None) -> str:
        if stage == EVALUATE:
            return _GATE_BLOCKER_NO_EVAL
        if env and not self.is_deployed(env):
            return _GATE_BLOCKER_NOT_DEPLOYED
        return _GATE_BLOCKER_NO_EVAL

    def live_since(self, env: str) -> datetime.datetime | None:
        """When the env's deployed revision went live, as far as the row tells."""
        row = self.serving.get(env) or self.deployed.get(env) or {}
        return parse_time(row.get("update_time") or row.get("create_time"))


def _build_gate(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    local = next((r for r in rows if r.get("target") == "local" and _managed(r)), None)
    record = next((r for r in rows if r.get("target") != "local" and _managed(r)), None)
    evidence = (
        {"repo": local.get("repo") or local.get("where")}
        if local is not None
        else {"record": (record or {}).get("env")}
    )
    times = [
        t for r in rows if (t := parse_time(r.get("create_time") or r.get("update_time")))
    ]
    return {
        "stage": BUILD,
        "env": None,
        "passed": True,
        "evidence": evidence,
        "_at": min(times) if times else None,
    }


def _evaluate_gate(facts: _Facts, requires: Collection[str]) -> dict[str, Any]:
    real_completed = [r for r in facts.completed if r.get("is_control") is not True]
    with_dataset = [r for r in real_completed if _dataset(r)]
    passing = [r for r in real_completed if run_passed(r) is True]
    # Latest finished verdicted run decides so `gates` agrees with `blockers`:
    # a failing/regressed latest run fails Evaluate even if an older run passed.
    latest_verdict_failed = facts.verdict.verdict in (REGRESSED, BELOW_GATE)
    unjudged_only = _unjudged_only(facts.completed)
    checks = {
        DATASET: any(_dataset(r) for r in real_completed),
        FINISHED_RUN: bool(real_completed),
        PASSING_RUN: (bool(passing) or unjudged_only) and not latest_verdict_failed,
    }
    passed = all(checks[r] for r in requires)
    # Cite the run that decided the gate: a passing run when passed, else the
    # failing/latest finished run.
    if passed:
        pool = passing if passing else (with_dataset or real_completed)
        deciding = max(pool, key=lambda r: r.get("created_at") or "", default=None)
    elif latest_verdict_failed:
        pool = real_completed
        deciding = _run_by_id(facts.runs, facts.verdict.run_id) or max(
            pool, key=lambda r: r.get("created_at") or "", default=None
        )
    else:
        pool = real_completed
        deciding = max(pool, key=lambda r: r.get("created_at") or "", default=None)
    first = min(pool, key=lambda r: r.get("created_at") or "", default=None)
    evidence = (
        {"run_id": deciding["run_id"], "dataset": _dataset(deciding)}
        if deciding is not None
        else None
    )
    target_env = None if passed else facts.target_ship_env()
    if passed:
        gate_blocker: str | None = None
    elif facts.verdict.verdict == REGRESSED:
        gate_blocker = REGRESSION
    elif facts.verdict.verdict == BELOW_GATE:
        gate_blocker = EVAL_BELOW_GATE
    elif (
        not passing
        and deciding is not None
        and (deciding.get("verdict") == "INCONCLUSIVE" or has_judge_errors(deciding))
    ):
        gate_blocker = EVAL_INCONCLUSIVE
    else:
        gate_blocker = facts.gate_blocker(EVALUATE, target_env)
    return {
        "stage": EVALUATE,
        "env": target_env,
        "passed": passed,
        **({} if gate_blocker is None else {"blocker": gate_blocker}),
        "evidence": evidence,
        "_at": _run_time(first) if passed and first is not None else None,
    }


def _env_gates(
    facts: _Facts, stage: str, requires: Collection[str], envs: Sequence[str]
) -> list[dict[str, Any]]:
    """One gate per environment the stage is checked in; one failing gate when there is none."""
    if not envs:
        default_env = (
            facts.target_prod_env() if stage == OPERATE else facts.target_ship_env()
        )
        return [
            {
                "stage": stage,
                "env": default_env,
                "passed": False,
                "blocker": _GATE_BLOCKER_NOT_DEPLOYED,
                "evidence": None,
                "_at": None,
            }
        ]
    gates = []
    for env in envs:
        checks = {SERVING: env in facts.deployed}
        passed = all(checks[r] for r in requires)
        gates.append(
            {
                "stage": stage,
                "env": env,
                "passed": passed,
                **({} if passed else {"blocker": facts.gate_blocker(stage, env)}),
                "evidence": None,
                "_at": facts.live_since(env),
            }
        )
    return gates


def _failure_reason(
    run_id: str | None,
    runs: Sequence[Mapping[str, Any]],
    *,
    baseline_run_id: str | None = None,
    dataset_changed: bool = False,
) -> str:
    """Honest blocker sentence: name agent crashes or failed cases/trials whenever means did not fail thresholds."""
    run = _run_by_id(runs, run_id)
    changed_suffix = (
        " (no earlier passing run on this dataset version)"
        if dataset_changed and not baseline_run_id
        else ""
    )
    if run is not None:
        all_crashed = all_agent_errors_count(run)
        if all_crashed is not None:
            detail = (
                f"agent errored on all {all_crashed} trials"
                if all_crashed > 1
                else "agent errored on 1 trial"
            )
            if baseline_run_id:
                return f"Eval run {run_id}: {detail}; {baseline_run_id} passed."
            return f"Eval run {run_id}: {detail}{changed_suffix}."
    if run is not None and metrics_meet_thresholds(run) is not False:
        bad, total, unit = failed_case_counts(run)
        if bad > 0:
            singular = "trial" if unit == "trials" else "case"
            noun = unit if total > 0 or bad != 1 else singular
            items = (
                f"{bad} of {total} {unit} failed" if total > 0 else f"{bad} {noun} failed"
            )
            if baseline_run_id:
                return f"Eval run {run_id}: {items}; {baseline_run_id} passed."
            return f"Eval run {run_id}: {items}{changed_suffix}."
        if run.get("state") == _FAILED:
            if baseline_run_id:
                return f"Eval run {run_id} failed; {baseline_run_id} passed."
            if run_id:
                return f"Eval run {run_id} failed{changed_suffix}."
            return f"Latest eval run failed{changed_suffix}."
    if baseline_run_id:
        return (
            f"Eval run {run_id} is below its thresholds; {baseline_run_id} passed them."
        )
    if run_id:
        return f"Eval run {run_id} is below its thresholds{changed_suffix}."
    return f"Latest eval run is below its thresholds{changed_suffix}."


@dataclass(frozen=True)
class EvalAttentionBlocker:
    """One actionable eval failure blocker, shared by `lifecycle.blockers` and Needs attention."""

    kind: str
    signal_id: str
    reason: str
    run_id: str | None = None
    created_at: str | None = None
    baseline_run_id: str | None = None
    all_errored_trials: int | None = None


def lifecycle_blocker_signal_id(
    agent: str,
    kind: str,
    run_id: str | None,
    *,
    run: Mapping[str, Any] | None = None,
) -> str:
    """Stable Needs-attention signal id keyed by agent + blocker kind + run key.

    When a run carries no `run_id`, falls back to its `created_at` or a hash of
    the run document so dismissing one run never hides later failing runs.
    """
    key = run_id or _run_fallback_key(run)
    return signal_id("lifecycle", agent, kind, key)


def _run_fallback_key(run: Mapping[str, Any] | None) -> str | None:
    if not isinstance(run, Mapping):
        return None
    created = run.get("created_at")
    if isinstance(created, str) and created:
        return created
    digest = hashlib.sha256(
        json.dumps(run, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:12]
    return f"run-{digest}"


def _run_by_id(
    runs: Sequence[Mapping[str, Any]], run_id: str | None
) -> Mapping[str, Any] | None:
    if not run_id:
        return None
    return next((r for r in runs if r.get("run_id") == run_id), None)


def _run_created_at(runs: Sequence[Mapping[str, Any]], run_id: str | None) -> str | None:
    run = _run_by_id(runs, run_id)
    raw = run.get("created_at") if isinstance(run, Mapping) else None
    return raw if isinstance(raw, str) and raw else None


def eval_attention_blockers(
    agent: str, evals: Mapping[str, Any]
) -> list[EvalAttentionBlocker]:
    """Actionable eval blockers (`eval.regression`, `eval.below_gate`, `eval.inconclusive`)."""
    runs = tuple(r for r in evals.get("runs") or [] if isinstance(r, Mapping))
    completed = tuple(r for r in runs if _is_finished_run(r))
    return _eval_attention_blockers_from(agent, runs, completed, agent_verdict(evals))


def _eval_attention_blockers_from(
    agent: str,
    runs: Sequence[Mapping[str, Any]],
    completed: Sequence[Mapping[str, Any]],
    verdict: Verdict,
) -> list[EvalAttentionBlocker]:
    if verdict.verdict == REGRESSED:
        run = _run_by_id(runs, verdict.run_id)
        return [
            EvalAttentionBlocker(
                kind=REGRESSION,
                signal_id=lifecycle_blocker_signal_id(agent, REGRESSION, verdict.run_id),
                reason=_failure_reason(
                    verdict.run_id,
                    runs,
                    baseline_run_id=verdict.baseline_run_id,
                ),
                run_id=verdict.run_id,
                created_at=_run_created_at(runs, verdict.run_id),
                baseline_run_id=verdict.baseline_run_id,
                all_errored_trials=(
                    all_agent_errors_count(run) if run is not None else None
                ),
            )
        ]
    if verdict.verdict == BELOW_GATE:
        run = _run_by_id(runs, verdict.run_id)
        return [
            EvalAttentionBlocker(
                kind=EVAL_BELOW_GATE,
                signal_id=lifecycle_blocker_signal_id(
                    agent, EVAL_BELOW_GATE, verdict.run_id
                ),
                reason=_failure_reason(
                    verdict.run_id,
                    runs,
                    dataset_changed=verdict.dataset_changed,
                ),
                run_id=verdict.run_id,
                created_at=_run_created_at(runs, verdict.run_id),
                all_errored_trials=(
                    all_agent_errors_count(run) if run is not None else None
                ),
            )
        ]
    real_completed = [r for r in completed if r.get("is_control") is not True]
    has_passing = any(run_passed(r) is True for r in real_completed)
    if not has_passing and real_completed:
        newest_real = max(real_completed, key=lambda r: r.get("created_at") or "")
        if newest_real.get("verdict") == "INCONCLUSIVE" or has_judge_errors(newest_real):
            raw_id = newest_real.get("run_id")
            run_id = raw_id if isinstance(raw_id, str) and raw_id else None
            rid = run_id or "latest"
            counts = newest_real.get("counts")
            j_err = counts.get("judge_errors") if isinstance(counts, Mapping) else 0
            if isinstance(j_err, int) and not isinstance(j_err, bool) and j_err > 0:
                detail = f"{j_err} judge {'error' if j_err == 1 else 'errors'}"
            else:
                detail = "required metrics were not evaluated"
            created = newest_real.get("created_at")
            return [
                EvalAttentionBlocker(
                    kind=EVAL_INCONCLUSIVE,
                    signal_id=lifecycle_blocker_signal_id(
                        agent, EVAL_INCONCLUSIVE, run_id, run=newest_real
                    ),
                    reason=f"Eval run {rid} is inconclusive: {detail}.",
                    run_id=run_id,
                    created_at=created if isinstance(created, str) and created else None,
                )
            ]
    return []


def _blockers(
    agent: str,
    facts: _Facts,
    policy: LifecyclePolicy,
    now: datetime.datetime,
    alerts_covered: bool | None,
) -> list[dict[str, Any]]:
    eval_blockers = _eval_attention_blockers_from(
        agent, facts.runs, facts.completed, facts.verdict
    )
    blockers: list[dict[str, Any]] = [
        {"kind": b.kind, "signal_id": b.signal_id, "reason": b.reason}
        for b in eval_blockers
    ]
    if facts.verdict.verdict not in (REGRESSED, BELOW_GATE) and facts.completed:
        blockers += _stale(facts, policy, now)
    prod_serving = [e for e in facts.serving if facts.tier(e) == PROD]
    if alerts_covered is False and prod_serving:
        blockers.append(
            {
                "kind": ALERT_MISSING,
                "signal_id": None,
                "reason": f"No alert policy covers {', '.join(sorted(prod_serving))}.",
            }
        )
    return blockers


def _stale(
    facts: _Facts, policy: LifecyclePolicy, now: datetime.datetime
) -> list[dict[str, Any]]:
    """An `eval.stale` blocker for each serving environment with no recent covering run."""
    newest = max((_run_time(r) for r in facts.completed if _run_time(r)), default=None)
    unjudged = _unjudged_only(facts.completed)
    blockers = []
    for env in sorted(facts.serving):
        row = facts.serving[env]
        since = facts.live_since(env)
        if _row_eval_coverage(
            facts.runs,
            row,
            now=now,
            window_days=policy.coverage_days,
            allow_unjudged=unjudged,
        ):
            continue
        reason = (
            f"Newest run predates the revision {env} serves."
            if newest is not None and since is not None and newest < since
            else f"No {'eval' if unjudged else 'passing eval'} run on the revision "
            f"{env} serves in the last {policy.coverage_days} days."
        )
        blockers.append({"kind": STALE, "signal_id": None, "reason": reason})
    return blockers


def _loop(facts: _Facts) -> dict[str, Any]:
    """The return step: closed by an eval on production trajectories since the prod revision went live."""
    prod = [e for e in sorted(facts.serving) if facts.tier(e) == PROD]
    if not prod:
        return {"closes": {"done": False, "evidence": None}, "lap": 0}
    lap = max(_revisions(facts.serving[e]) for e in prod)
    live = [t for e in prod if (t := facts.live_since(e)) is not None]
    since = max(live) if live else None
    closing = [
        r
        for r in facts.completed
        if _from_production(r)
        and (at := _run_time(r)) is not None
        and (since is None or at >= since)
    ]
    run = max(closing, key=lambda r: r.get("created_at") or "", default=None)
    evidence = (
        {"run_id": run["run_id"], "at": run.get("created_at")}
        if run is not None
        else None
    )
    return {"closes": {"done": run is not None, "evidence": evidence}, "lap": lap}


def _next_action(
    stage: str | None,
    facts: _Facts,
    blockers: Sequence[Mapping[str, Any]],
    loop: Mapping[str, Any],
    *,
    eval_passed: bool = True,
) -> dict[str, str] | None:
    if stage is None:
        return None
    kinds = {b["kind"] for b in blockers}
    if REGRESSION in kinds:
        return {"label": "Review the regressed eval run", "route": "eval-runs"}
    if EVAL_BELOW_GATE in kinds:
        return {"label": "Review the failing eval run", "route": "eval-runs"}
    if EVAL_INCONCLUSIVE in kinds:
        return {"label": "Run an eval", "route": "eval-runs"}
    if STALE in kinds:
        return {"label": "Run evals on the deployed revision", "route": "eval-runs"}
    if ALERT_MISSING in kinds:
        return {"label": "Add an alert policy", "route": "monitoring"}
    if not facts.deployable:
        if facts.has_evals or facts.runs:
            return {"label": "Open eval runs", "route": "eval-runs"}
        if facts.has_traces:
            return {"label": "Open traces", "route": "traces"}
        return None
    if stage == BUILD:
        real_runs = [
            r
            for r in facts.runs
            if r.get("is_control") is not True
            and r.get("state") not in ("RUNNING", "STOPPED")
        ]
        if not any(_dataset(r) for r in real_runs):
            if any(_dataset(r) for r in facts.runs):
                return {"label": "Run an eval", "route": "eval-runs"}
            return {"label": "Add an eval dataset", "route": "datasets"}
        return {"label": "Run evals", "route": "eval-runs"}
    if stage == EVALUATE:
        return {
            "label": "Deploy the agent",
            "route": "deployments",
            "env": facts.next_target_env() or facts.target_ship_env(),
        }
    if stage in (SHIP, OPERATE) and not eval_passed:
        return {"label": "Run evals", "route": "eval-runs"}
    if stage == SHIP:
        return {
            "label": "Deploy to prod",
            "route": "deployments",
            "env": facts.target_prod_env(),
        }
    prod_env = facts.primary_prod_env()
    env_part = {"env": prod_env} if prod_env else {}
    if loop["closes"]["done"]:
        return {"label": "Review the traces that failed", "route": "traces", **env_part}
    return {
        "label": "Turn failed traces into eval cases",
        "route": "traces",
        **env_part,
    }


def _entered_at(stage: str | None, gates: Sequence[Mapping[str, Any]]) -> str | None:
    """When the agent first met its stage's gate, as far as the facts tell."""
    if stage is None:
        return None
    times = [g["_at"] for g in gates if g["stage"] == stage and g["passed"] and g["_at"]]
    if not times:
        return None
    return min(times).astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")


def _unstaged() -> dict[str, Any]:
    return {
        "stage": None,
        "entered_at": None,
        "gates": [],
        "blockers": [],
        "next_action": None,
        "loop": {"closes": {"done": False, "evidence": None}, "lap": 0},
    }


def _revisions(row: Mapping[str, Any]) -> int:
    """How many revisions the row's service has had: Cloud Run's generation, else 1."""
    match = _CLOUD_RUN_REVISION.search(str(row.get("active_revision") or ""))
    return int(match.group(1)) if match else 1


def _from_production(run: Mapping[str, Any]) -> bool:
    labels = run.get("labels")
    if not isinstance(labels, Mapping):
        return False
    return any(labels.get(k) == v for k, v in _PRODUCTION_LABELS)


def _dataset(run: Mapping[str, Any]) -> str | None:
    dataset = run.get("dataset")
    found = dataset.get("id") if isinstance(dataset, Mapping) else None
    return found if isinstance(found, str) and found else None


def _run_time(run: Mapping[str, Any]) -> datetime.datetime | None:
    return parse_time(run.get("finished_at") or run.get("created_at"))
