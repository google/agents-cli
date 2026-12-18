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

"""Customer price override provider (Layer 1)."""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from google.agents.cli.extension._paths import user_config_root

from ._matching import extract_model_location, match_model_keys, normalize_model_name
from ._state import STATE
from ._types import (
    DEFAULT_OVERRIDE_ASSUMPTIONS,
    DEFAULT_OVERRIDES_FILENAMES,
    DEFAULT_PRICE_CONTEXT,
    OVERRIDE_METADATA_SOURCE,
    OVERRIDES_ENV,
    Price,
    PriceContext,
    catalog_regions_for_location,
    utc_today,
)

logger = logging.getLogger(__name__)
_INVALID: Any = object()


@dataclass(frozen=True)
class OverrideRule:
    """One price override window for a model family."""

    input_per_million: float
    output_per_million: float
    cached_input_per_million: float | None = None
    reasoning_per_million: float | None = None
    cache_write_per_million: float | None = None
    long_context: dict[str, Any] | None = None
    from_date: datetime.date | None = None
    until_date: datetime.date | None = None
    location: str | None = None
    tier: str | None = None
    modality: str | None = None
    skus: tuple[str, ...] = ()
    source: str = OVERRIDE_METADATA_SOURCE
    assumptions: str = DEFAULT_OVERRIDE_ASSUMPTIONS
    order: int = 0

    def applies_on(self, target_day: datetime.date) -> bool:
        if self.from_date is not None and target_day < self.from_date:
            return False
        return not (self.until_date is not None and target_day > self.until_date)

    def context_specificity(self, context: PriceContext) -> tuple[int, int, int] | None:
        """Return `(loc_score, tier_score, mod_score)` when matching, else None."""
        ctx = context.normalized()
        if self.location is None:
            loc_score = 0
        elif self.location == ctx.location:
            loc_score = 2
        elif (
            ctx.location != "global"
            and self.location != "global"
            and self.location in catalog_regions_for_location(ctx.location)
        ):
            loc_score = 1
        else:
            return None

        if self.tier is None:
            tier_score = 0
        elif self.tier == ctx.tier:
            tier_score = 1
        else:
            return None

        if self.modality is None:
            mod_score = 0
        elif self.modality == ctx.modality:
            mod_score = 1
        else:
            return None

        return (loc_score, tier_score, mod_score)


@dataclass(frozen=True)
class _OverrideEntry:
    model: str
    aliases: tuple[str, ...]
    rules: tuple[OverrideRule, ...]


class CustomerOverrideProvider:
    """Layer 1 price provider backed by parsed customer override rules."""

    def __init__(
        self,
        entries: Mapping[str, _OverrideEntry] | None = None,
        *,
        digest_value: str = "",
    ) -> None:
        self._entries: dict[str, _OverrideEntry] = dict(entries or {})
        self._digest = digest_value
        candidates: list[tuple[str, _OverrideEntry]] = []
        for canonical, entry in self._entries.items():
            candidates.append((canonical, entry))
            for alias in entry.aliases:
                candidates.append((alias, entry))
        self._candidates = tuple(candidates)

    def digest(self) -> str:
        return self._digest

    def resolve(
        self,
        model: str,
        when: datetime.date | None = None,
        *,
        context: PriceContext | None = None,
    ) -> Price | None:
        if not self._candidates:
            return None
        name = normalize_model_name(model)
        matched = match_model_keys(name, self._candidates)
        if matched is None:
            return None
        target_day = when or utc_today()
        if context is not None:
            ctx = context.normalized()
        elif loc := extract_model_location(model):
            ctx = PriceContext(location=loc).normalized()
        else:
            ctx = DEFAULT_PRICE_CONTEXT
        ranked: list[
            tuple[
                tuple[tuple[int, int, int], tuple[int, datetime.date, int, int]],
                OverrideRule,
            ]
        ] = []
        for r in matched.rules:
            if not r.applies_on(target_day):
                continue
            spec = r.context_specificity(ctx)
            if spec is not None:
                ranked.append(((spec, _rule_rank(r)), r))
        if not ranked:
            return None
        _, chosen = max(ranked, key=lambda pair: pair[0])
        snapshot_date = chosen.from_date.isoformat() if chosen.from_date else ""
        return Price(
            input=chosen.input_per_million,
            output=chosen.output_per_million,
            cached=chosen.cached_input_per_million,
            reasoning=chosen.reasoning_per_million,
            cache_write=chosen.cache_write_per_million,
            long_context=dict(chosen.long_context) if chosen.long_context else None,
            source=chosen.source,
            skus=chosen.skus,
            snapshot_date=snapshot_date,
            snapshot_fallback=False,
            assumptions=chosen.assumptions,
            provider_source=OVERRIDE_METADATA_SOURCE,
        )


