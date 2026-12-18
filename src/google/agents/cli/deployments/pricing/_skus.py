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

"""Cloud Billing SKU parsing and daily Vertex catalog snapshot normalization."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from ._types import (
    LONG_CONTEXT_OVER_TOKENS,
    PRICING_SOURCE_URL,
    SNAPSHOT_PARSER_VERSION,
    VERTEX_AI_SERVICE_ID,
    ParsedSku,
    SkuKey,
    format_assumptions,
    utc_now_iso,
    utc_today,
)

_GEMINI_SPEC_RE = re.compile(
    r"^(?:(?P<codemender>CodeMender)\s+)?"
    r"(?P<model>Gemini\s+.+?)"
    r"(?:\s+-\s+|\s+)"
    r"(?:(?P<region>Global|Regional)\s+)?"
    r"(?P<rest>(?:Thinking\s+)?(?:Text|Audio|Image|Video)\s+(?:Input|Output|Cached\s+Input).*|"
    r"Input\s+(?:Text|Audio|Image|Video)\s+(?:Caching|Cache\s+Read).*)\Z",
    re.IGNORECASE,
)
_PREDICTION_SUFFIX_RE = re.compile(
    r"(?:\s*-\s*|\s+)(?:(?P<tier>Batch|Flex|Priority|Off-?Peak|Deferred|Online)\s+)?Predictions\Z",
    re.IGNORECASE,
)
_REST_SPEC_RE = re.compile(
    r"^(?P<thinking>Thinking\s+)?(?P<modality>Text|Audio|Image|Video)\s+"
    r"(?P<direction>Input|Output)(?:\s+(?P<caching>Caching(?:\s+Read)?|Cache\s+Read))?(?P<tail>.*)\Z"
    r"|^Input\s+(?P<cache_modality>Text|Audio|Image|Video)\s+(?:Caching(?:\s+Read)?|Cache\s+Read)(?P<cache_tail>.*)\Z",
    re.IGNORECASE,
)

_TIER_WORDS = {
    "batch": "batch",
    "flex": "flex",
    "priority": "priority",
    "offpeak": "offpeak",
    "off-peak": "offpeak",
    "deferred": "deferred",
    "online": "standard",
}
_SPECIALIZED_GEMINI_MARKERS = (
    "transcribe",
    "embedding",
    "nano banana",
    "omni",
    "robotics",
    "translate",
)
_CLAUDE_KINDS: dict[str, tuple[str, str]] = {
    "Input Tokens": ("standard", "input"),
    "Output Tokens": ("standard", "output"),
    "Input Cache Read Tokens": ("standard", "cache_read"),
    "Input Cache Write Tokens (TTL 300 seconds)": ("standard", "cache_write_300"),
    "Input Cache Write Tokens (TTL 3600 seconds)": ("standard", "cache_write_3600"),
    "Offline Batch Input Tokens": ("batch", "input"),
    "Offline Batch Output Tokens": ("batch", "output"),
    "Batch Cache Read Tokens": ("batch", "cache_read"),
    "Batch Cache Write Tokens (TTL 300 seconds)": ("batch", "cache_write_300"),
    "Batch Cache Write Tokens (TTL 3600 seconds)": ("batch", "cache_write_3600"),
}
_MODEL_ALIASES: dict[str, tuple[str, ...]] = {
    "gemini-3.1-pro-preview": (
        "gemini-3.1-pro",
        "gemini-3-pro-preview",
        "gemini-3-pro",
        "gemini-3.0-pro",
    ),
    "gemini-3-flash": ("gemini-3-flash-preview",),
    "gemini-3.1-flash-lite": ("gemini-3.1-flash-lite-preview",),
}
_VARIANT_PRIORITY = {"ga": 0, "": 1, "preview": 2}


def parse_sku(sku: Mapping[str, Any]) -> ParsedSku | None:
    """Parse one Cloud Billing SKU into structured metadata, or None if not a token rate."""
    sku_id = sku.get("skuId")
    raw_desc = sku.get("description")
    category = sku.get("category")
    if (
        not isinstance(sku_id, str)
        or not sku_id
        or not isinstance(raw_desc, str)
        or not isinstance(category, Mapping)
    ):
        return None
    if category.get("usageType") != "OnDemand":
        return None
    rate = _extract_rate_per_million(sku)
    if rate is None:
        return None

    desc = " ".join(raw_desc.split())
    if desc.startswith("Claude "):
        key = _parse_claude_description(desc)
    elif "Gemini " in desc:
        key = _parse_gemini_description(desc)
    else:
        key = None
    if key is None:
        return None
    return ParsedSku(
        sku_id=sku_id,
        key=key,
        rate_per_million=rate,
        description=desc,
    )


def _extract_rate_per_million(sku: Mapping[str, Any]) -> float | None:
    pricing_info = sku.get("pricingInfo")
    if not isinstance(pricing_info, list) or not pricing_info:
        return None
    first = pricing_info[0]
    if not isinstance(first, Mapping):
        return None
    expr = first.get("pricingExpression")
    if not isinstance(expr, Mapping):
        return None
    if expr.get("usageUnit") != "count" or expr.get("displayQuantity") != 1_000_000:
        return None
    if expr.get("baseUnitConversionFactor", 1) != 1:
        return None
    rates = expr.get("tieredRates")
    if not isinstance(rates, list) or len(rates) != 1:
        return None
    tier0 = rates[0]
    if not isinstance(tier0, Mapping):
        return None
    unit_price = tier0.get("unitPrice")
    if not isinstance(unit_price, Mapping):
        return None
    currency = unit_price.get("currencyCode")
    if currency not in (None, "", "USD"):
        return None
    try:
        units = int(unit_price.get("units") or 0)
        nanos = int(unit_price.get("nanos") or 0)
    except (TypeError, ValueError):
        return None
    per_million = round((units + nanos / 1_000_000_000) * 1_000_000, 6)
    return per_million if per_million > 0 else None


_NON_CHAT_SKU_MARKERS = (
    "transcribe",
    "embedding",
    "decision",
    "av2a",
    "web search",
    "caching storage",
    "memory bank",
    "nano banana",
    "omni",
    "robotics",
    "translate",
)


def find_unparsed_token_skus(
    skus: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return OnDemand per-million-token Gemini/Claude SKUs ignored by `parse_sku`."""
    unparsed: list[dict[str, Any]] = []
    for sku in skus:
        category = sku.get("category")
        raw_desc = sku.get("description")
        sku_id = sku.get("skuId")
        if (
            not isinstance(category, Mapping)
            or category.get("usageType") != "OnDemand"
            or not isinstance(raw_desc, str)
            or not isinstance(sku_id, str)
            or not sku_id
        ):
            continue
        rate = _extract_rate_per_million(sku)
        if rate is None:
            continue
        desc = " ".join(raw_desc.split())
        if not desc.startswith("Claude ") and "Gemini " not in desc:
            continue
        lower_desc = desc.lower()
        if any(marker in lower_desc for marker in _NON_CHAT_SKU_MARKERS):
            continue
        if parse_sku(sku) is None:
            unparsed.append(
                {
                    "sku_id": sku_id,
                    "rate_per_million": rate,
                    "description": desc,
                }
            )
    return unparsed


