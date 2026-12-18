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

"""Cloud Trace v1 OTel span reader: ATIF-v1.8 conversion, summaries, usage and cost."""

from __future__ import annotations

import datetime
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ._atif import ATIF_SCHEMA_VERSION, request_extra, timing_extra
from .pricing import (
    Price,
    Prices,
    TokenUsage,
    normalize_model_name,
    normalize_usage,
    parse_iso_date,
    parse_iso_datetime,
    price_of,
    price_usage,
    pricing_metadata,
)

_MODEL_KEYS = (
    "gen_ai.response.model",
    "gen_ai.request.model",
    "llm.model_name",
)
_INPUT_TOKEN_KEYS = (
    "gen_ai.usage.input_tokens",
    "llm.token_count.prompt",
)
_TOOL_USE_TOKEN_KEYS = (
    "gcp.vertex.agent.tool_use_prompt_token_count",
    "gen_ai.usage.tool_use_prompt_tokens",
)
_OUTPUT_TOKEN_KEYS = (
    "gen_ai.usage.output_tokens",
    "llm.token_count.completion",
)
_CACHE_READ_TOKEN_KEYS = (
    "gen_ai.usage.cache_read_input_tokens",
    "gen_ai.usage.cache_read.input_tokens",
    "llm.token_count.prompt_details.cache_read",
)
_CACHE_WRITE_TOKEN_KEYS = (
    "gen_ai.usage.cache_creation_input_tokens",
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_write_input_tokens",
    "gen_ai.usage.cache_write.input_tokens",
    "llm.token_count.prompt_details.cache_write",
)
_REASONING_TOKEN_KEYS = (
    "gen_ai.usage.reasoning_tokens",
    "gen_ai.usage.reasoning.output_tokens",
    "gcp.vertex.agent.thoughts_token_count",
    "llm.token_count.completion_details.reasoning",
)
_PROMPT_KEYS = (
    "gcp.vertex.agent.llm_request",
    "gen_ai.prompt",
    "gen_ai.input.messages",
    "input.value",
)
_COMPLETION_KEYS = (
    "gcp.vertex.agent.llm_response",
    "gen_ai.completion",
    "gen_ai.output.messages",
    "output.value",
)
_TOOL_ARGS_KEYS = (
    "gcp.vertex.agent.tool_call_args",
    "gen_ai.tool.call.arguments",
    "tool.parameters",
)
_TOOL_RESPONSE_KEYS = (
    "gcp.vertex.agent.tool_response",
    "gen_ai.tool.call.result",
)
_SESSION_KEYS = (
    "gcp.vertex.agent.session_id",
    "gen_ai.conversation.id",
    "adk.session_id",
    "session.id",
)
_NO_CONTENT_MARKERS = frozenset({"", "<not captured>", "[redacted]", "NO_CONTENT", "{}"})
# Span labels a reader of `extra.spans` uses; others (HTTP, runtime, resource) are dropped.
_SPAN_LABEL_PREFIXES = (
    "gen_ai.",
    "gcp.vertex.agent.",
    "error.",
    "exception.",
    "otel.status",
)


@dataclass(frozen=True)
class _SpanUsage:
    """Canonical token counts extracted from one OTel span."""

    usage: TokenUsage | None
    has_prompt: bool
    has_output: bool
    has_cached: bool
    has_cache_write: bool
    has_reasoning: bool

    @property
    def prompt(self) -> int | None:
        if self.usage is None:
            return None
        if (
            self.has_prompt
            or self.usage.tool_use_input > 0
            or self.usage.cache_read > 0
            or self.usage.cache_write > 0
        ):
            return self.usage.total_input
        return None

    @property
    def output(self) -> int | None:
        if self.usage is None or not self.has_output:
            return None
        return self.usage.total_output

    @property
    def cached(self) -> int | None:
        if self.usage is None or not self.has_cached:
            return None
        return self.usage.cache_read

    @property
    def cache_write(self) -> int | None:
        if self.usage is None or not self.has_cache_write:
            return None
        return self.usage.cache_write

    @property
    def reasoning(self) -> int | None:
        if self.usage is None or not self.has_reasoning:
            return None
        return self.usage.reasoning

    @property
    def has_tokens(self) -> bool:
        return self.usage is not None

    def cost(self, rate: Price) -> float:
        if self.usage is None:
            return 0.0
        return price_usage(self.usage, rate).total_usd


