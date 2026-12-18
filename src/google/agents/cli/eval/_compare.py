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

"""Pure eval comparison math and bundle diffing shared with ACC.

Loads permutation test constants and infrastructure exception classes from the
bundled contract rules (`_compare_rules.json`, kept byte-identical to
`contracts/proposed-cli/eval-compare-rules.json`).
"""

from __future__ import annotations

import importlib.resources
import json
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from google.agents.cli.eval._run_model import (
    NormalizedBundle,
    builtin_metric_catalog,
)

_EPSILON = 1e-9
_METRIC_PREFIX = "metric/"
_EXCLUDED_TRIAL_STATUSES = frozenset({"INFRA_EXCLUDED", "JUDGE_ERROR"})
_SCORING_PRODUCERS = frozenset(
    {"EVALUATOR_MODEL", "DETERMINISTIC_RULE", "BENCHMARK_ORACLE"}
)
_SCORING_VERDICTS = frozenset({"POSITIVE", "NEGATIVE"})


def _load_compare_rules() -> dict[str, Any]:
    raw = (
        importlib.resources.files(__package__ or "google.agents.cli.eval")
        .joinpath("_compare_rules.json")
        .read_text(encoding="utf-8")
    )
    return json.loads(raw)


_RULES = _load_compare_rules()
_VERDICT_RULES = _RULES["verdicts"]
_AGENT_ERROR_RULES = _RULES["agent_errors"]
_PERM_RULES = _RULES["permutation"]
_INFRA_RULES = _RULES["infra_exceptions"]

VERDICT_BETTER: str = str(_VERDICT_RULES["better"])
VERDICT_WORSE: str = str(_VERDICT_RULES["worse"])
VERDICT_SAME: str = str(_VERDICT_RULES["same"])
VERDICT_UNCLEAR: str = str(_VERDICT_RULES["unclear"])

AGENT_ERROR_METRIC: str = str(_AGENT_ERROR_RULES["name"])
AGENT_ERROR_LABEL: str = str(_AGENT_ERROR_RULES["label"])
AGENT_ERROR_DIRECTION: str = str(_AGENT_ERROR_RULES["direction"])
AGENT_ERROR_UNIT: str = str(_AGENT_ERROR_RULES["unit"])
AGENT_ERROR_SHOW_WHEN_NONZERO: bool = bool(_AGENT_ERROR_RULES["show_when_nonzero"])
AGENT_ERROR_ALL_CRASH_IS_WORSE: bool = bool(
    _AGENT_ERROR_RULES["all_crash_vs_clean_is_worse"]
)

PERM_ITERATIONS: int = int(_PERM_RULES["iterations"])
PERM_SEED: int = int(_PERM_RULES["seed"])
NOISE_P: float = float(_PERM_RULES["alpha"])
EARLY_STOP_MIN_STRATA: int = int(_PERM_RULES["early_stop_min_strata"])
EARLY_STOP_CHECKPOINTS: tuple[int, ...] = tuple(
    int(x) for x in _PERM_RULES["early_stop_checkpoints"]
)
EARLY_STOP_SIGMA: float = float(_PERM_RULES["early_stop_sigma"])
TIE: float = float(_PERM_RULES["tie"])
INFRA_EXCEPTIONS: frozenset[str] = frozenset(
    [*_INFRA_RULES["rig"], *_INFRA_RULES["verifier"]]
)


@dataclass(frozen=True)
class MetricDelta:
    name: str
    baseline: float | None
    candidate: float | None
    delta: float | None
    direction: str
    status: str
    p_value: float | None = None
    shared_cases: int = 0
    total_cases: int = 0
    trials: int = 0


@dataclass(frozen=True)
class CaseMetricDelta:
    metric: str
    baseline: float | None
    candidate: float | None
    delta: float | None
    status: str


@dataclass(frozen=True)
class CaseChange:
    case_id: str
    kind: str
    baseline_outcome: str | None
    candidate_outcome: str | None
    metric_deltas: tuple[CaseMetricDelta, ...] = ()


@dataclass(frozen=True)
class BundleComparison:
    metrics: tuple[MetricDelta, ...]
    case_changes: tuple[CaseChange, ...]
    unchanged_cases: int
    directions: Mapping[str, str]


