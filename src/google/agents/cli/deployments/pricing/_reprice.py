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

"""Shared repricing entry points for ATIF traces and Eval trial/run usage."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from google.agents.cli.deployments._atif2 import ADK_EXTENSION, is_atif2

from ._providers import price_of
from ._types import Price, Prices, parse_iso_date, pricing_metadata
from ._usage import normalize_usage, price_usage

_PRESERVED_COST_SOURCES = frozenset({"reported", "billed"})


def extract_cost_source(raw: Any) -> str | None:
    """Read optional `cost_source` from a trial, case, run, or usage mapping."""
    if not isinstance(raw, Mapping):
        return None
    for container in (raw, raw.get("usage"), raw.get("metadata"), raw.get("extra")):
        if isinstance(container, Mapping):
            val = container.get("cost_source")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def reprice_atif_estimates(
    doc: Mapping[str, Any], *, prices: Prices | None = price_of
) -> dict[str, Any]:
    """Reprice producer estimates in an ATIF 1.x or 2.0 document via `prices`.

    Preserves `reported` and `billed` entries untouched, and leaves producer
    costs intact for models absent from `prices`.
    """
    if not isinstance(doc, Mapping):
        return doc  # type: ignore[return-value]  # guard untrusted payloads before validate
    if prices is None:
        return dict(doc)
    if is_atif2(doc) and isinstance(doc.get("trajectories"), list):
        return _reprice_bundle(doc, prices)
    repriced_doc, _, _ = _reprice_trajectory(doc, prices, is_v2=is_atif2(doc))
    return repriced_doc


def reprice_eval_bundle(
    run: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
    *,
    case_cost_sources: Sequence[str | None] | None = None,
    run_cost_source: str | None = None,
    prices: Prices | None = price_of,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Reprice producer estimates in an Eval run and its cases via `prices`.

    Preserves `reported` and `billed` entries untouched, and keeps producer
    `cost_usd` intact when `prices` returns None for the run's model.
    """
    out_run = dict(run)
    out_cases = [dict(c) for c in cases]
    if prices is None:
        return out_run, out_cases

    agent = out_run.get("agent")
    model = agent.get("model") if isinstance(agent, Mapping) else None
    if not isinstance(model, str) or not model.strip():
        return out_run, out_cases

    when = parse_iso_date(out_run.get("created_at") or out_run.get("finished_at"))
    rate = prices(model, when)
    if rate is None:
        return out_run, out_cases

    changed = False
    for idx, case in enumerate(out_cases):
        src = (
            case_cost_sources[idx]
            if case_cost_sources is not None and idx < len(case_cost_sources)
            else extract_cost_source(case)
        )
        if src in _PRESERVED_COST_SOURCES:
            continue
        usage = case.get("usage")
        if not isinstance(usage, Mapping):
            continue
        cost_usd = _usage_cost(usage, rate, single_call_check=True)
        if cost_usd is None:
            continue
        out_cases[idx] = {**case, "usage": {**usage, "cost_usd": cost_usd}}
        changed = True

    eff_run_source = (
        run_cost_source if run_cost_source is not None else extract_cost_source(out_run)
    )
    run_usage = out_run.get("usage")
    if eff_run_source not in _PRESERVED_COST_SOURCES and isinstance(run_usage, Mapping):
        if changed:
            case_costs = [
                c["usage"]["cost_usd"]
                for c in out_cases
                if isinstance(c.get("usage"), Mapping)
                and _is_number(c["usage"].get("cost_usd"))
            ]
            if case_costs:
                out_run = {
                    **out_run,
                    "usage": {**run_usage, "cost_usd": round(sum(case_costs), 6)},
                }
        elif not out_cases:
            run_cost = _usage_cost(run_usage, rate, single_call_check=False)
            if run_cost is not None:
                out_run = {
                    **out_run,
                    "usage": {**run_usage, "cost_usd": round(run_cost, 6)},
                }

    return out_run, out_cases


def _usage_cost(
    usage: Mapping[str, Any], rate: Price, *, single_call_check: bool
) -> float | None:
    tok = normalize_usage(usage, dialect="eval")
    if tok is None:
        return None
    calls = _non_neg_int(usage.get("calls"))
    # Trial/run usage aggregates across calls; only apply the single-call
    # >200k long-context tier when a single call was recorded.
    long_context = (
        bool(
            rate.long_context and tok.total_input > rate.long_context["over_input_tokens"]
        )
        if single_call_check and calls == 1
        else False
    )
    return price_usage(tok, rate, long_context=long_context).total_usd


def _reprice_bundle(doc: Mapping[str, Any], prices: Prices) -> dict[str, Any]:
    fm = doc.get("final_metrics")
    if isinstance(fm, Mapping) and fm.get("cost_source") in _PRESERVED_COST_SOURCES:
        return dict(doc)
    new_trajs: list[Any] = []
    used_rates: list[Price] = []
    changed = False
    for traj in doc["trajectories"]:
        if not isinstance(traj, Mapping):
            new_trajs.append(traj)
            continue
        new_traj, rates, traj_changed = _reprice_trajectory(traj, prices, is_v2=True)
        new_trajs.append(new_traj)
        if traj_changed:
            changed = True
            used_rates.extend(rates)
    if not changed:
        return dict(doc)
    traj_fms = [
        t.get("final_metrics") if isinstance(t.get("final_metrics"), Mapping) else {}
        for t in new_trajs
        if isinstance(t, Mapping)
    ]
    total_cost = (
        sum(tfm["total_cost_usd"] for tfm in traj_fms)
        if traj_fms and all(_is_number(tfm.get("total_cost_usd")) for tfm in traj_fms)
        else None
    )
    new_fm = _with_final_cost(fm, total_cost, pricing_metadata(used_rates), is_v2=True)
    return {**doc, "trajectories": new_trajs, "final_metrics": new_fm}