def _span_usage(labels: Mapping[str, Any], *, model: str | None = None) -> _SpanUsage:
    usage = normalize_usage(labels, dialect="otel", model=model)
    return _SpanUsage(
        usage=usage,
        has_prompt=_int_label(labels, _INPUT_TOKEN_KEYS) is not None
        or _int_label(labels, _TOOL_USE_TOKEN_KEYS) is not None,
        has_output=_int_label(labels, _OUTPUT_TOKEN_KEYS) is not None,
        has_cached=_int_label(labels, _CACHE_READ_TOKEN_KEYS) is not None,
        has_cache_write=_int_label(labels, _CACHE_WRITE_TOKEN_KEYS) is not None,
        has_reasoning=_int_label(labels, _REASONING_TOKEN_KEYS) is not None,
    )


def cloud_trace_to_summary_row(trace: Mapping[str, Any]) -> dict[str, Any]:
    """Summarize a Cloud Trace v1 `Trace` resource into a `trace-list/v1` row."""
    trace_id = str(trace.get("traceId") or "unknown")
    spans = _sorted_spans(trace.get("spans"))
    start_iso = _first_timestamp(spans) or "1970-01-01T00:00:00Z"
    duration_ms = _trace_duration_ms(spans)
    has_error = any(_span_has_error(s) for s in spans)
    session_id = _find_label(spans, _SESSION_KEYS)
    title = _trace_title(spans)

    row: dict[str, Any] = {
        "id": trace_id,
        "start": start_iso,
        "status": "error" if has_error else "ok",
        "source": "deployed",
        "steps": max(1, len(spans)) if spans else 0,
        "schema_version": ATIF_SCHEMA_VERSION,
    }
    if duration_ms is not None:
        row["duration_ms"] = duration_ms
    if title:
        row["title"] = title
    if session_id:
        row["session_id"] = session_id
    return row


def cloud_trace_token_usage(trace: Mapping[str, Any]) -> tuple[int | None, int | None]:
    """Input and output token sums over a trace's spans; None when no span reports one."""
    total_in: int | None = None
    total_out: int | None = None
    for span in _sorted_spans(trace.get("spans")):
        usage = _span_usage(_labels(span), model=_span_model(span))
        if usage.prompt is not None:
            total_in = (total_in or 0) + usage.prompt
        if usage.output is not None:
            total_out = (total_out or 0) + usage.output
    return total_in, total_out


def cloud_trace_cached_tokens(trace: Mapping[str, Any]) -> int | None:
    """Cached prompt token sum over a trace's spans; None when no span reports one."""
    total_cached: int | None = None
    for span in _sorted_spans(trace.get("spans")):
        usage = _span_usage(_labels(span), model=_span_model(span))
        if usage.cached is not None:
            total_cached = (total_cached or 0) + usage.cached
    return total_cached


def _span_model(span: Mapping[str, Any]) -> str | None:
    """Resolve model name from span labels, ADK request/response JSON, or `generate_content <model>`."""
    direct = _find_label([span], _MODEL_KEYS)
    if direct:
        return direct
    labels = _labels(span)
    for attr_key in ("gcp.vertex.agent.llm_response", "gcp.vertex.agent.llm_request"):
        raw = labels.get(attr_key)
        if not raw:
            continue
        payload = _extract_json_dict(labels, (attr_key,))
        for field in ("model_version", "model"):
            val = payload.get(field)
            if isinstance(val, str) and val.strip():
                return val.strip()
    span_name = str(span.get("name") or "").strip()
    if span_name.startswith("generate_content "):
        candidate = span_name[len("generate_content ") :].strip()
        if candidate and " " not in candidate:
            return candidate
    return None


