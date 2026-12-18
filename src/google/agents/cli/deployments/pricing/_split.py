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

"""Per-trial uncached/cached/output USD cost split for Eval cases."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ._providers import price_of
from ._types import Prices, parse_iso_date
from ._usage import normalize_usage, price_usage


def case_cost_split(
    usage: Mapping[str, Any] | None,
    *,
    model: str | None,
    started_at: str | None,
    prices: Prices | None = price_of,
) -> dict[str, float] | None:
    """Compute `{uncached, cached, output}` USD for one trial, or None when unpriceable."""
    if prices is None or not isinstance(usage, Mapping):
        return None
    if not isinstance(model, str) or not model.strip():
        return None
    when = parse_iso_date(started_at)
    if when is None:
        return None

    in_tok = _non_neg_int(usage.get("input_tokens"))
    out_tok = _non_neg_int(usage.get("output_tokens"))
    cache_tok = _non_neg_int(usage.get("cache_tokens"))
    if in_tok is None or out_tok is None or cache_tok is None:
        return None

    # Strip provider prefixes (`harness/...`) and runtime tags (`:adc`) before lookup.
    clean_model = model.rsplit("/", 1)[-1].split(":", 1)[0].strip()
    rate = prices(clean_model, when)
    if rate is None:
        return None

    tok = normalize_usage(usage, dialect="eval", model=clean_model)
    if tok is None:
        return None
    calls = _non_neg_int(usage.get("calls"))
    long_context = (
        bool(
            rate.long_context and tok.total_input > rate.long_context["over_input_tokens"]
        )
        if calls == 1
        else False
    )
    return price_usage(tok, rate, long_context=long_context).as_eval_split()


def attach_case_cost_splits(
    run: Mapping[str, Any],
    cases: Sequence[dict[str, Any]],
    *,
    prices: Prices | None = price_of,
) -> list[dict[str, Any]]:
    """Populate `case['usage']['cost_split']` for every case where pricing applies."""
    agent = run.get("agent")
    model = agent.get("model") if isinstance(agent, Mapping) else None
    started_at = run.get("created_at") or run.get("finished_at")
    if not isinstance(started_at, str):
        started_at = None

    out: list[dict[str, Any]] = []
    for case in cases:
        usage = case.get("usage")
        if not isinstance(usage, Mapping) or usage.get("cost_split") is not None:
            out.append(case)
            continue
        split = case_cost_split(usage, model=model, started_at=started_at, prices=prices)
        if split is None:
            out.append(case)
            continue
        out.append({**case, "usage": {**usage, "cost_split": split}})
    return out


def _non_neg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None