def _rule_rank(rule: OverrideRule) -> tuple[int, datetime.date, int, int]:
    bounded_start = 1 if rule.from_date is not None else 0
    bounded_end = 1 if rule.until_date is not None else 0
    start_ord = rule.from_date or datetime.date.min
    return (bounded_start, start_ord, bounded_end, rule.order)


def overrides_path() -> Path | None:
    """Return configured override path if env set or default file exists."""
    env_value = os.environ.get(OVERRIDES_ENV, "").strip()
    if env_value:
        return Path(env_value)
    cfg_dir = user_config_root()
    for filename in DEFAULT_OVERRIDES_FILENAMES:
        candidate = cfg_dir / filename
        if candidate.is_file():
            return candidate
    return None


def load_customer_overrides(
    override_path: Path | None = None,
) -> CustomerOverrideProvider:
    """Load and cache active customer price overrides, failing open on errors."""
    explicit = override_path is not None or bool(
        os.environ.get(OVERRIDES_ENV, "").strip()
    )
    target = override_path if override_path is not None else overrides_path()
    if target is None:
        return _EMPTY_PROVIDER

    try:
        st = target.stat()
    except OSError as exc:
        if explicit:
            STATE.warn_once(
                logger,
                f"override:missing:{target}",
                "Price overrides file %s is not readable (%s); falling back to catalog.",
                target,
                type(exc).__name__,
            )
        return _EMPTY_PROVIDER

    cache_key = str(target)
    with STATE.lock:
        cached = STATE.override_cache.get(cache_key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]

    try:
        raw_text = target.read_text(encoding="utf-8")
        raw = (
            json.loads(raw_text)
            if target.suffix.lower() == ".json"
            else yaml.safe_load(raw_text)
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        STATE.warn_once(
            logger,
            f"override:parse:{target}",
            "Could not parse price overrides file %s (%s); ignoring overrides.",
            target,
            type(exc).__name__,
        )
        return _EMPTY_PROVIDER

    if raw is None:
        return _EMPTY_PROVIDER

    provider = parse_override_document(raw, location=str(target))
    with STATE.lock:
        STATE.override_cache[cache_key] = (st.st_mtime_ns, st.st_size, provider)
    return provider


def parse_override_document(
    raw: Any, *, location: str = "<memory>"
) -> CustomerOverrideProvider:
    """Parse an override mapping document into a `CustomerOverrideProvider`."""
    if not isinstance(raw, Mapping):
        STATE.warn_once(
            logger,
            f"override:root:{location}",
            "Price overrides in %s must be a mapping; ignoring overrides.",
            location,
        )
        return _EMPTY_PROVIDER

    raw_entries = raw.get("entries")
    if not isinstance(raw_entries, Mapping):
        STATE.warn_once(
            logger,
            f"override:entries:{location}",
            "Price overrides in %s lack an 'entries' mapping; ignoring overrides.",
            location,
        )
        return _EMPTY_PROVIDER

    base_assumptions = _str_opt(raw.get("assumptions")) or DEFAULT_OVERRIDE_ASSUMPTIONS
    base_label = _str_opt(raw.get("source"))
    if base_label and base_label != OVERRIDE_METADATA_SOURCE:
        default_assumptions = f"{base_label}: {base_assumptions}"
    else:
        default_assumptions = base_assumptions

    parsed_entries: dict[str, _OverrideEntry] = {}
    canonical_digest_items: dict[str, Any] = {}
    for raw_model, raw_spec in raw_entries.items():
        if not isinstance(raw_model, str):
            continue
        canonical = normalize_model_name(raw_model)
        if not canonical:
            continue
        entry_specs: Sequence[Any] = (
            raw_spec if isinstance(raw_spec, list) else [raw_spec]
        )
        rules: list[OverrideRule] = []
        aliases: list[str] = []
        for order, item in enumerate(entry_specs):
            rule, rule_aliases = _parse_rule(
                canonical,
                item,
                order=order,
                default_assumptions=default_assumptions,
                location=location,
            )
            if rule is not None:
                rules.append(rule)
                aliases.extend(rule_aliases)
        if not rules:
            continue
        unique_aliases = tuple(dict.fromkeys(aliases))
        parsed_entries[canonical] = _OverrideEntry(
            model=canonical, aliases=unique_aliases, rules=tuple(rules)
        )
        canonical_digest_items[canonical] = {
            "aliases": list(unique_aliases),
            "rules": [_rule_digest_dict(r) for r in rules],
        }

    if not parsed_entries:
        return _EMPTY_PROVIDER
    payload = json.dumps(canonical_digest_items, sort_keys=True, separators=(",", ":"))
    digest_value = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    return CustomerOverrideProvider(parsed_entries, digest_value=digest_value)


def _parse_rule(
    model: str,
    item: Any,
    *,
    order: int,
    default_assumptions: str,
    location: str,
) -> tuple[OverrideRule | None, list[str]]:
    if not isinstance(item, Mapping):
        STATE.warn_once(
            logger,
            f"override:rule:{location}:{model}:{order}",
            "Ignoring non-mapping override rule for %s in %s.",
            model,
            location,
        )
        return None, []

    in_rate = _rate_val(item.get("input_per_million"))
    out_rate = _rate_val(item.get("output_per_million"))
    if in_rate is None or out_rate is None:
        STATE.warn_once(
            logger,
            f"override:rates:{location}:{model}:{order}",
            "Ignoring override rule for %s in %s: non-negative input_per_million and "
            "output_per_million are required.",
            model,
            location,
        )
        return None, []

    cached_rate = _optional_rate(item, "cached_input_per_million", model, location)
    reasoning_rate = _optional_rate(item, "reasoning_per_million", model, location)
    cache_write_rate = _optional_rate(item, "cache_write_per_million", model, location)
    if (
        cached_rate is _INVALID
        or reasoning_rate is _INVALID
        or cache_write_rate is _INVALID
    ):
        return None, []

    from_date = _parse_date_field(item, "from", model, location)
    until_date = _parse_date_field(item, "until", model, location)
    if from_date is _INVALID or until_date is _INVALID:
        return None, []
    if (
        isinstance(from_date, datetime.date)
        and isinstance(until_date, datetime.date)
        and from_date > until_date
    ):
        STATE.warn_once(
            logger,
            f"override:range:{location}:{model}:{order}",
            "Ignoring override rule for %s in %s: 'from' (%s) exceeds 'until' (%s).",
            model,
            location,
            from_date.isoformat(),
            until_date.isoformat(),
        )
        return None, []

    lc = _parse_long_context(item.get("long_context"), model, location)
    if lc is _INVALID:
        return None, []

    ctx_location = _optional_context_dim(item, "location", model, location)
    ctx_tier = _optional_context_dim(item, "tier", model, location)
    ctx_modality = _optional_context_dim(item, "modality", model, location)
    if ctx_location is _INVALID or ctx_tier is _INVALID or ctx_modality is _INVALID:
        return None, []

    raw_aliases = item.get("aliases")
    aliases = [
        norm
        for raw_a in (raw_aliases if isinstance(raw_aliases, list) else ())
        if isinstance(raw_a, str) and (norm := normalize_model_name(raw_a))
    ]
    raw_skus = item.get("skus")
    skus = tuple(
        str(s).strip()
        for s in (raw_skus if isinstance(raw_skus, list) else ())
        if isinstance(s, str) and s.strip()
    )
    assumptions = _str_opt(item.get("assumptions")) or default_assumptions
    rule_label = _str_opt(item.get("source"))
    if (
        rule_label
        and rule_label != OVERRIDE_METADATA_SOURCE
        and rule_label not in assumptions
    ):
        assumptions = f"{rule_label}: {assumptions}"

    return (
        OverrideRule(
            input_per_million=in_rate,
            output_per_million=out_rate,
            cached_input_per_million=cached_rate,  # type: ignore[arg-type]
            reasoning_per_million=reasoning_rate,  # type: ignore[arg-type]
            cache_write_per_million=cache_write_rate,  # type: ignore[arg-type]
            long_context=lc,  # type: ignore[arg-type]
            from_date=from_date,  # type: ignore[arg-type]
            until_date=until_date,  # type: ignore[arg-type]
            location=ctx_location,  # type: ignore[arg-type]
            tier=ctx_tier,  # type: ignore[arg-type]
            modality=ctx_modality,  # type: ignore[arg-type]
            skus=skus,
            source=OVERRIDE_METADATA_SOURCE,
            assumptions=assumptions,
            order=order,
        ),
        aliases,
    )


def _rule_digest_dict(rule: OverrideRule) -> dict[str, Any]:
    out: dict[str, Any] = {
        "in": rule.input_per_million,
        "out": rule.output_per_million,
        "cached": rule.cached_input_per_million,
        "reasoning": rule.reasoning_per_million,
        "write": rule.cache_write_per_million,
        "lc": rule.long_context,
        "from": rule.from_date.isoformat() if rule.from_date else None,
        "until": rule.until_date.isoformat() if rule.until_date else None,
        "skus": list(rule.skus),
        "source": rule.source,
        "assumptions": rule.assumptions,
    }
    if rule.location is not None:
        out["location"] = rule.location
    if rule.tier is not None:
        out["tier"] = rule.tier
    if rule.modality is not None:
        out["modality"] = rule.modality
    return out


def _rate_val(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    f = float(value)
    if not math.isfinite(f) or f < 0:
        return None
    return f


def _optional_rate(
    item: Mapping[str, Any], key: str, model: str, location: str
) -> float | None:
    if key not in item or item[key] is None:
        return None
    val = _rate_val(item[key])
    if val is None:
        STATE.warn_once(
            logger,
            f"override:opt:{location}:{model}:{key}",
            "Ignoring override rule for %s in %s: invalid %s.",
            model,
            location,
            key,
        )
        return _INVALID
    return val


def _parse_date_field(
    item: Mapping[str, Any], key: str, model: str, location: str
) -> datetime.date | None:
    if key not in item or item[key] is None:
        return None
    raw = item[key]
    if isinstance(raw, datetime.date) and not isinstance(raw, datetime.datetime):
        return raw
    if isinstance(raw, str):
        try:
            return datetime.date.fromisoformat(raw.strip())
        except ValueError:
            pass
    STATE.warn_once(
        logger,
        f"override:date:{location}:{model}:{key}",
        "Ignoring override rule for %s in %s: invalid %s date %r (expected YYYY-MM-DD).",
        model,
        location,
        key,
        raw,
    )
    return _INVALID


def _parse_long_context(raw: Any, model: str, location: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        STATE.warn_once(
            logger,
            f"override:lc:{location}:{model}",
            "Ignoring override rule for %s in %s: long_context must be a mapping.",
            model,
            location,
        )
        return _INVALID
    over = raw.get("over_input_tokens")
    in_rate = _rate_val(raw.get("input_per_million"))
    out_rate = _rate_val(raw.get("output_per_million"))
    if (
        isinstance(over, bool)
        or not isinstance(over, int)
        or over <= 0
        or in_rate is None
        or out_rate is None
    ):
        STATE.warn_once(
            logger,
            f"override:lcval:{location}:{model}",
            "Ignoring override rule for %s in %s: invalid long_context values.",
            model,
            location,
        )
        return _INVALID
    out: dict[str, Any] = {
        "over_input_tokens": over,
        "input_per_million": in_rate,
        "output_per_million": out_rate,
    }
    for key in (
        "cached_input_per_million",
        "reasoning_per_million",
        "cache_write_per_million",
    ):
        val = _optional_rate(raw, key, model, location)
        if val is _INVALID:
            return _INVALID
        if val is not None:
            out[key] = val
    return out


def _str_opt(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _optional_context_dim(
    item: Mapping[str, Any], key: str, model: str, location: str
) -> str | None:
    if key not in item or item[key] is None:
        return None
    raw = item[key]
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    STATE.warn_once(
        logger,
        f"override:ctx:{location}:{model}:{key}",
        "Ignoring override rule for %s in %s: invalid %s.",
        model,
        location,
        key,
    )
    return _INVALID


_EMPTY_PROVIDER = CustomerOverrideProvider()