def _trace_model(spans: Sequence[Mapping[str, Any]]) -> str | None:
    direct = _find_label(spans, _MODEL_KEYS)
    if direct:
        return direct
    for span in spans:
        found = _span_model(span)
        if found:
            return found
    return None


def cloud_trace_turn_cost(
    trace: Mapping[str, Any],
    *,
    fallback_start: datetime.datetime | None = None,
    prices: Prices | None = price_of,
    by_model: dict[str, float] | None = None,
    unpriced_models: set[str] | None = None,
    tokens_by_model: dict[str, int] | None = None,
) -> tuple[float | None, bool, tuple[Price, ...]]:
    """Estimated USD cost, whether every token-bearing span was priced, and rates used."""
    spans = _sorted_spans(trace.get("spans"))
    trace_model = _trace_model(spans)
    fallback_day = (
        fallback_start.astimezone(datetime.UTC).date()
        if fallback_start is not None
        else None
    )
    total = 0.0
    saw_tokens = False
    priced_any = False
    all_priced = True
    rates: list[Price] = []
    for span in spans:
        model = _span_model(span) or trace_model
        usage = _span_usage(_labels(span), model=model)
        if not usage.has_tokens:
            continue
        saw_tokens = True
        model_key = (normalize_model_name(model) or model.strip()) if model else ""
        if tokens_by_model is not None and model_key:
            span_tokens = (usage.prompt or 0) + (usage.output or 0)
            if span_tokens > 0:
                tokens_by_model[model_key] = (
                    tokens_by_model.get(model_key, 0) + span_tokens
                )
        utc_day = parse_iso_date(span.get("startTime")) or fallback_day
        rate = prices(model, utc_day) if prices and model else None
        if rate is None:
            all_priced = False
            if unpriced_models is not None and model:
                model_key = normalize_model_name(model) or model
                if model_key:
                    unpriced_models.add(model_key)
            continue
        span_cost = usage.cost(rate)
        total += span_cost
        if by_model is not None and model_key and span_cost > 0:
            by_model[model_key] = by_model.get(model_key, 0.0) + span_cost
        priced_any = True
        rates.append(rate)
    if not saw_tokens:
        return None, False, ()
    return (total if priced_any else None), (priced_any and all_priced), tuple(rates)


def cloud_trace_has_content(trace: Mapping[str, Any]) -> bool:
    """Fast check for whether any span in `trace` captured prompt, completion, or tool response text."""
    raw_spans = trace.get("spans")
    if not isinstance(raw_spans, list):
        return False
    for sp in raw_spans:
        if not isinstance(sp, Mapping):
            continue
        labels = sp.get("labels")
        if not isinstance(labels, Mapping) or not labels:
            continue
        if (
            _extract_text_payload(labels, _PROMPT_KEYS)
            or _extract_text_payload(labels, _COMPLETION_KEYS)
            or _extract_text_payload(labels, _TOOL_RESPONSE_KEYS)
        ):
            return True
    return False