def diff_dicts(
    base: Mapping[str, Any], cand: Mapping[str, Any], prefix: str = ""
) -> dict[str, Any]:
    """Compute a recursive diff between two eval result dicts.

    Nested dicts are diffed recursively with dotted key paths.
    Numeric changes include a delta (e.g., "+0.07" or "-0.03").
    """
    differences: dict[str, Any] = {}

    all_keys = set(base.keys()) | set(cand.keys())
    for key in sorted(all_keys):
        full_key = f"{prefix}{key}" if not prefix else f"{prefix}.{key}"
        base_val = base.get(key)
        cand_val = cand.get(key)

        if base_val == cand_val:
            continue

        if isinstance(base_val, dict) and isinstance(cand_val, dict):
            nested = diff_dicts(base_val, cand_val, prefix=full_key)
            differences.update(nested["differences"])
            continue

        entry: dict[str, Any] = {"baseline": base_val, "candidate": cand_val}
        if (
            isinstance(base_val, (int, float))
            and not isinstance(base_val, bool)
            and isinstance(cand_val, (int, float))
            and not isinstance(cand_val, bool)
        ):
            delta = cand_val - base_val
            entry["delta"] = f"+{delta}" if delta >= 0 else str(delta)
        differences[full_key] = entry

    if prefix:
        return {"differences": differences}

    return {
        "baseline_keys": sorted(base.keys()),
        "candidate_keys": sorted(cand.keys()),
        "differences": differences,
        "changed_keys": sorted(differences.keys()),
        "unchanged_keys": sorted(k for k in all_keys if k not in differences),
    }


def _non_empty_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item]


def _format_code_revision(code: Any) -> str | None:
    if not isinstance(code, Mapping):
        return None
    commit = _non_empty_str(code.get("commit"))
    if not commit:
        return None
    short = commit[:7]
    branch = _non_empty_str(code.get("branch"))
    rev = f"{branch} @ {short}" if branch else short
    if code.get("dirty") is True:
        return f"{rev} (dirty)"
    return rev