def _reprice_trajectory(
    traj: Mapping[str, Any], prices: Prices, *, is_v2: bool
) -> tuple[dict[str, Any], list[Price], bool]:
    fm = traj.get("final_metrics")
    if (
        isinstance(fm, Mapping)
        and _cost_source(fm, is_v2=is_v2) in _PRESERVED_COST_SOURCES
    ):
        return dict(traj), [], False
    raw_steps = traj.get("steps")
    if not isinstance(raw_steps, list):
        return dict(traj), [], False

    traj_model = _trajectory_model(traj, is_v2=is_v2)
    new_steps: list[Any] = []
    used_rates: list[Price] = []
    changed = False
    for step in raw_steps:
        if not isinstance(step, Mapping):
            new_steps.append(step)
            continue
        m = step.get("metrics")
        if (
            not isinstance(m, Mapping)
            or _cost_source(m, is_v2=is_v2) in _PRESERVED_COST_SOURCES
        ):
            new_steps.append(step)
            continue
        step_model = _step_model(step, is_v2=is_v2) or traj_model
        ts = step.get("start_time" if is_v2 else "timestamp")
        rate = prices(step_model, parse_iso_date(ts)) if step_model else None
        tok = normalize_usage(
            m,
            dialect="atif2" if is_v2 else "atif1",
            model=step_model,
        )
        if rate is None or tok is None:
            new_steps.append(step)
            continue
        cost_usd = price_usage(tok, rate).total_usd
        new_steps.append({**step, "metrics": _with_step_cost(m, cost_usd, is_v2=is_v2)})
        used_rates.append(rate)
        changed = True

    if not changed:
        return dict(traj), [], False

    metered = [
        s["metrics"]
        for s in new_steps
        if isinstance(s, Mapping) and isinstance(s.get("metrics"), Mapping)
    ]
    total_cost = (
        sum(m["cost_usd"] for m in metered)
        if metered and all(_is_number(m.get("cost_usd")) for m in metered)
        else None
    )
    new_fm = _with_final_cost(fm, total_cost, pricing_metadata(used_rates), is_v2=is_v2)
    return {**traj, "steps": new_steps, "final_metrics": new_fm}, used_rates, True


def _cost_source(obj: Mapping[str, Any], *, is_v2: bool) -> Any:
    if is_v2:
        return obj.get("cost_source")
    extra = obj.get("extra")
    if isinstance(extra, Mapping) and extra.get("cost_source") is not None:
        return extra.get("cost_source")
    return obj.get("cost_source")


def _trajectory_model(traj: Mapping[str, Any], *, is_v2: bool) -> str | None:
    agent = traj.get("agent")
    if not isinstance(agent, Mapping):
        return None
    if is_v2:
        model = agent.get("model")
        name = model.get("name") if isinstance(model, Mapping) else None
    else:
        name = agent.get("model_name")
    return name if isinstance(name, str) and name else None


def _step_model(step: Mapping[str, Any], *, is_v2: bool) -> str | None:
    if is_v2:
        model = step.get("model")
        name = model.get("name") if isinstance(model, Mapping) else None
    else:
        name = step.get("model_name")
    return name if isinstance(name, str) and name else None


def _with_step_cost(
    metrics: Mapping[str, Any], cost_usd: float, *, is_v2: bool
) -> dict[str, Any]:
    out = dict(metrics)
    out["cost_usd"] = cost_usd
    if is_v2:
        out["cost_source"] = "estimated"
        return out
    extra = dict(out["extra"]) if isinstance(out.get("extra"), Mapping) else {}
    extra["cost_source"] = "estimated"
    out["extra"] = extra
    return out


def _with_final_cost(
    fm: Any, total_cost: float | None, pricing_meta: dict[str, Any] | None, *, is_v2: bool
) -> dict[str, Any]:
    out = dict(fm) if isinstance(fm, Mapping) else {}
    if is_v2:
        if total_cost is not None:
            out["total_cost_usd"] = total_cost
            out["cost_source"] = "estimated"
        else:
            out.pop("total_cost_usd", None)
            out.pop("cost_source", None)
        if pricing_meta:
            exts = (
                dict(out["extensions"])
                if isinstance(out.get("extensions"), Mapping)
                else {}
            )
            adk = (
                dict(exts[ADK_EXTENSION])
                if isinstance(exts.get(ADK_EXTENSION), Mapping)
                else {}
            )
            adk["pricing"] = pricing_meta
            exts[ADK_EXTENSION] = adk
            out["extensions"] = exts
        return out

    extra = dict(out["extra"]) if isinstance(out.get("extra"), Mapping) else {}
    if total_cost is not None:
        out["total_cost_usd"] = total_cost
        extra["cost_source"] = "estimated"
    else:
        out.pop("total_cost_usd", None)
        extra.pop("cost_source", None)
    if pricing_meta:
        extra["pricing"] = pricing_meta
    if extra:
        out["extra"] = extra
    else:
        out.pop("extra", None)
    return out


def _non_neg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
