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

"""Canonical token accounting, provider dialect normalization, and itemized pricing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from ._matching import normalize_model_name

if TYPE_CHECKING:
    from ._types import Price

UsageDialect = Literal[
    "auto",
    "gemini",
    "anthropic",
    "otel",
    "atif1",
    "atif2",
    "eval",
    "openai",
]

_OTEL_INPUT_KEYS = (
    "gen_ai.usage.input_tokens",
    "llm.token_count.prompt",
)
_OTEL_TOOL_USE_KEYS = (
    "gcp.vertex.agent.tool_use_prompt_token_count",
    "gen_ai.usage.tool_use_prompt_tokens",
)
_OTEL_OUTPUT_KEYS = (
    "gen_ai.usage.output_tokens",
    "llm.token_count.completion",
)
_OTEL_CACHE_READ_KEYS = (
    "gen_ai.usage.cache_read_input_tokens",
    "gen_ai.usage.cache_read.input_tokens",
    "llm.token_count.prompt_details.cache_read",
)
_OTEL_CACHE_WRITE_KEYS = (
    "gen_ai.usage.cache_creation_input_tokens",
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_write_input_tokens",
    "gen_ai.usage.cache_write.input_tokens",
    "llm.token_count.prompt_details.cache_write",
)
_OTEL_REASONING_KEYS = (
    "gen_ai.usage.reasoning_tokens",
    "gen_ai.usage.reasoning.output_tokens",
    "gcp.vertex.agent.thoughts_token_count",
    "llm.token_count.completion_details.reasoning",
)
_ALL_OTEL_KEYS = frozenset(
    (
        *_OTEL_INPUT_KEYS,
        *_OTEL_TOOL_USE_KEYS,
        *_OTEL_OUTPUT_KEYS,
        *_OTEL_CACHE_READ_KEYS,
        *_OTEL_CACHE_WRITE_KEYS,
        *_OTEL_REASONING_KEYS,
    )
)
_GEMINI_KEYS = frozenset(
    (
        "prompt_token_count",
        "promptTokenCount",
        "tool_use_prompt_token_count",
        "toolUsePromptTokenCount",
        "candidates_token_count",
        "candidatesTokenCount",
        "cached_content_token_count",
        "cachedContentTokenCount",
        "thoughts_token_count",
        "thoughtsTokenCount",
    )
)
_ANTHROPIC_KEYS = frozenset(
    (
        "cache_creation_input_tokens",
        "cacheCreationInputTokens",
        "cache_read_input_tokens",
        "cacheReadInputTokens",
        "inputTokens",
        "outputTokens",
    )
)


@dataclass(frozen=True)
class TokenUsage:
    """Mutually exclusive canonical token buckets for one call or aggregate."""

    uncached_input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    tool_use_input: int = 0
    output: int = 0
    reasoning: int = 0

    @property
    def total_input(self) -> int:
        return (
            self.uncached_input + self.tool_use_input + self.cache_read + self.cache_write
        )

    @property
    def total_output(self) -> int:
        return self.output + self.reasoning

    @property
    def total(self) -> int:
        return self.total_input + self.total_output

    @property
    def has_tokens(self) -> bool:
        return self.total > 0

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            uncached_input=self.uncached_input + other.uncached_input,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            tool_use_input=self.tool_use_input + other.tool_use_input,
            output=self.output + other.output,
            reasoning=self.reasoning + other.reasoning,
        )

    @classmethod
    def from_inclusive(
        cls,
        prompt: int,
        completion: int,
        *,
        cached: int = 0,
        cache_write: int = 0,
        reasoning: int = 0,
        tool_use: int = 0,
    ) -> TokenUsage:
        """Build from inclusive `prompt` (includes cached/write) and `completion` (includes reasoning)."""
        p = max(0, prompt)
        c = max(0, completion)
        tu = max(0, tool_use)
        c_read = min(max(0, cached), p)
        c_write = min(max(0, cache_write), p - c_read)
        uncached = p - c_read - c_write
        r_tok = min(max(0, reasoning), c)
        out_tok = c - r_tok
        return cls(
            uncached_input=uncached,
            cache_read=c_read,
            cache_write=c_write,
            tool_use_input=tu,
            output=out_tok,
            reasoning=r_tok,
        )

    @classmethod
    def from_exclusive(
        cls,
        uncached_input: int,
        output: int,
        *,
        cache_read: int = 0,
        cache_write: int = 0,
        reasoning: int = 0,
        tool_use: int = 0,
        output_includes_reasoning: bool = True,
    ) -> TokenUsage:
        """Build from exclusive `uncached_input` (excludes cache read/write)."""
        u_in = max(0, uncached_input)
        c_read = max(0, cache_read)
        c_write = max(0, cache_write)
        tu = max(0, tool_use)
        raw_out = max(0, output)
        raw_reason = max(0, reasoning)
        if output_includes_reasoning:
            r_tok = min(raw_reason, raw_out)
            out_tok = raw_out - r_tok
        else:
            r_tok = raw_reason
            out_tok = raw_out
        return cls(
            uncached_input=u_in,
            cache_read=c_read,
            cache_write=c_write,
            tool_use_input=tu,
            output=out_tok,
            reasoning=r_tok,
        )


@dataclass(frozen=True)
class CostBreakdown:
    """Itemized USD cost across canonical token categories."""

    uncached_input_usd: float = 0.0
    cache_read_usd: float = 0.0
    cache_write_usd: float = 0.0
    output_usd: float = 0.0
    reasoning_usd: float = 0.0
    long_context: bool = False

    @property
    def total_input_usd(self) -> float:
        return self.uncached_input_usd + self.cache_read_usd + self.cache_write_usd

    @property
    def total_output_usd(self) -> float:
        return self.output_usd + self.reasoning_usd

    @property
    def total_usd(self) -> float:
        return self.total_input_usd + self.total_output_usd

    def as_eval_split(self) -> dict[str, float]:
        """Return `{uncached, cached, output[, thinking]}` USD matching eval `cost_split` contract.

        `output` includes `thinking` so `uncached + cached + output` equals `total_usd`.
        """
        split: dict[str, float] = {
            "uncached": self.uncached_input_usd + self.cache_write_usd,
            "cached": self.cache_read_usd,
            "output": self.total_output_usd,
        }
        if self.reasoning_usd > 0:
            split["thinking"] = self.reasoning_usd
        return split

    def __add__(self, other: CostBreakdown) -> CostBreakdown:
        return CostBreakdown(
            uncached_input_usd=self.uncached_input_usd + other.uncached_input_usd,
            cache_read_usd=self.cache_read_usd + other.cache_read_usd,
            cache_write_usd=self.cache_write_usd + other.cache_write_usd,
            output_usd=self.output_usd + other.output_usd,
            reasoning_usd=self.reasoning_usd + other.reasoning_usd,
            long_context=self.long_context or other.long_context,
        )


def price_usage(
    usage: TokenUsage,
    rate: Price,
    *,
    long_context: bool | None = None,
) -> CostBreakdown:
    """Price canonical `TokenUsage` against `rate` with single-call or explicit tiering."""
    use_long_context = (
        bool(
            rate.long_context
            and usage.total_input > rate.long_context["over_input_tokens"]
        )
        if long_context is None
        else bool(long_context and rate.long_context)
    )
    eff = rate.effective(long_context=True) if use_long_context else rate
    read_rate = eff.input if eff.cached is None else eff.cached
    write_rate = eff.input if eff.cache_write is None else eff.cache_write
    think_rate = eff.output if eff.reasoning is None else eff.reasoning
    return CostBreakdown(
        uncached_input_usd=((usage.uncached_input + usage.tool_use_input) * eff.input)
        / 1e6,
        cache_read_usd=(usage.cache_read * read_rate) / 1e6,
        cache_write_usd=(usage.cache_write * write_rate) / 1e6,
        output_usd=(usage.output * eff.output) / 1e6,
        reasoning_usd=(usage.reasoning * think_rate) / 1e6,
        long_context=use_long_context,
    )


def normalize_usage(
    raw: Mapping[str, Any] | None,
    *,
    dialect: UsageDialect = "auto",
    model: str | None = None,
) -> TokenUsage | None:
    """Normalize a provider or telemetry usage payload into canonical `TokenUsage`."""
    if not isinstance(raw, Mapping) or not raw:
        return None
    resolved = _detect_dialect(raw, model) if dialect == "auto" else dialect
    if resolved == "gemini":
        return _from_gemini(raw)
    if resolved == "anthropic":
        return _from_anthropic(raw)
    if resolved == "otel":
        return _from_otel(raw, model=model)
    if resolved == "atif1":
        return _from_atif1(raw)
    if resolved == "atif2":
        return _from_atif2(raw)
    if resolved == "eval":
        return _from_eval(raw)
    if resolved == "openai":
        return _from_openai(raw)
    return None


def _is_claude_model(model: str | None) -> bool:
    return bool(model and "claude" in normalize_model_name(model))


def _detect_dialect(raw: Mapping[str, Any], model: str | None) -> UsageDialect:
    if any(k in raw for k in _ALL_OTEL_KEYS):
        return "otel"
    if any(k in raw for k in _GEMINI_KEYS):
        return "gemini"
    if any(k in raw for k in _ANTHROPIC_KEYS):
        return "anthropic"
    if any(
        k in raw
        for k in (
            "input_token_details",
            "output_token_details",
            "prompt_tokens_details",
            "completion_tokens_details",
        )
    ):
        return "openai"
    has_atif2_cache = any(
        k in raw for k in ("cache_read_tokens", "cache_write_tokens", "cache_tokens")
    )
    if "input_tokens" in raw and _is_claude_model(model) and not has_atif2_cache:
        return "anthropic"
    if any(
        k in raw
        for k in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
        )
    ):
        return "atif2"
    if isinstance(raw.get("extra"), Mapping) or "cached_tokens" in raw:
        return "atif1"
    return "openai"


def _opt_non_neg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    return None


def _first_int(raw: Mapping[str, Any], keys: Sequence[str]) -> int | None:
    for key in keys:
        val = _opt_non_neg_int(raw.get(key))
        if val is not None:
            return val
    return None


def _from_gemini(raw: Mapping[str, Any]) -> TokenUsage | None:
    prompt_base = _first_int(raw, ("prompt_token_count", "promptTokenCount"))
    tool_use = _first_int(raw, ("tool_use_prompt_token_count", "toolUsePromptTokenCount"))
    candidates = _first_int(raw, ("candidates_token_count", "candidatesTokenCount"))
    thoughts = _first_int(raw, ("thoughts_token_count", "thoughtsTokenCount"))
    cached = _first_int(raw, ("cached_content_token_count", "cachedContentTokenCount"))
    cache_write = _first_int(
        raw, ("cache_creation_input_tokens", "cacheCreationInputTokens")
    )
    if (
        prompt_base is None
        and tool_use is None
        and candidates is None
        and thoughts is None
        and cached is None
        and cache_write is None
    ):
        return None
    c_tok = candidates or 0
    r_tok = thoughts or 0
    return TokenUsage.from_inclusive(
        prompt_base or 0,
        c_tok + r_tok,
        cached=cached or 0,
        cache_write=cache_write or 0,
        reasoning=r_tok,
        tool_use=tool_use or 0,
    )


def _from_anthropic(raw: Mapping[str, Any]) -> TokenUsage | None:
    inp = _first_int(raw, ("input_tokens", "inputTokens"))
    out = _first_int(raw, ("output_tokens", "outputTokens"))
    c_read = _first_int(raw, ("cache_read_input_tokens", "cacheReadInputTokens"))
    c_write = _first_int(raw, ("cache_creation_input_tokens", "cacheCreationInputTokens"))
    reasoning = _first_int(
        raw, ("reasoning_tokens", "thinking_tokens", "reasoningTokens")
    )
    if (
        inp is None
        and out is None
        and c_read is None
        and c_write is None
        and reasoning is None
    ):
        return None
    return TokenUsage.from_exclusive(
        inp or 0,
        out or 0,
        cache_read=c_read or 0,
        cache_write=c_write or 0,
        reasoning=reasoning or 0,
        output_includes_reasoning=True,
    )


def _from_otel(raw: Mapping[str, Any], *, model: str | None) -> TokenUsage | None:
    raw_in = _first_int(raw, _OTEL_INPUT_KEYS)
    raw_out = _first_int(raw, _OTEL_OUTPUT_KEYS)
    if raw_in is None and raw_out is None:
        return None
    tool_use = _first_int(raw, _OTEL_TOOL_USE_KEYS) or 0
    c_read = _first_int(raw, _OTEL_CACHE_READ_KEYS) or 0
    c_write = _first_int(raw, _OTEL_CACHE_WRITE_KEYS) or 0
    reasoning = _first_int(raw, _OTEL_REASONING_KEYS) or 0
    in_tok = raw_in or 0
    out_tok = raw_out or 0
    if _is_claude_model(model) or in_tok < c_read + c_write:
        return TokenUsage.from_exclusive(
            in_tok,
            out_tok,
            cache_read=c_read,
            cache_write=c_write,
            reasoning=reasoning,
            tool_use=tool_use,
            output_includes_reasoning=True,
        )
    return TokenUsage.from_inclusive(
        in_tok,
        out_tok,
        cached=c_read,
        cache_write=c_write,
        reasoning=reasoning,
        tool_use=tool_use,
    )


def _from_atif1(raw: Mapping[str, Any]) -> TokenUsage | None:
    prompt = _opt_non_neg_int(raw.get("prompt_tokens"))
    completion = _opt_non_neg_int(raw.get("completion_tokens"))
    if prompt is None and completion is None:
        return None
    extra = raw.get("extra")
    extra_map = extra if isinstance(extra, Mapping) else {}
    cached = _opt_non_neg_int(raw.get("cached_tokens")) or 0
    reasoning = _opt_non_neg_int(extra_map.get("reasoning_tokens")) or 0
    cache_write = (
        _first_int(extra_map, ("cache_write_tokens", "cache_creation_input_tokens")) or 0
    )
    return TokenUsage.from_inclusive(
        prompt or 0,
        completion or 0,
        cached=cached,
        cache_write=cache_write,
        reasoning=reasoning,
    )


def _from_atif2(raw: Mapping[str, Any]) -> TokenUsage | None:
    inp = _opt_non_neg_int(raw.get("input_tokens"))
    out = _opt_non_neg_int(raw.get("output_tokens"))
    if inp is None and out is None:
        return None
    c_read = _opt_non_neg_int(raw.get("cache_read_tokens")) or 0
    c_write = _opt_non_neg_int(raw.get("cache_write_tokens")) or 0
    reasoning = _opt_non_neg_int(raw.get("reasoning_tokens")) or 0
    return TokenUsage.from_inclusive(
        inp or 0,
        out or 0,
        cached=c_read,
        cache_write=c_write,
        reasoning=reasoning,
    )


def _from_eval(raw: Mapping[str, Any]) -> TokenUsage | None:
    inp = _opt_non_neg_int(raw.get("input_tokens"))
    out = _opt_non_neg_int(raw.get("output_tokens"))
    if inp is None and out is None:
        return None
    c_read = _first_int(raw, ("cache_tokens", "cache_read_tokens")) or 0
    c_write = _opt_non_neg_int(raw.get("cache_write_tokens")) or 0
    reasoning = _opt_non_neg_int(raw.get("reasoning_tokens")) or 0
    return TokenUsage.from_inclusive(
        inp or 0,
        out or 0,
        cached=c_read,
        cache_write=c_write,
        reasoning=reasoning,
    )


def _from_openai(raw: Mapping[str, Any]) -> TokenUsage | None:
    prompt = _first_int(raw, ("prompt_tokens", "prompt", "input_tokens"))
    completion = _first_int(raw, ("completion_tokens", "completion", "output_tokens"))
    if prompt is None and completion is None:
        return None
    prompt_details = raw.get("prompt_tokens_details")
    in_details = raw.get("input_token_details")
    comp_details = raw.get("completion_tokens_details")
    out_details = raw.get("output_token_details")
    pd = prompt_details if isinstance(prompt_details, Mapping) else {}
    ind = in_details if isinstance(in_details, Mapping) else {}
    cd = comp_details if isinstance(comp_details, Mapping) else {}
    od = out_details if isinstance(out_details, Mapping) else {}

    cached = (
        _first_int(raw, ("cached", "cached_tokens"))
        or _opt_non_neg_int(pd.get("cached_tokens"))
        or _opt_non_neg_int(ind.get("cache_read"))
        or 0
    )
    cache_write = (
        _first_int(raw, ("cache_write", "cache_write_tokens"))
        or _first_int(ind, ("cache_creation", "cache_write"))
        or 0
    )
    reasoning = (
        _first_int(raw, ("reasoning", "reasoning_tokens"))
        or _opt_non_neg_int(cd.get("reasoning_tokens"))
        or _opt_non_neg_int(od.get("reasoning"))
        or 0
    )
    return TokenUsage.from_inclusive(
        prompt or 0,
        completion or 0,
        cached=cached,
        cache_write=cache_write,
        reasoning=reasoning,
    )