def cloud_trace_to_atif(
    trace: Mapping[str, Any],
    *,
    agent_name: str,
    bigquery_provisioned: bool = False,
    reader_notes: Sequence[str] = (),
    prices: Prices | None = price_of,
) -> dict[str, Any]:
    """Convert a Cloud Trace v1 `Trace` into an `ATIF-v1.8` trajectory."""
    trace_id = str(trace.get("traceId") or "unknown")
    spans = _sorted_spans(trace.get("spans"))
    session_id = _find_label(spans, _SESSION_KEYS) or trace_id
    model_name = _trace_model(spans)

    content_captured = False
    by_id = {str(sp.get("spanId")): sp for sp in spans if sp.get("spanId")}
    # ADK stamps `gcp.vertex.agent.invocation_id` on `call_llm` / `generate_content`, not on parent `invoke_agent`
    # or sibling `execute_tool` spans. Propagate each child invocation id up to its non-root ancestors in start order.
    child_invocations: dict[str, str] = {}
    for sp in spans:
        inv = _find_label([sp], ("gcp.vertex.agent.invocation_id",))
        if not inv:
            continue
        seen_ancestors: set[str] = set()
        parent_id = str(sp.get("parentSpanId") or "")
        while parent_id and parent_id not in seen_ancestors:
            seen_ancestors.add(parent_id)
            parent_sp = by_id.get(parent_id)
            if parent_sp is None:
                break
            if parent_sp.get("parentSpanId"):
                child_invocations.setdefault(parent_id, inv)
            parent_id = str(parent_sp.get("parentSpanId") or "")
    shared: dict[str, dict[str, Any]] = {}
    contexts: dict[str, tuple[str | None, str | None]] = {}
    steps: list[dict[str, Any]] = []
    used_rates: list[Price] = []
    total_prompt = 0
    total_completion = 0
    total_cached = 0

    for span in spans:
        labels = _labels(span)
        span_name = str(span.get("name") or "span")
        span_id = str(span.get("spanId") or f"span-{len(steps) + 1}")
        ts = _opt_str(span.get("startTime"))
        agent, invocation_id = _span_context(span, by_id, contexts)
        if not invocation_id:
            at_id: str | None = span_id
            visited: set[str] = set()
            while at_id and at_id not in visited:
                visited.add(at_id)
                if at_id in child_invocations:
                    invocation_id = child_invocations[at_id]
                    break
                at_sp = by_id.get(at_id)
                at_id = str(at_sp.get("parentSpanId") or "") if at_sp else None

        prompt_text = _extract_text_payload(labels, _PROMPT_KEYS)
        completion_text = _extract_text_payload(labels, _COMPLETION_KEYS)
        tool_name = _find_label(
            [span], ("gen_ai.tool.name", "gcp.vertex.agent.tool_name", "tool.name")
        )
        if not tool_name and span_name.startswith(("execute_tool ", "tool:")):
            tool_name = span_name.split(" ", 1)[-1].split(":", 1)[-1].strip()

        tool_args = _extract_json_dict(labels, _TOOL_ARGS_KEYS)
        tool_resp = _extract_text_payload(labels, _TOOL_RESPONSE_KEYS)

        if prompt_text or completion_text or tool_resp:
            content_captured = True

        if prompt_text:
            user_step: dict[str, Any] = {
                "step_id": len(steps) + 1,
                "source": "user",
                "message": prompt_text,
            }
            if ts:
                user_step["timestamp"] = ts
            if invocation_id:
                user_step["extra"] = {"invocation_id": invocation_id}
            steps.append(user_step)

        span_model_hint = _span_model(span) or model_name
        usage = _span_usage(labels, model=span_model_hint)
        if usage.prompt is not None:
            total_prompt += usage.prompt
        if usage.output is not None:
            total_completion += usage.output
        if usage.cached is not None:
            total_cached += usage.cached

        is_interesting = bool(
            completion_text
            or tool_name
            or usage.has_tokens
            or _span_has_error(span)
            or not steps
        )
        if not is_interesting:
            continue

        agent_msg = (
            completion_text
            if completion_text is not None
            else (
                f"Tool call: {tool_name}"
                if tool_name
                else f"[{span_name}: message content not captured in Cloud Trace]"
            )
        )
        step: dict[str, Any] = {
            "step_id": len(steps) + 1,
            "source": "agent",
            "message": agent_msg,
        }
        if ts:
            step["timestamp"] = ts
        span_model = _find_label([span], _MODEL_KEYS)
        if span_model:
            step["model_name"] = span_model

        if tool_name:
            call_id = (
                _find_label([span], ("gen_ai.tool.call.id", "gcp.vertex.agent.event_id"))
                or f"call-{span_id}"
            )
            step["tool_calls"] = [
                {
                    "tool_call_id": call_id,
                    "function_name": tool_name,
                    "arguments": tool_args,
                }
            ]
            obs_entry: dict[str, Any] = {
                "source_call_id": call_id,
                "content": (
                    tool_resp
                    if tool_resp is not None
                    else "[tool output not captured in Cloud Trace]"
                ),
            }
            if _span_has_error(span):
                obs_entry["extra"] = {
                    "error": _span_error_message(span) or "Tool execution failed"
                }
            obs_entry.setdefault("extra", {}).update(
                timing_extra(ts, _opt_str(span.get("endTime")))
            )
            step["observation"] = {"results": [obs_entry]}
        elif _span_has_error(span):
            step["extra"] = {
                "span_name": span_name,
                "error": _span_error_message(span) or "Span reported an error",
            }
        extra = step.setdefault("extra", {})
        if invocation_id:
            extra["invocation_id"] = invocation_id
        if agent:
            extra["span"] = {"agent": agent}
        if not tool_name:
            extra.update(timing_extra(ts, _opt_str(span.get("endTime"))))
            if request := _llm_request_detail(labels, shared):
                extra["request"] = request
        if not extra:
            del step["extra"]

        step_metrics: dict[str, Any] = {}
        if usage.prompt is not None:
            step_metrics["prompt_tokens"] = usage.prompt
        if usage.output is not None:
            step_metrics["completion_tokens"] = usage.output
        if usage.cached is not None:
            step_metrics["cached_tokens"] = usage.cached
        if usage.cache_write is not None and usage.cache_write > 0:
            step_metrics.setdefault("extra", {})["cache_write_tokens"] = usage.cache_write
        if usage.reasoning is not None:
            step_metrics.setdefault("extra", {})["reasoning_tokens"] = usage.reasoning
        if usage.has_tokens:
            step_model = step.get("model_name") or _span_model(span) or model_name
            rate = (
                prices(step_model, parse_iso_date(step.get("timestamp")))
                if prices and step_model
                else None
            )
            if rate is not None:
                step_metrics["cost_usd"] = usage.cost(rate)
                step_metrics.setdefault("extra", {})["cost_source"] = "estimated"
                used_rates.append(rate)
        if step_metrics:
            step["metrics"] = step_metrics

        steps.append(step)

    if not steps:
        steps.append(
            {
                "step_id": 1,
                "source": "agent",
                "message": "[no spans recorded for trace]",
            }
        )

    agent_block: dict[str, Any] = {"name": agent_name}
    if model_name:
        agent_block["model_name"] = model_name

    extra: dict[str, Any] = {
        "source": "cloud_trace",
        "content_captured": content_captured,
        "bigquery_provisioned": bigquery_provisioned,
        "trace_id": trace_id,
        # The spans themselves, so a reader can draw the real tree (parentage, start and end,
        # parallel calls) instead of the flattened steps above.
        "spans": [_span_record(s) for s in spans],
    }
    if shared:
        extra["request_shared"] = shared
    if not content_captured:
        extra["losses"] = ["message_content"]
    if reader_notes:
        extra["reader_notes"] = list(reader_notes)

    final_metrics: dict[str, Any] = {
        "total_prompt_tokens": total_prompt,
        "total_completion_tokens": total_completion,
        "total_cached_tokens": total_cached,
        "total_steps": len(steps),
    }
    metered = [s["metrics"] for s in steps if s.get("metrics")]
    final_extra: dict[str, Any] = {}
    if metered and all("reasoning_tokens" in m.get("extra", {}) for m in metered):
        final_extra["total_reasoning_tokens"] = sum(
            m["extra"]["reasoning_tokens"] for m in metered
        )
    if metered and all("cost_usd" in m for m in metered):
        final_metrics["total_cost_usd"] = sum(m["cost_usd"] for m in metered)
        final_extra["cost_source"] = "estimated"
    elif metered:
        unpriced = sorted(
            {
                s.get("model_name") or model_name or "unknown"
                for s in steps
                if s.get("metrics") and "cost_usd" not in s["metrics"]
            }
        )
        final_extra["cost_note"] = "Total cost left out: no price for " + ", ".join(
            unpriced
        )
    if metered and (pricing_meta := pricing_metadata(used_rates)):
        final_extra["pricing"] = pricing_meta
    if final_extra:
        final_metrics["extra"] = final_extra

    return {
        "schema_version": ATIF_SCHEMA_VERSION,
        "session_id": session_id,
        "agent": agent_block,
        "steps": steps,
        "final_metrics": final_metrics,
        "extra": extra,
    }


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _instruction_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return "\n".join(
            p["text"]
            for p in value.get("parts") or []
            if isinstance(p, Mapping) and isinstance(p.get("text"), str)
        )
    return ""


