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

"""Canonical per-agent and per-deployment passing eval coverage."""

from __future__ import annotations

import datetime
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from google.agent_eval.verdicts import (
    BELOW_GATE,
    REGRESSED,
    agent_verdict,
    derive_run_verdict,
    is_unjudged_completed,
)
from google.agents.cli.eval._verdict import (
    DEFAULT_COVERAGE_DAYS,
    eval_coverage,
    parse_time,
)
from google.agents.cli.hub.fleet import REGISTERED_NO_RECORD
from google.agents.cli.hub.row_state import is_serving_row, is_unlisted_row

_COMPLETED = "COMPLETED"
_FAILED = "FAILED"


@dataclass(frozen=True)
class EvalCoverageSummary:
    """Per-agent and per-deployment passing eval coverage over the policy window."""

    per_agent: Mapping[str, bool | None]
    per_deployment: Mapping[tuple[str, str], bool | None]
    window_days: int


def is_finished_run(run: Mapping[str, Any]) -> bool:
    """True for completed runs, or FAILED runs that carry a canonical verdict."""
    state = run.get("state")
    if state == _COMPLETED:
        return True
    if state == _FAILED:
        return derive_run_verdict(run) is not None
    return False


def unjudged_only(completed: Sequence[Mapping[str, Any]]) -> bool:
    """True when every non-control finished run is completed and unjudged."""
    real_completed = [r for r in completed if r.get("is_control") is not True]
    return bool(real_completed) and all(is_unjudged_completed(r) for r in real_completed)


def is_managed_row(row: Mapping[str, Any]) -> bool:
    """Whether ACC built the row's agent: not an extension's, unlisted or unrecorded row."""
    return not (
        row.get("extension")
        or is_unlisted_row(row)
        or row.get("state") == REGISTERED_NO_RECORD
        or row.get("other_service")
    )


def row_eval_coverage(
    runs: Sequence[Mapping[str, Any]],
    row: Mapping[str, Any],
    *,
    now: datetime.datetime,
    window_days: int,
    allow_unjudged: bool,
    fallback_to_window: bool = False,
) -> bool:
    """Whether a row's deployed/local revision is covered by a recent passing eval run."""
    raw_ref = row.get("ref")
    revision = raw_ref if isinstance(raw_ref, str) and raw_ref.strip() else None
    since = parse_time(row.get("update_time") or row.get("create_time"))
    if fallback_to_window and revision is None and since is None:
        since = now - datetime.timedelta(days=window_days)
    return eval_coverage(
        runs,
        revision=revision,
        since=since,
        now=now,
        window_days=window_days,
        allow_unjudged=allow_unjudged,
    ).covered


def evaluate_eval_coverage(
    rows: Sequence[Mapping[str, Any]],
    evals_by_agent: Mapping[str, Mapping[str, Any]],
    *,
    eval_errors: Collection[str] = (),
    agents: Sequence[str] = (),
    coverage_days: int = DEFAULT_COVERAGE_DAYS,
    now: datetime.datetime | None = None,
) -> EvalCoverageSummary:
    """Compute canonical per-agent and per-deployment passing eval coverage."""
    current_time = now or datetime.datetime.now(datetime.UTC)
    error_set = set(eval_errors)
    rows_by_agent: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        agent_name = row.get("agent")
        if isinstance(agent_name, str) and agent_name:
            rows_by_agent.setdefault(agent_name, []).append(row)

    target_agents = (
        list(dict.fromkeys(agents))
        if agents
        else sorted(set(rows_by_agent) | set(evals_by_agent) | error_set)
    )
    per_agent: dict[str, bool | None] = {}
    per_deployment: dict[tuple[str, str], bool | None] = {}

    for agent_name in target_agents:
        agent_rows = rows_by_agent.get(agent_name, [])
        serving_rows = [
            r
            for r in agent_rows
            if is_serving_row(r) and isinstance(r.get("env"), str) and r.get("env")
        ]
        local_row = next(
            (r for r in agent_rows if r.get("target") == "local" and is_managed_row(r)),
            None,
        )
        evals = evals_by_agent.get(agent_name)
        if agent_name in error_set or evals is None:
            per_agent[agent_name] = None
            for row in serving_rows:
                per_deployment[agent_name, str(row["env"])] = None
            if not serving_rows and local_row is not None:
                per_deployment[agent_name, "local"] = None
            continue

        verdict = agent_verdict(evals)
        if verdict.verdict in (REGRESSED, BELOW_GATE):
            per_agent[agent_name] = False
            for row in serving_rows:
                per_deployment[agent_name, str(row["env"])] = False
            if not serving_rows and local_row is not None:
                per_deployment[agent_name, "local"] = False
            continue

        runs = tuple(r for r in evals.get("runs") or [] if isinstance(r, Mapping))
        completed = tuple(r for r in runs if is_finished_run(r))
        unjudged = unjudged_only(completed)
        if serving_rows:
            all_covered = True
            for row in serving_rows:
                env_name = str(row["env"])
                covered = row_eval_coverage(
                    runs,
                    row,
                    now=current_time,
                    window_days=coverage_days,
                    allow_unjudged=unjudged,
                    fallback_to_window=True,
                )
                key = (agent_name, env_name)
                if key in per_deployment and per_deployment[key] is not None:
                    per_deployment[key] = bool(per_deployment[key]) and covered
                else:
                    per_deployment[key] = covered
                if not covered:
                    all_covered = False
            per_agent[agent_name] = all_covered
            continue

        raw_ref = local_row.get("ref") if local_row is not None else None
        local_ref = raw_ref if isinstance(raw_ref, str) and raw_ref.strip() else None
        local_since = (
            current_time - datetime.timedelta(days=coverage_days)
            if local_ref is None
            else None
        )
        local_covered = eval_coverage(
            runs,
            revision=local_ref,
            since=local_since,
            now=current_time,
            window_days=coverage_days,
            allow_unjudged=unjudged,
        ).covered
        per_agent[agent_name] = local_covered
        if local_row is not None:
            per_deployment[agent_name, "local"] = local_covered

    return EvalCoverageSummary(
        per_agent=per_agent,
        per_deployment=per_deployment,
        window_days=coverage_days,
    )