def _parse_claude_description(desc: str) -> SkuKey | None:
    parts = [p.strip() for p in desc.split("\u2014")]
    if len(parts) < 2:
        return None
    model_raw, kind_raw = parts[0], parts[1]
    fast = False
    if kind_raw.endswith(" (Fast)"):
        kind_raw = kind_raw[:-7].strip()
        fast = True
    mapped = _CLAUDE_KINDS.get(kind_raw)
    if mapped is None:
        return None
    tier, kind = mapped
    if fast:
        if tier != "standard":
            return None
        tier = "fast"
    family = "-".join(model_raw.lower().split())
    region = "global"
    long_context = False
    for part in parts[2:]:
        if part.startswith("Context Window Size"):
            if "from 200001 to " in part:
                long_context = True
            elif "from 0 to 200000 " in part:
                long_context = False
            else:
                return None
        elif part and " " not in part:
            region = part.lower()
        else:
            return None
    return SkuKey(
        family=family,
        modality="text",
        kind=kind,
        long_context=long_context,
        tier=tier,
        region=region,
    )


def _parse_gemini_description(desc: str) -> SkuKey | None:
    match = _GEMINI_SPEC_RE.match(desc)
    if match is None:
        return None
    model_raw = match.group("model")
    region = (match.group("region") or "global").lower()
    variant = "codemender" if match.group("codemender") else ""
    lower_model = model_raw.lower()
    if "tuned" in lower_model:
        variant = variant or "tuned"
    elif "live" in lower_model:
        variant = variant or "live"
    elif "cyber permissive" in lower_model:
        variant = variant or "cyber_permissive"
    elif lower_model.endswith(" ga"):
        variant = variant or "ga"
        model_raw = model_raw[:-3].strip()
    elif lower_model == "gemini 2.5 flash":
        variant = variant or "preview"
    if any(marker in lower_model for marker in _SPECIALIZED_GEMINI_MARKERS):
        variant = variant or "specialized"

    if model_raw == "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image":
        family = "gemini-3.1-pro-preview"
    else:
        family = "-".join(model_raw.lower().split())
        if family.endswith("-image"):
            variant = variant or "image_model"

    rest = match.group("rest").strip()
    tier = "standard"
    pred_match = _PREDICTION_SUFFIX_RE.search(rest)
    if pred_match is not None:
        if pred_match.group("tier"):
            tier = _TIER_WORDS[pred_match.group("tier").lower()]
        rest = rest[: pred_match.start()].strip()

    rest_match = _REST_SPEC_RE.match(rest)
    if rest_match is None:
        return None
    if rest_match.group("cache_modality"):
        modality = rest_match.group("cache_modality").lower()
        kind = "cache_read"
        tail = (rest_match.group("cache_tail") or "").strip()
    else:
        if pred_match is None and not rest_match.group("caching"):
            # Standard prediction SKUs carry a `- ... Predictions` suffix unless specialized.
            variant = variant or "specialized"
        modality = rest_match.group("modality").lower()
        direction = rest_match.group("direction").lower()
        if rest_match.group("caching"):
            kind = "cache_read"
        elif rest_match.group("thinking") and direction == "output":
            kind = "thinking_output"
        else:
            kind = direction
        tail = (rest_match.group("tail") or "").strip()

    parsed_tail = _parse_gemini_tail(tail, kind=kind, tier=tier)
    if parsed_tail is None:
        return None
    kind, long_context, tier = parsed_tail
    return SkuKey(
        family=family,
        modality=modality,
        kind=kind,
        long_context=long_context,
        tier=tier,
        region=region,
        variant=variant,
    )