def _llm_request_detail(
    labels: Mapping[str, Any], shared: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """`extra.request` from ADK's `gcp.vertex.agent.llm_request` (a dumped LlmRequest).

    The label is untrusted: any odd shape gives None, never an error.
    """
    raw = labels.get("gcp.vertex.agent.llm_request")
    try:
        req = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(req, Mapping):
            return None
        config = req.get("config")
        config = config if isinstance(config, Mapping) else {}
        tools = []
        for t in _list(config.get("tools")):
            for d in _list(
                t.get("function_declarations") or t.get("functionDeclarations")
                if isinstance(t, Mapping)
                else None
            ):
                if isinstance(d, Mapping) and isinstance(d.get("name"), str):
                    desc = d.get("description")
                    tools.append((d["name"], desc if isinstance(desc, str) else ""))
        system = _instruction_text(
            config.get("system_instruction") or config.get("systemInstruction")
        )
        return request_extra(system, tools, shared)
    except (TypeError, ValueError, AttributeError, RecursionError):
        return None


def _sorted_spans(raw_spans: Any) -> list[Mapping[str, Any]]:
    if not isinstance(raw_spans, list):
        return []
    spans = [s for s in raw_spans if isinstance(s, Mapping)]
    return sorted(spans, key=lambda s: str(s.get("startTime") or ""))


def _labels(span: Mapping[str, Any]) -> Mapping[str, Any]:
    lbl = span.get("labels")
    return lbl if isinstance(lbl, Mapping) else {}


def _find_label(spans: Sequence[Mapping[str, Any]], keys: Sequence[str]) -> str | None:
    for span in spans:
        lbl = _labels(span)
        for key in keys:
            val = lbl.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_text_payload(labels: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    for key in keys:
        raw = labels.get(key)
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if cleaned in _NO_CONTENT_MARKERS:
            continue
        # ADK / OTel attributes often serialize JSON objects with content/parts.
        if cleaned.startswith(("{", "[")):
            try:
                parsed = json.loads(cleaned)
                extracted = _text_from_structured(parsed)
                if extracted:
                    return extracted
                if parsed in ({}, []):
                    continue
            except ValueError:
                pass
        return cleaned
    return None


def _text_from_structured(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, Mapping):
        for k in ("text", "content", "prompt", "response"):
            if k in value:
                got = _text_from_structured(value[k])
                if got:
                    return got
        for k in ("parts", "contents", "messages", "candidates"):
            if isinstance(value.get(k), list):
                got = _text_from_structured(value[k])
                if got:
                    return got
    if isinstance(value, list):
        pieces = [p for item in value if (p := _text_from_structured(item))]
        if pieces:
            return "\n".join(pieces)
    return None


def _extract_json_dict(labels: Mapping[str, Any], keys: Sequence[str]) -> dict[str, Any]:
    for key in keys:
        raw = labels.get(key)
        if isinstance(raw, Mapping):
            return dict(raw)
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, Mapping):
                    return dict(parsed)
            except ValueError:
                return {"raw": raw}
    return {}


def _int_label(labels: Mapping[str, Any], keys: Sequence[str]) -> int | None:
    for key in keys:
        val = labels.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return max(0, val)
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return None


def _span_context(
    span: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    memo: dict[str, tuple[str | None, str | None]] | None = None,
) -> tuple[str | None, str | None]:
    """The agent (nearest `invoke_agent` ancestor) and invocation id a span ran under.

    `memo` (span id -> result, shared over one trace) keeps a deep chain linear.
    """
    memo = {} if memo is None else memo
    chain: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    at: Mapping[str, Any] | None = span
    agent = invocation = None
    while at is not None:
        sid = str(at.get("spanId") or "")
        if sid in memo:
            agent, invocation = memo[sid]
            break
        chain.append(at)
        parent = str(at.get("parentSpanId") or "")
        if not parent or parent in seen:
            break
        seen.add(parent)
        at = by_id.get(parent)
    for node in reversed(chain):  # from the root down: a span's own label wins
        name = str(node.get("name") or "")
        agent = (
            _find_label([node], ("gen_ai.agent.name",))
            or (name.split(" ", 1)[1] if name.startswith("invoke_agent ") else None)
            or agent
        )
        invocation = (
            _find_label([node], ("gcp.vertex.agent.invocation_id",)) or invocation
        )
        if sid := str(node.get("spanId") or ""):
            memo[sid] = (agent, invocation)
    return agent, invocation


def _span_record(span: Mapping[str, Any]) -> dict[str, Any]:
    """One Cloud Trace span as `{span_id, parent_span_id, name, start_time, end_time, attributes}`."""
    labels = _labels(span)
    return {
        "span_id": str(span.get("spanId") or ""),
        "parent_span_id": str(span.get("parentSpanId"))
        if span.get("parentSpanId")
        else None,
        "name": str(span.get("name") or "span"),
        "start_time": _opt_str(span.get("startTime")),
        "end_time": _opt_str(span.get("endTime")),
        "attributes": {
            k: v
            for k, v in labels.items()
            if isinstance(k, str) and k.startswith(_SPAN_LABEL_PREFIXES)
        },
    }


def _span_has_error(span: Mapping[str, Any]) -> bool:
    lbl = _labels(span)
    if lbl.get("error") in ("true", "True", "1", True):
        return True
    # ADK marks a failed tool or model call with `error.type` (e.g. TOOL_ERROR, RuntimeError).
    error_type = lbl.get("error.type")
    if isinstance(error_type, str) and error_type.strip():
        return True
    status_code = lbl.get("otel.status_code") or lbl.get("/http/status_code")
    if isinstance(status_code, str):
        if status_code.upper() == "ERROR":
            return True
        if status_code.isdigit() and int(status_code) >= 500:
            return True
    status = span.get("status")
    if isinstance(status, Mapping):
        code = status.get("code")
        if isinstance(code, int) and code != 0:
            return True
    return False


def _span_error_message(span: Mapping[str, Any]) -> str | None:
    lbl = _labels(span)
    for key in (
        "otel.status_description",
        "error.message",
        "exception.message",
        "error.type",
    ):
        val = lbl.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    status = span.get("status")
    if isinstance(status, Mapping) and isinstance(status.get("message"), str):
        return status["message"].strip() or None
    return None


def _first_timestamp(spans: Sequence[Mapping[str, Any]]) -> str | None:
    for span in spans:
        ts = span.get("startTime")
        if isinstance(ts, str) and ts:
            return ts
    return None


def _trace_duration_ms(spans: Sequence[Mapping[str, Any]]) -> int | None:
    starts: list[datetime.datetime] = []
    ends: list[datetime.datetime] = []
    for span in spans:
        s_dt = parse_iso_datetime(span.get("startTime"))
        e_dt = parse_iso_datetime(span.get("endTime"))
        if s_dt is not None:
            starts.append(s_dt)
        if e_dt is not None:
            ends.append(e_dt)
    if not starts or not ends:
        return None
    delta_ms = int((max(ends) - min(starts)).total_seconds() * 1000)
    return max(0, delta_ms)


def _trace_title(spans: Sequence[Mapping[str, Any]]) -> str | None:
    for span in spans:
        prompt = _extract_text_payload(_labels(span), _PROMPT_KEYS)
        if prompt:
            return prompt[:160]
    # No captured prompt: a span name is not a conversation, so leave the title out.
    return None
