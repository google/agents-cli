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

"""Per-model token extraction helpers for ATIF trajectory documents."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .pricing import normalize_model_name


def _as_int(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def atif_model_name(raw: Any) -> str | None:
    if isinstance(raw, str):
        norm = normalize_model_name(raw)
        return norm or None
    if isinstance(raw, Mapping):
        for key in ("name", "model_name"):
            val = raw.get(key)
            if isinstance(val, str):
                norm = normalize_model_name(val)
                if norm:
                    return norm
    return None


def v2_agent_model(holder: Mapping[str, Any]) -> str | None:
    agent = holder.get("agent")
    if not isinstance(agent, Mapping):
        return None
    return atif_model_name(agent.get("model")) or atif_model_name(agent.get("model_name"))


def v1_tokens_by_model(
    doc: Mapping[str, Any],
    steps: Sequence[Mapping[str, Any]],
    total_tokens: int,
) -> dict[str, int] | None:
    agent = doc.get("agent")
    agent_model = (
        atif_model_name(agent.get("model_name")) if isinstance(agent, Mapping) else None
    )
    by_model: dict[str, int] = {}
    seen_models: set[str] = set()
    for step in steps:
        step_model = atif_model_name(step.get("model_name")) or agent_model
        if step_model:
            seen_models.add(step_model)
        metrics = step.get("metrics")
        if not isinstance(metrics, Mapping) or not step_model:
            continue
        step_tokens = (_as_int(metrics.get("prompt_tokens")) or 0) + (
            _as_int(metrics.get("completion_tokens")) or 0
        )
        if step_tokens > 0:
            by_model[step_model] = by_model.get(step_model, 0) + step_tokens
    if not by_model and total_tokens > 0:
        fallback = agent_model or (
            next(iter(seen_models)) if len(seen_models) == 1 else None
        )
        if fallback:
            by_model[fallback] = total_tokens
    return by_model or None


def v2_tokens_by_model(
    doc: Mapping[str, Any],
    root: Mapping[str, Any],
    steps: Sequence[Mapping[str, Any]],
    total_tokens: int,
) -> dict[str, int] | None:
    agent_model = v2_agent_model(root) or v2_agent_model(doc)
    by_model: dict[str, int] = {}
    seen_models: set[str] = set()
    for step in steps:
        step_model = (
            atif_model_name(step.get("model"))
            or atif_model_name(step.get("model_name"))
            or agent_model
        )
        if step_model:
            seen_models.add(step_model)
        metrics = step.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        granular_added = False
        raw_granular = metrics.get("granular")
        if isinstance(raw_granular, list):
            for entry in raw_granular:
                if not isinstance(entry, Mapping):
                    continue
                g_tokens = (_as_int(entry.get("input_tokens")) or 0) + (
                    _as_int(entry.get("output_tokens")) or 0
                )
                if g_tokens <= 0:
                    continue
                g_model = (
                    atif_model_name(entry.get("model_name"))
                    or atif_model_name(entry.get("model"))
                    or step_model
                )
                if g_model:
                    by_model[g_model] = by_model.get(g_model, 0) + g_tokens
                    seen_models.add(g_model)
                    granular_added = True
        if not granular_added and step_model:
            step_tokens = (_as_int(metrics.get("input_tokens")) or 0) + (
                _as_int(metrics.get("output_tokens")) or 0
            )
            if step_tokens > 0:
                by_model[step_model] = by_model.get(step_model, 0) + step_tokens
    if not by_model and total_tokens > 0:
        fallback = agent_model or (
            next(iter(seen_models)) if len(seen_models) == 1 else None
        )
        if fallback:
            by_model[fallback] = total_tokens
    return by_model or None