def _parse_gemini_tail(
    tail: str, *, kind: str, tier: str
) -> tuple[str, bool, str] | None:
    if not tail:
        return kind, False, tier
    long_context = False
    remaining = tail
    if "Long Context" in remaining:
        long_context = True
        remaining = remaining.replace("Long Context", " ")
    for group in re.findall(r"\(([^)]+)\)", remaining):
        g = " ".join(group.lower().split())
        if g == "long":
            long_context = True
        elif g == "thinking on":
            if kind == "output":
                kind = "thinking_output_flag"
        elif g == "thinking on and long":
            long_context = True
            if kind == "output":
                kind = "thinking_output_flag"
        else:
            return None
    remaining = re.sub(r"\([^)]+\)", " ", remaining)
    for token in remaining.split():
        mapped_tier = _TIER_WORDS.get(token.lower())
        if mapped_tier is None:
            return None
        if mapped_tier != "standard":
            tier = mapped_tier
    return kind, long_context, tier


def build_catalog_snapshot(
    skus: Iterable[Mapping[str, Any]],
    *,
    snapshot_date: str | None = None,
    fetched_at: str | None = None,
    service_id: str = VERTEX_AI_SERVICE_ID,
) -> dict[str, Any]:
    """Aggregate raw Vertex AI SKUs into a daily normalized pricing snapshot."""
    day = snapshot_date or utc_today().isoformat()
    stamp = fetched_at or utc_now_iso()

    # family -> (region, tier, modality) -> variant -> long_context -> kind -> ParsedSku
    grouped: dict[
        str, dict[tuple[str, str, str], dict[str, dict[bool, dict[str, ParsedSku]]]]
    ] = {}
    for raw_sku in skus:
        parsed = parse_sku(raw_sku)
        if parsed is None:
            continue
        k = parsed.key
        if k.variant not in ("", "ga", "preview"):
            continue
        by_slice = grouped.setdefault(k.family, {})
        by_variant = by_slice.setdefault((k.region, k.tier, k.modality), {})
        by_ctx = by_variant.setdefault(k.variant, {})
        by_kind = by_ctx.setdefault(k.long_context, {})
        by_kind.setdefault(k.kind, parsed)

    entries: dict[str, dict[str, Any]] = {}
    for family in sorted(grouped):
        entry = _build_family_entry(family, grouped[family])
        if entry is not None:
            entries[family] = entry

    digest_payload = json.dumps(
        {
            "parser_version": SNAPSHOT_PARSER_VERSION,
            "snapshot_date": day,
            "service_id": service_id,
            "entries": entries,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()[:12]
    return {
        "parser_version": SNAPSHOT_PARSER_VERSION,
        "snapshot_date": day,
        "service_id": service_id,
        "fetched_at": stamp,
        "digest": digest,
        "entries": entries,
    }


def _build_family_entry(
    family: str,
    by_slice: Mapping[
        tuple[str, str, str], Mapping[str, Mapping[bool, Mapping[str, ParsedSku]]]
    ],
) -> dict[str, Any] | None:
    default_key = ("global", "standard", "text")
    default_variants = by_slice.get(default_key)
    if not default_variants:
        return None
    chosen_variant = _pick_variant(default_variants, long_context=False)
    if chosen_variant is None:
        return None

    default_payload = _build_slice_payload(
        default_variants[chosen_variant],
        region="global",
        tier="standard",
        modality="text",
    )
    if default_payload is None:
        return None

    variants: dict[str, dict[str, Any]] = {}
    for slice_key in sorted(by_slice):
        if slice_key == default_key:
            continue
        reg, tier, mod = slice_key
        variant_map = by_slice[slice_key]
        text_variants = by_slice.get((reg, tier, "text")) if mod != "text" else None
        selected = _build_variant_slice(
            variant_map,
            region=reg,
            tier=tier,
            modality=mod,
            preferred_variant=chosen_variant,
            text_variants=text_variants,
        )
        if selected is not None:
            variants[f"{reg}:{tier}:{mod}"] = selected

    entry: dict[str, Any] = {
        "model": family,
        **default_payload,
        "source": PRICING_SOURCE_URL,
    }
    if variants:
        entry["variants"] = variants
    if aliases := _MODEL_ALIASES.get(family):
        entry["aliases"] = list(aliases)
    return entry


def _build_variant_slice(
    variant_map: Mapping[str, Mapping[bool, Mapping[str, ParsedSku]]],
    *,
    region: str,
    tier: str,
    modality: str,
    preferred_variant: str,
    text_variants: Mapping[str, Mapping[bool, Mapping[str, ParsedSku]]] | None,
) -> dict[str, Any] | None:
    ordered_variants = sorted(
        variant_map,
        key=lambda v: (
            0 if v == preferred_variant else 1,
            _VARIANT_PRIORITY.get(v, 99),
            v,
        ),
    )
    for variant in ordered_variants:
        ctx_map = variant_map[variant]
        std = ctx_map.get(False)
        if not std or "input" not in std:
            continue
        text_ctx = None
        if text_variants is not None:
            text_ctx = text_variants.get(variant)
            if text_ctx is None:
                fallback_var = _pick_variant(text_variants, long_context=False)
                if fallback_var is not None:
                    text_ctx = text_variants[fallback_var]
        payload = _build_slice_payload(
            ctx_map,
            region=region,
            tier=tier,
            modality=modality,
            fallback_output_ctx=text_ctx,
        )
        if payload is not None:
            return payload
    return None


def _build_slice_payload(
    ctx_map: Mapping[bool, Mapping[str, ParsedSku]],
    *,
    region: str,
    tier: str,
    modality: str,
    fallback_output_ctx: Mapping[bool, Mapping[str, ParsedSku]] | None = None,
) -> dict[str, Any] | None:
    std = ctx_map.get(False)
    if not std or "input" not in std:
        return None
    std_in = std["input"]
    fallback_std = fallback_output_ctx.get(False) if fallback_output_ctx else None
    std_out = std.get("output") or (fallback_std.get("output") if fallback_std else None)
    if std_out is None:
        return None

    matched_skus = [std_in.sku_id, std_out.sku_id]
    std_cache = std.get("cache_read")
    if std_cache is not None:
        matched_skus.append(std_cache.sku_id)

    std_think = std.get("thinking_output") or std.get("thinking_output_flag")
    if std_think is None and fallback_std is not None and "output" not in std:
        std_think = fallback_std.get("thinking_output") or fallback_std.get(
            "thinking_output_flag"
        )
    if std_think is not None:
        matched_skus.append(std_think.sku_id)
        reasoning_rate = std_think.rate_per_million
    else:
        reasoning_rate = std_out.rate_per_million

    std_write = std.get("cache_write_300")
    if std_write is not None:
        matched_skus.append(std_write.sku_id)

    long_context_dict: dict[str, Any] | None = None
    lc_ctx = ctx_map.get(True)
    fallback_lc = fallback_output_ctx.get(True) if fallback_output_ctx else None
    if lc_ctx and "input" in lc_ctx:
        lc_out = lc_ctx.get("output") or (
            fallback_lc.get("output") if fallback_lc else None
        )
        if lc_out is not None:
            lc_in = lc_ctx["input"]
            matched_skus.extend([lc_in.sku_id, lc_out.sku_id])
            long_context_dict = {
                "over_input_tokens": LONG_CONTEXT_OVER_TOKENS,
                "input_per_million": lc_in.rate_per_million,
                "output_per_million": lc_out.rate_per_million,
            }
            if (lc_cache := lc_ctx.get("cache_read")) is not None:
                matched_skus.append(lc_cache.sku_id)
                long_context_dict["cached_input_per_million"] = lc_cache.rate_per_million
            lc_think = lc_ctx.get("thinking_output") or lc_ctx.get("thinking_output_flag")
            if lc_think is None and fallback_lc is not None and "output" not in lc_ctx:
                lc_think = fallback_lc.get("thinking_output") or fallback_lc.get(
                    "thinking_output_flag"
                )
            if lc_think is not None:
                matched_skus.append(lc_think.sku_id)
                if lc_think.rate_per_million != lc_out.rate_per_million:
                    long_context_dict["reasoning_per_million"] = lc_think.rate_per_million
            if (lc_write := lc_ctx.get("cache_write_300")) is not None:
                matched_skus.append(lc_write.sku_id)
                long_context_dict["cache_write_per_million"] = lc_write.rate_per_million

    return {
        "input_per_million": std_in.rate_per_million,
        "output_per_million": std_out.rate_per_million,
        "cached_input_per_million": (
            std_cache.rate_per_million if std_cache is not None else None
        ),
        "reasoning_per_million": reasoning_rate,
        "cache_write_per_million": (
            std_write.rate_per_million if std_write is not None else None
        ),
        "long_context": long_context_dict,
        "skus": sorted(set(matched_skus)),
        "assumptions": format_assumptions(
            region,
            tier,
            modality,
            has_cache_write=std_write is not None,
        ),
    }


def _pick_variant(
    by_variant: Mapping[str, Mapping[bool, Mapping[str, ParsedSku]]],
    *,
    long_context: bool,
) -> str | None:
    candidates = [
        variant
        for variant, ctx_map in by_variant.items()
        if long_context in ctx_map
        and "input" in ctx_map[long_context]
        and "output" in ctx_map[long_context]
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda v: (_VARIANT_PRIORITY.get(v, 99), v))