def diff_run_configs(
    base_run: Mapping[str, Any], cand_run: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Return ordered human-readable config/code changes between two normalized runs."""
    changes: list[dict[str, Any]] = []

    def _agent_map(run: Mapping[str, Any]) -> Mapping[str, Any]:
        raw = run.get("agent")
        return raw if isinstance(raw, Mapping) else {}

    def _cfg_map(run: Mapping[str, Any]) -> Mapping[str, Any]:
        raw = _agent_map(run).get("config")
        return raw if isinstance(raw, Mapping) else {}

    def _inf_map(run: Mapping[str, Any]) -> Mapping[str, Any]:
        raw = run.get("inference")
        return raw if isinstance(raw, Mapping) else {}

    base_agent = _agent_map(base_run)
    cand_agent = _agent_map(cand_run)
    base_cfg = _cfg_map(base_run)
    cand_cfg = _cfg_map(cand_run)
    base_inf = _inf_map(base_run)
    cand_inf = _inf_map(cand_run)

    def _add_scalar(
        key: str, label: str, b_val: Any, c_val: Any, *, require_both: bool = False
    ) -> None:
        if require_both and (b_val is None or c_val is None):
            return
        if b_val != c_val:
            changes.append(
                {
                    "key": key,
                    "label": label,
                    "kind": "scalar",
                    "baseline": b_val,
                    "candidate": c_val,
                }
            )

    def _add_list(key: str, label: str, b_items: list[str], c_items: list[str]) -> None:
        if b_items == c_items:
            return
        b_set = set(b_items)
        c_set = set(c_items)
        added = sorted(c_set - b_set)
        removed = sorted(b_set - c_set)
        if not added and not removed:
            return
        changes.append(
            {
                "key": key,
                "label": label,
                "kind": "list",
                "baseline": b_items,
                "candidate": c_items,
                "added": added,
                "removed": removed,
            }
        )

    b_model = _non_empty_str(base_agent.get("model")) or _non_empty_str(
        base_cfg.get("model_name")
    )
    c_model = _non_empty_str(cand_agent.get("model")) or _non_empty_str(
        cand_cfg.get("model_name")
    )
    _add_scalar("model", "Model", b_model, c_model, require_both=True)

    b_cfg_model = _non_empty_str(base_inf.get("configured_model")) or _non_empty_str(
        base_cfg.get("configured_model")
    )
    c_cfg_model = _non_empty_str(cand_inf.get("configured_model")) or _non_empty_str(
        cand_cfg.get("configured_model")
    )
    _add_scalar(
        "configured_model",
        "Configured model",
        b_cfg_model,
        c_cfg_model,
        require_both=True,
    )

    _add_scalar(
        "preset",
        "Preset",
        _non_empty_str(base_cfg.get("preset")),
        _non_empty_str(cand_cfg.get("preset")),
    )

    # Instructions (single string or per-agent mapping) + Harbor extra_instructions
    b_instr = base_cfg.get("instructions")
    c_instr = cand_cfg.get("instructions")
    if isinstance(b_instr, Mapping) or isinstance(c_instr, Mapping):
        b_map = (
            dict(b_instr)
            if isinstance(b_instr, Mapping)
            else ({"root": b_instr} if isinstance(b_instr, str) and b_instr else {})
        )
        c_map = (
            dict(c_instr)
            if isinstance(c_instr, Mapping)
            else ({"root": c_instr} if isinstance(c_instr, str) and c_instr else {})
        )
        for ag in sorted(set(b_map) | set(c_map)):
            b_txt = b_map.get(ag) if isinstance(b_map.get(ag), str) else ""
            c_txt = c_map.get(ag) if isinstance(c_map.get(ag), str) else ""
            if b_txt != c_txt:
                changes.append(
                    {
                        "key": f"instructions.{ag}",
                        "label": f"Instructions ({ag})",
                        "kind": "text",
                        "baseline": b_txt,
                        "candidate": c_txt,
                    }
                )
    else:
        b_txt = b_instr if isinstance(b_instr, str) else ""
        c_txt = c_instr if isinstance(c_instr, str) else ""
        if b_txt != c_txt:
            changes.append(
                {
                    "key": "instructions",
                    "label": "Instructions",
                    "kind": "text",
                    "baseline": b_txt,
                    "candidate": c_txt,
                }
            )

    b_extra = _str_list(base_cfg.get("extra_instructions"))
    c_extra = _str_list(cand_cfg.get("extra_instructions"))
    if b_extra != c_extra:
        changes.append(
            {
                "key": "extra_instructions",
                "label": "Instructions",
                "kind": "text",
                "baseline": "\n".join(b_extra),
                "candidate": "\n".join(c_extra),
            }
        )

    for key, label in (
        ("tools", "Tools"),
        ("sub_agents", "Sub-agents"),
        ("capabilities", "Capabilities"),
        ("skills", "Skills"),
        ("mcp_servers", "MCP servers"),
    ):
        _add_list(key, label, _str_list(base_cfg.get(key)), _str_list(cand_cfg.get(key)))

    for map_key, prefix in (("settings", "settings."), ("kwargs", "kwargs.")):
        b_nested = base_cfg.get(map_key)
        c_nested = cand_cfg.get(map_key)
        b_dict = b_nested if isinstance(b_nested, Mapping) else {}
        c_dict = c_nested if isinstance(c_nested, Mapping) else {}
        for sk in sorted(set(b_dict) | set(c_dict)):
            if b_dict.get(sk) != c_dict.get(sk):
                _add_scalar(
                    f"{prefix}{sk}",
                    str(sk),
                    b_dict.get(sk),
                    c_dict.get(sk),
                )

    _add_list(
        "env",
        "Environment variables",
        _str_list(base_cfg.get("env")),
        _str_list(cand_cfg.get("env")),
    )

    b_rev = _format_code_revision(base_run.get("code"))
    c_rev = _format_code_revision(cand_run.get("code"))
    _add_scalar("revision", "Code revision", b_rev, c_rev)

    raw_b_code = base_run.get("code")
    raw_c_code = cand_run.get("code")
    b_code: Mapping[str, Any] = raw_b_code if isinstance(raw_b_code, Mapping) else {}
    c_code: Mapping[str, Any] = raw_c_code if isinstance(raw_c_code, Mapping) else {}
    _add_list(
        "changed_files",
        "Modified files",
        _str_list(b_code.get("changed_files")),
        _str_list(c_code.get("changed_files")),
    )

    return changes


def extract_explicit_directions(raw: Mapping[str, Any]) -> dict[str, str]:
    """Read explicit metric directions from a raw `run.json` or legacy result dict."""
    grading = raw.get("grading")
    if not isinstance(grading, Mapping):
        return {}
    metrics = grading.get("metrics")
    if not isinstance(metrics, list):
        return {}
    directions: dict[str, str] = {}
    for entry in metrics:
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        direction = entry.get("direction")
        if isinstance(name, str) and name and isinstance(direction, str):
            norm = direction.strip().lower()
            if norm in ("higher", "lower"):
                directions[name] = norm
    return directions


def _catalog_directions() -> dict[str, str]:
    return {
        name.lower(): direction
        for name, (direction, _unit) in builtin_metric_catalog().items()
    }


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def stratified_permutation_p(
    strata: Sequence[tuple[Sequence[float], Sequence[float]]],
    *,
    iterations: int = PERM_ITERATIONS,
    seed: int = PERM_SEED,
    early_stop: bool = True,
) -> float | None:
    """Two-sided stratified permutation test matching ACC's `stratifiedPermutationP`.

    Computes `(S - B) / nc - B / nb` per stratum (preserving exact IEEE-754
    tie counting at large magnitudes such as tokens/ms) and, for large suites
    (`>= 20` shared cases), uses 5-sigma sequential stopping around `alpha = 0.05`.
    """
    pools: list[tuple[list[float], int, int, float]] = []
    observed_sum = 0.0
    for b, c in strata:
        if not b or not c:
            continue
        nb = len(b)
        nc = len(c)
        pool = list(b) + list(c)
        total_sum = sum(pool)
        observed_sum += sum(c) / nc - sum(b) / nb
        pools.append((pool, nb, nc, total_sum))
    n_pools = len(pools)
    if not n_pools:
        return None
    observed = observed_sum / n_pools
    if abs(observed) <= TIE:
        return 1.0

    rng = random.Random(seed)
    shuffle = rng.shuffle
    thr = abs(observed) - TIE
    hits = 0
    checkpoints = (
        EARLY_STOP_CHECKPOINTS
        if early_stop and n_pools >= EARLY_STOP_MIN_STRATA and iterations > 500
        else ()
    )
    cp_idx = 0
    first_nb = pools[0][1]
    uniform_nb = first_nb if all(nb == first_nb for _, nb, _, _ in pools) else 0

    for step in range(1, iterations + 1):
        tot = 0.0
        if uniform_nb == 1:
            for pool, _, nc, total_sum in pools:
                shuffle(pool)
                b_sum = pool[0]
                tot += (total_sum - b_sum) / nc - b_sum
        elif uniform_nb == 2:
            for pool, _, nc, total_sum in pools:
                shuffle(pool)
                b_sum = pool[0] + pool[1]
                tot += (total_sum - b_sum) / nc - b_sum / 2
        elif uniform_nb == 3:
            for pool, _, nc, total_sum in pools:
                shuffle(pool)
                b_sum = pool[0] + pool[1] + pool[2]
                tot += (total_sum - b_sum) / nc - b_sum / 3
        else:
            for pool, nb, nc, total_sum in pools:
                shuffle(pool)
                b_sum = sum(pool[:nb])
                tot += (total_sum - b_sum) / nc - b_sum / nb
        if abs(tot / n_pools) >= thr:
            hits += 1
        if cp_idx < len(checkpoints) and step == checkpoints[cp_idx]:
            cp_idx += 1
            p_hat = (hits + 1) / (step + 1)
            margin = EARLY_STOP_SIGMA * math.sqrt(NOISE_P * (1.0 - NOISE_P) / step)
            if p_hat > NOISE_P + margin or p_hat < NOISE_P - margin:
                return p_hat
    return (hits + 1) / (iterations + 1)


def _parse_bundle_trials(
    bundle: NormalizedBundle,
) -> list[tuple[str, str, dict[str, float]]]:
    """Parse trials matching ACC's `hubBundles.ts:trialOf` and `experimentStats.ts:classify`."""
    parsed: list[tuple[str, str, dict[str, float]]] = []
    for trial in bundle.cases:
        cid = str(trial.get("case_id") or "")
        if not cid:
            continue
        raw_status = trial.get("status")
        status = raw_status if isinstance(raw_status, str) else ""
        if status in _EXCLUDED_TRIAL_STATUSES:
            continue
        if status == "AGENT_ERROR":
            raw_err = trial.get("error")
            exc = raw_err if raw_err is not None else status
            if not exc:
                kind = "ok"
            elif isinstance(exc, str) and exc in INFRA_EXCEPTIONS:
                kind = "infra"
            else:
                kind = "agent"
        else:
            kind = "ok"

        rewards: dict[str, float] = {}
        for ann in trial.get("annotations") or []:
            if not isinstance(ann, Mapping):
                continue
            prod = ann.get("producer")
            if not isinstance(prod, str) or prod not in _SCORING_PRODUCERS:
                continue
            verdict = str(ann.get("verdict") or "")
            key = str(ann.get("key") or "")
            raw_score = _as_finite_float(ann.get("score"))
            scored_verdict = verdict in _SCORING_VERDICTS or (
                verdict == "INFORMATIONAL"
                and status == "OK"
                and raw_score is not None
                and key.startswith(_METRIC_PREFIX)
            )
            if not scored_verdict:
                continue
            m_name = key.removeprefix(_METRIC_PREFIX)
            if not m_name:
                continue
            if raw_score is not None:
                rewards[m_name] = raw_score
            else:
                passed = ann.get("passed")
                if isinstance(passed, bool):
                    rewards[m_name] = 1.0 if passed else 0.0
                else:
                    rewards[m_name] = 1.0 if verdict == "POSITIVE" else 0.0
        parsed.append((cid, kind, rewards))
    return parsed


def _extract_case_trials_pair(
    base_bundle: NormalizedBundle,
    cand_bundle: NormalizedBundle,
) -> tuple[
    dict[str, dict[str, list[float]]],
    dict[str, dict[str, list[float]]],
    dict[str, list[float]],
    dict[str, list[float]],
]:
    """Return per-metric trial lists plus per-case agent-error indicators (`1.0` agent error, `0.0` ok)."""

    def _score_bundle(
        parsed: list[tuple[str, str, dict[str, float]]],
    ) -> tuple[dict[str, dict[str, list[float]]], dict[str, list[float]]]:
        by_metric: dict[str, dict[str, list[float]]] = {}
        agent_errors: dict[str, list[float]] = {}
        for cid, kind, rewards in parsed:
            if kind in ("ok", "agent"):
                agent_errors.setdefault(cid, []).append(1.0 if kind == "agent" else 0.0)
            # Unscored trials (including crashed AGENT_ERROR trials with no
            # rewards) have no score, never an imputed 0.0.
            if kind in ("ok", "agent") and rewards:
                for m_name, val in rewards.items():
                    by_metric.setdefault(m_name, {}).setdefault(cid, []).append(val)
        return by_metric, agent_errors

    b_metrics, b_errs = _score_bundle(_parse_bundle_trials(base_bundle))
    c_metrics, c_errs = _score_bundle(_parse_bundle_trials(cand_bundle))
    return b_metrics, c_metrics, b_errs, c_errs


def _fallback_error_rate(bundle: NormalizedBundle) -> float | None:
    rate = _as_finite_float(bundle.run.get("error_rate"))
    if rate is not None:
        return rate
    counts = bundle.run.get("counts")
    if not isinstance(counts, Mapping):
        return None
    scheduled = counts.get("scheduled")
    total = (
        scheduled
        if isinstance(scheduled, int) and not isinstance(scheduled, bool)
        else counts.get("total")
    )
    infra = counts.get("infra_excluded")
    infra_n = infra if isinstance(infra, int) and not isinstance(infra, bool) else 0
    judge_err = counts.get("judge_errors")
    judge_n = (
        judge_err if isinstance(judge_err, int) and not isinstance(judge_err, bool) else 0
    )
    agent_err = counts.get("agent_errors")
    if isinstance(agent_err, int) and not isinstance(agent_err, bool):
        errored: Any = agent_err
    else:
        raw_errored = counts.get("errored")
        errored = (
            max(0, raw_errored - judge_n)
            if isinstance(raw_errored, int) and not isinstance(raw_errored, bool)
            else None
        )
    if (
        isinstance(total, int)
        and not isinstance(total, bool)
        and isinstance(errored, int)
        and not isinstance(errored, bool)
    ):
        counted = total - infra_n - judge_n
        if counted > 0:
            return errored / counted
    return None


def _compare_agent_errors(
    base: NormalizedBundle,
    cand: NormalizedBundle,
    b_err_cases: Mapping[str, list[float]],
    c_err_cases: Mapping[str, list[float]],
) -> MetricDelta | None:
    """Compare agent error rates (lower is better, stratified permutation test)."""
    b_vals = [v for xs in b_err_cases.values() for v in xs]
    c_vals = [v for xs in c_err_cases.values() for v in xs]
    b_rate = sum(b_vals) / len(b_vals) if b_vals else _fallback_error_rate(base)
    c_rate = sum(c_vals) / len(c_vals) if c_vals else _fallback_error_rate(cand)
    if b_rate is None or c_rate is None:
        return None
    if AGENT_ERROR_SHOW_WHEN_NONZERO and b_rate <= TIE and c_rate <= TIE:
        return None

    shared_case_ids = sorted(set(b_err_cases) & set(c_err_cases))
    total_cases = len(set(b_err_cases) | set(c_err_cases))
    strata = [(b_err_cases[cid], c_err_cases[cid]) for cid in shared_case_ids]
    trials = sum(len(b) + len(c) for b, c in strata)
    all_crash_vs_clean = AGENT_ERROR_ALL_CRASH_IS_WORSE and (
        (c_rate >= 1.0 - TIE and b_rate <= TIE) or (b_rate >= 1.0 - TIE and c_rate <= TIE)
    )
    if strata:
        shared_b = sum(sum(b) / len(b) for b, _ in strata) / len(strata)
        shared_c = sum(sum(c) / len(c) for _, c in strata) / len(strata)
        # When crashes occurred only in unshared cases, shared cases cannot explain
        # the differing run-level rates: report both run rates as unclear (never "same").
        if shared_b <= TIE and shared_c <= TIE and (b_rate > TIE or c_rate > TIE):
            return MetricDelta(
                name=AGENT_ERROR_METRIC,
                baseline=b_rate,
                candidate=c_rate,
                delta=None,
                direction=AGENT_ERROR_DIRECTION,
                status=VERDICT_UNCLEAR,
                p_value=None,
                shared_cases=len(shared_case_ids),
                total_cases=total_cases,
                trials=trials,
            )
        b_out, c_out = shared_b, shared_c
        strata_delta = shared_c - shared_b
        if abs(strata_delta) <= TIE:
            delta: float | None = 0.0
            p_value: float | None = 1.0
            status = VERDICT_SAME
        else:
            delta = strata_delta
            p_value = stratified_permutation_p(strata)
            if (p_value is not None and p_value < NOISE_P) or all_crash_vs_clean:
                is_better = delta < 0 if AGENT_ERROR_DIRECTION == "lower" else delta > 0
                status = VERDICT_BETTER if is_better else VERDICT_WORSE
            else:
                status = VERDICT_UNCLEAR
    else:
        b_out, c_out = b_rate, c_rate
        p_value = None
        if all_crash_vs_clean:
            delta = c_rate - b_rate
            is_better = delta < 0 if AGENT_ERROR_DIRECTION == "lower" else delta > 0
            status = VERDICT_BETTER if is_better else VERDICT_WORSE
        else:
            delta = None
            status = VERDICT_UNCLEAR

    return MetricDelta(
        name=AGENT_ERROR_METRIC,
        baseline=b_out,
        candidate=c_out,
        delta=delta,
        direction=AGENT_ERROR_DIRECTION,
        status=status,
        p_value=p_value,
        shared_cases=len(shared_case_ids),
        total_cases=total_cases,
        trials=trials,
    )


def _delta_status(
    base_val: float | None,
    cand_val: float | None,
    direction: str,
    *,
    in_base: bool = True,
    in_cand: bool = True,
    p_value: float | None = None,
    require_significance: bool = False,
) -> tuple[float | None, str]:
    if not in_base:
        return None, "added"
    if not in_cand:
        return None, "removed"
    if base_val is None or cand_val is None:
        return None, "n/a"
    delta = cand_val - base_val
    if abs(delta) < _EPSILON:
        return 0.0, VERDICT_SAME
    if require_significance and (p_value is None or p_value >= NOISE_P):
        return delta, VERDICT_UNCLEAR
    is_better = delta < 0 if direction == "lower" else delta > 0
    return delta, (VERDICT_BETTER if is_better else VERDICT_WORSE)


def _resolve_direction(
    name: str,
    *,
    explicit_directions: Mapping[str, str],
    base_metric: Mapping[str, Any] | None,
    cand_metric: Mapping[str, Any] | None,
    catalog_dirs: Mapping[str, str],
) -> str:
    if name in explicit_directions:
        return explicit_directions[name]
    cat = catalog_dirs.get(name.lower())
    if cat is not None:
        return cat
    for entry in (cand_metric, base_metric):
        if entry is not None and str(entry.get("direction") or "").lower() == "lower":
            return "lower"
    return "higher"


def _compare_metrics(
    base: NormalizedBundle,
    cand: NormalizedBundle,
    *,
    explicit_directions: Mapping[str, str],
    catalog_dirs: Mapping[str, str],
) -> tuple[list[MetricDelta], dict[str, str]]:
    base_metrics = {
        str(m["name"]): m
        for m in base.run.get("metrics") or []
        if isinstance(m, Mapping) and m.get("name")
    }
    cand_metrics = {
        str(m["name"]): m
        for m in cand.run.get("metrics") or []
        if isinstance(m, Mapping) and m.get("name")
    }
    ordered_names = list(base_metrics.keys()) + [
        name for name in cand_metrics if name not in base_metrics
    ]

    directions: dict[str, str] = {}
    for name in ordered_names:
        directions[name] = _resolve_direction(
            name,
            explicit_directions=explicit_directions,
            base_metric=base_metrics.get(name),
            cand_metric=cand_metrics.get(name),
            catalog_dirs=catalog_dirs,
        )
    base_trials, cand_trials, base_err_cases, cand_err_cases = _extract_case_trials_pair(
        base, cand
    )
    for extra in (*base_trials.keys(), *cand_trials.keys()):
        if extra not in directions:
            ordered_names.append(extra)
            directions[extra] = _resolve_direction(
                extra,
                explicit_directions=explicit_directions,
                base_metric=base_metrics.get(extra),
                cand_metric=cand_metrics.get(extra),
                catalog_dirs=catalog_dirs,
            )

    def _trial_mean(by_case: Mapping[str, list[float]]) -> float | None:
        vals = [v for xs in by_case.values() for v in xs]
        return sum(vals) / len(vals) if vals else None

    deltas: list[MetricDelta] = []
    for name in ordered_names:
        bm = base_metrics.get(name)
        cm = cand_metrics.get(name)
        direction = directions[name]
        b_cases = base_trials.get(name, {})
        c_cases = cand_trials.get(name, {})
        in_base = bm is not None or bool(b_cases)
        in_cand = cm is not None or bool(c_cases)
        b_mean = (
            _trial_mean(b_cases)
            if b_cases
            else (_as_finite_float(bm.get("mean")) if bm is not None else None)
        )
        c_mean = (
            _trial_mean(c_cases)
            if c_cases
            else (_as_finite_float(cm.get("mean")) if cm is not None else None)
        )

        if not in_base:
            deltas.append(
                MetricDelta(
                    name=name,
                    baseline=None,
                    candidate=c_mean,
                    delta=None,
                    direction=direction,
                    status="added",
                )
            )
            continue
        if not in_cand:
            deltas.append(
                MetricDelta(
                    name=name,
                    baseline=b_mean,
                    candidate=None,
                    delta=None,
                    direction=direction,
                    status="removed",
                )
            )
            continue

        shared_case_ids = sorted(set(b_cases) & set(c_cases))
        total_cases = len(set(b_cases) | set(c_cases))
        strata = [(b_cases[cid], c_cases[cid]) for cid in shared_case_ids]
        trials = sum(len(b) + len(c) for b, c in strata)
        if strata:
            # Show baseline and candidate means over the same shared scored cases as the paired delta.
            shared_b = sum(sum(b) / len(b) for b, _ in strata) / len(strata)
            shared_c = sum(sum(c) / len(c) for _, c in strata) / len(strata)
            b_out, c_out = shared_b, shared_c
            strata_delta = shared_c - shared_b
            if abs(strata_delta) <= TIE:
                delta: float | None = 0.0
                p_value: float | None = 1.0
                status = VERDICT_SAME
            else:
                delta = strata_delta
                p_value = stratified_permutation_p(strata)
                if p_value is None or p_value >= NOISE_P:
                    status = VERDICT_UNCLEAR
                else:
                    is_better = delta < 0 if direction == "lower" else delta > 0
                    status = VERDICT_BETTER if is_better else VERDICT_WORSE
        else:
            b_out, c_out = b_mean, c_mean
            p_value = None
            delta, status = _delta_status(
                b_mean,
                c_mean,
                direction,
                in_base=True,
                in_cand=True,
                p_value=None,
                require_significance=True,
            )

        deltas.append(
            MetricDelta(
                name=name,
                baseline=b_out,
                candidate=c_out,
                delta=delta,
                direction=direction,
                status=status,
                p_value=p_value,
                shared_cases=len(shared_case_ids),
                total_cases=total_cases,
                trials=trials,
            )
        )
    err_delta = _compare_agent_errors(base, cand, base_err_cases, cand_err_cases)
    if err_delta is not None:
        deltas.append(err_delta)
        directions[AGENT_ERROR_METRIC] = AGENT_ERROR_DIRECTION
    return deltas, directions


def _index_cases(
    bundle: NormalizedBundle,
) -> dict[str, tuple[str, dict[str, float | None]]]:
    """Map case_id -> (outcome_label, {metric_name: mean_score_or_none})."""
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for case in bundle.cases:
        cid = str(case.get("case_id") or "")
        if not cid:
            continue
        grouped.setdefault(cid, []).append(case)

    indexed: dict[str, tuple[str, dict[str, float | None]]] = {}
    for cid, trials in grouped.items():
        outcomes = [str(t.get("outcome") or "unknown") for t in trials]
        unique_outcomes = set(outcomes)
        if len(unique_outcomes) == 1:
            outcome_label = outcomes[0]
        elif "scored" in unique_outcomes and not ({"pass", "fail"} & unique_outcomes):
            scored_count = sum(1 for o in outcomes if o == "scored")
            outcome_label = f"{scored_count}/{len(outcomes)} scored"
        else:
            pass_count = sum(1 for o in outcomes if o == "pass")
            outcome_label = f"{pass_count}/{len(outcomes)} pass"

        scores_by_metric: dict[str, list[float]] = {}
        seen_metrics: list[str] = []
        for trial in trials:
            for ann in trial.get("annotations") or []:
                if not isinstance(ann, Mapping):
                    continue
                key = str(ann.get("key") or "")
                if not key.startswith(_METRIC_PREFIX):
                    continue
                m_name = key[len(_METRIC_PREFIX) :]
                if m_name not in scores_by_metric:
                    scores_by_metric[m_name] = []
                    seen_metrics.append(m_name)
                score = _as_finite_float(ann.get("score"))
                if score is not None:
                    scores_by_metric[m_name].append(score)

        means: dict[str, float | None] = {
            m_name: (
                sum(scores_by_metric[m_name]) / len(scores_by_metric[m_name])
                if scores_by_metric[m_name]
                else None
            )
            for m_name in seen_metrics
        }
        indexed[cid] = (outcome_label, means)
    return indexed


def _compare_cases(
    base: NormalizedBundle,
    cand: NormalizedBundle,
    directions: Mapping[str, str],
    catalog_dirs: Mapping[str, str],
) -> tuple[list[CaseChange], int]:
    base_cases = _index_cases(base)
    cand_cases = _index_cases(cand)
    ordered_ids = list(base_cases.keys()) + [
        cid for cid in cand_cases if cid not in base_cases
    ]

    changes: list[CaseChange] = []
    unchanged = 0
    for cid in ordered_ids:
        in_base = cid in base_cases
        in_cand = cid in cand_cases
        if not in_base:
            c_out, _ = cand_cases[cid]
            changes.append(
                CaseChange(
                    case_id=cid,
                    kind="added",
                    baseline_outcome=None,
                    candidate_outcome=c_out,
                )
            )
            continue
        if not in_cand:
            b_out, _ = base_cases[cid]
            changes.append(
                CaseChange(
                    case_id=cid,
                    kind="removed",
                    baseline_outcome=b_out,
                    candidate_outcome=None,
                )
            )
            continue

        b_out, b_scores = base_cases[cid]
        c_out, c_scores = cand_cases[cid]
        metric_names = list(b_scores.keys()) + [m for m in c_scores if m not in b_scores]
        m_deltas: list[CaseMetricDelta] = []
        for m_name in metric_names:
            b_val = b_scores.get(m_name)
            c_val = c_scores.get(m_name)
            m_in_base = m_name in b_scores
            m_in_cand = m_name in c_scores
            direction = (
                directions.get(m_name) or catalog_dirs.get(m_name.lower()) or "higher"
            )
            delta, status = _delta_status(
                b_val,
                c_val,
                direction,
                in_base=m_in_base,
                in_cand=m_in_cand,
            )
            if status in ("same", "n/a") and (b_val is None) == (c_val is None):
                continue
            m_deltas.append(
                CaseMetricDelta(
                    metric=m_name,
                    baseline=b_val,
                    candidate=c_val,
                    delta=delta,
                    status=status,
                )
            )

        if b_out != c_out or m_deltas:
            changes.append(
                CaseChange(
                    case_id=cid,
                    kind="changed",
                    baseline_outcome=b_out,
                    candidate_outcome=c_out,
                    metric_deltas=tuple(m_deltas),
                )
            )
        else:
            unchanged += 1
    return changes, unchanged


def compare_bundles(
    base: NormalizedBundle,
    cand: NormalizedBundle,
    *,
    explicit_directions: Mapping[str, str] | None = None,
) -> BundleComparison:
    """Compare two normalized eval Run Bundles using the shared statistical rules."""
    resolved_explicit = dict(explicit_directions) if explicit_directions else {}
    catalog_dirs = _catalog_directions()
    metrics, directions = _compare_metrics(
        base,
        cand,
        explicit_directions=resolved_explicit,
        catalog_dirs=catalog_dirs,
    )
    case_changes, unchanged_cases = _compare_cases(
        base,
        cand,
        directions,
        catalog_dirs,
    )
    return BundleComparison(
        metrics=tuple(metrics),
        case_changes=tuple(case_changes),
        unchanged_cases=unchanged_cases,
        directions=directions,
    )
