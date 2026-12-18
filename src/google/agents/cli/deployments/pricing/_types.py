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

"""Shared pricing contracts, constants, cost calculation, and provenance helpers."""

from __future__ import annotations

import datetime
import hashlib
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ._usage import TokenUsage, price_usage

VERTEX_AI_SERVICE_ID = "C7E2-9256-1C43"
CLOUD_BILLING_SKUS_URL = (
    f"https://cloudbilling.googleapis.com/v1/services/{VERTEX_AI_SERVICE_ID}/skus"
)
PRICING_SOURCE_URL = "https://cloud.google.com/model-garden/pricing"
PRICING_METADATA_SOURCE = "cloudbilling_catalog"
OVERRIDE_METADATA_SOURCE = "customer_override"
DEFAULT_ASSUMPTIONS = "Vertex AI global endpoint, Standard tier, OnDemand USD."
CLAUDE_ASSUMPTIONS = (
    "Vertex AI global endpoint, Standard tier, OnDemand USD (300s cache-write TTL)."
)
DEFAULT_OVERRIDE_ASSUMPTIONS = "Customer price override USD."

CACHE_DIR_ENV = "AGENTS_CLI_PRICE_CACHE_DIR"
CACHE_URI_ENV = "AGENTS_CLI_PRICE_CACHE_URI"
OFFLINE_ENV = "AGENTS_CLI_PRICE_OFFLINE"
OVERRIDES_ENV = "AGENTS_CLI_PRICE_OVERRIDES"
DEFAULT_OVERRIDES_FILENAMES = ("prices.yaml", "prices.json")

LONG_CONTEXT_OVER_TOKENS = 200_000
EMPTY_DIGEST = hashlib.sha256(b"").hexdigest()[:12]
SNAPSHOT_PARSER_VERSION = 2
SNAPSHOT_FALLBACK_CAVEAT = "Priced from earliest cached Cloud Billing snapshot (trace predates cached snapshots)."

_REGION_LABELS: dict[str, str] = {
    "global": "global endpoint",
    "regional": "regional endpoint",
    "us": "us regional endpoint",
    "eu": "eu regional endpoint",
}
_TIER_LABELS: dict[str, str] = {
    "standard": "Standard",
    "priority": "Priority",
    "batch": "Batch",
    "flex": "Flex",
    "deferred": "Deferred",
    "offpeak": "Off-peak",
    "fast": "Fast",
}


@dataclass(frozen=True)
class PriceContext:
    """Multi-dimensional pricing coordinates: endpoint location, service tier, modality."""

    location: str = "global"
    tier: str = "standard"
    modality: str = "text"

    def normalized(self) -> PriceContext:
        loc = (self.location or "global").strip().lower() or "global"
        tier = (self.tier or "standard").strip().lower() or "standard"
        mod = (self.modality or "text").strip().lower() or "text"
        if loc == self.location and tier == self.tier and mod == self.modality:
            return self
        return PriceContext(location=loc, tier=tier, modality=mod)

    @property
    def is_default(self) -> bool:
        norm = self.normalized()
        return (norm.location, norm.tier, norm.modality) == (
            "global",
            "standard",
            "text",
        )


DEFAULT_PRICE_CONTEXT = PriceContext()


def catalog_regions_for_location(location: str) -> tuple[str, ...]:
    """Return ordered Cloud Billing catalog region keys to try for `location`."""
    loc = (location or "global").strip().lower() or "global"
    if loc == "global":
        return ("global",)
    if loc == "regional":
        return ("regional", "global")
    if loc == "us" or loc.startswith("us-"):
        return ("us", "regional", "global")
    if loc in ("eu", "europe") or loc.startswith("europe-"):
        return ("eu", "regional", "global")
    return ("regional", "global")


def format_assumptions(
    region: str,
    tier: str,
    modality: str,
    *,
    has_cache_write: bool = False,
) -> str:
    """Format provenance assumptions string for a catalog pricing slice."""
    reg = (region or "global").strip().lower() or "global"
    tr = (tier or "standard").strip().lower() or "standard"
    mod = (modality or "text").strip().lower() or "text"
    if (reg, tr, mod) == ("global", "standard", "text"):
        return CLAUDE_ASSUMPTIONS if has_cache_write else DEFAULT_ASSUMPTIONS
    region_label = _REGION_LABELS.get(reg, f"{reg} endpoint")
    tier_label = _TIER_LABELS.get(tr, tr.title())
    mod_part = "" if mod == "text" else f", {mod} modality"
    ttl_part = " (300s cache-write TTL)" if has_cache_write else ""
    return (
        f"Vertex AI {region_label}, {tier_label} tier{mod_part}, OnDemand USD{ttl_part}."
    )


def format_unpriced_models_caveat(models: Iterable[str]) -> str:
    """Format an actionable caveat naming up to three unpriced models."""
    unique = sorted({m.strip() for m in models if isinstance(m, str) and m.strip()})
    if not unique:
        return ""
    shown = ", ".join(unique[:3])
    if len(unique) > 3:
        shown = f"{shown} and {len(unique) - 3} more"
    prefix = "Unpriced model" if len(unique) == 1 else "Unpriced models"
    return f"{prefix}: {shown} (configure rates in prices.yaml)."


@dataclass(frozen=True)
class Price:
    """USD per million tokens. `cached` is the cache-read rate (None: bills as input)."""

    input: float
    output: float
    cached: float | None
    reasoning: float | None
    cache_write: float | None
    long_context: dict[str, Any] | None
    source: str = ""
    skus: tuple[str, ...] = ()
    snapshot_date: str = ""
    snapshot_fallback: bool = False
    assumptions: str = ""
    provider_source: str = ""

    def effective(self, *, long_context: bool) -> Price:
        """Tier rates with `long_context` flattened so aggregated calls price once."""
        if not long_context or not self.long_context:
            if self.long_context is None:
                return self
            return Price(
                self.input,
                self.output,
                self.cached,
                self.reasoning,
                self.cache_write,
                None,
                self.source,
                self.skus,
                self.snapshot_date,
                self.snapshot_fallback,
                self.assumptions,
                self.provider_source,
            )
        lc = self.long_context
        cached_lc = lc.get("cached_input_per_million")
        write_lc = lc.get("cache_write_per_million")
        return Price(
            lc["input_per_million"],
            lc["output_per_million"],
            self.cached if cached_lc is None else cached_lc,
            lc.get("reasoning_per_million"),
            self.cache_write if write_lc is None else write_lc,
            None,
            self.source,
            self.skus,
            self.snapshot_date,
            self.snapshot_fallback,
            self.assumptions,
            self.provider_source,
        )

    def cost_parts(
        self,
        prompt: int,
        completion: int,
        *,
        cached: int = 0,
        reasoning: int = 0,
        cache_write: int = 0,
        long_context: bool | None = None,
    ) -> tuple[float, float, float]:
        """Return `(uncached_input_usd, cached_input_usd, output_usd)`.

        `long_context=None` applies the single-call `> over_input_tokens` check;
        pass `False` when pricing multi-call aggregate token totals.
        """
        usage = TokenUsage.from_inclusive(
            prompt,
            completion,
            cached=cached,
            cache_write=cache_write,
            reasoning=reasoning,
        )
        breakdown = price_usage(usage, self, long_context=long_context)
        return (
            breakdown.uncached_input_usd + breakdown.cache_write_usd,
            breakdown.cache_read_usd,
            breakdown.total_output_usd,
        )

    def cost(
        self,
        prompt: int,
        completion: int,
        *,
        cached: int = 0,
        reasoning: int = 0,
        cache_write: int = 0,
        long_context: bool | None = None,
    ) -> float:
        """Cost of one call. `prompt` includes cached/write parts; `completion` includes reasoning."""
        return sum(
            self.cost_parts(
                prompt,
                completion,
                cached=cached,
                reasoning=reasoning,
                cache_write=cache_write,
                long_context=long_context,
            )
        )


# (model name, the step's date) -> its price (`price_of`), or None when not priced.
Prices = Callable[[str, datetime.date | None], Price | None]


class PriceProvider(Protocol):
    """Source of `Price` rates keyed by model identifier and UTC step date."""

    def resolve(
        self,
        model: str,
        when: datetime.date | None = None,
        *,
        context: PriceContext | None = None,
    ) -> Price | None: ...

    def digest(self) -> str: ...


class SnapshotStore(Protocol):
    """Persistence adapter for daily normalized catalog snapshots."""

    def load_all(self) -> list[dict[str, Any]]: ...

    def save(self, snapshot: Mapping[str, Any]) -> Path | None: ...

    def has_local_day(self, day: str) -> bool: ...


@dataclass(frozen=True)
class SkuKey:
    """Structured dimensions parsed from a Cloud Billing Vertex AI SKU."""

    family: str
    modality: str
    kind: str
    long_context: bool
    tier: str
    region: str
    variant: str = ""


@dataclass(frozen=True)
class ParsedSku:
    """A priced Cloud Billing SKU with normalized USD per-million-token rate."""

    sku_id: str
    key: SkuKey
    rate_per_million: float
    description: str


def summarize_pricing(rates: Iterable[Price]) -> dict[str, Any] | None:
    """Summarize provenance across `rates`, or None when none carry metadata."""
    used = [
        r
        for r in rates
        if r.snapshot_date or r.skus or r.provider_source or r.source or r.assumptions
    ]
    if not used:
        return None
    sources = list(
        dict.fromkeys(
            (r.provider_source or PRICING_METADATA_SOURCE)
            for r in used
            if (r.provider_source or r.snapshot_date or r.skus)
        )
    )
    source = (
        "mixed"
        if len(sources) > 1
        else (sources[0] if sources else PRICING_METADATA_SOURCE)
    )
    dates = [r.snapshot_date for r in used if r.snapshot_date]
    assumptions = [r.assumptions for r in used if r.assumptions]
    skus = sorted({sku for r in used for sku in r.skus})
    summary: dict[str, Any] = {
        "source": source,
        "snapshot_date": max(dates) if dates else "",
        "assumptions": "; ".join(dict.fromkeys(assumptions)),
        "skus": skus,
    }
    if any(r.snapshot_fallback for r in used):
        summary["fallback"] = True
    return summary


def pricing_metadata(rates: Iterable[Price]) -> dict[str, Any] | None:
    """ATIF `final_metrics` provenance, or None when no rate carries metadata."""
    summary = summarize_pricing(rates)
    if summary is None:
        return None
    meta: dict[str, Any] = {
        "source": summary["source"],
        "snapshot_date": summary["snapshot_date"],
        "assumptions": summary["assumptions"],
    }
    if summary["skus"] or summary["source"] == PRICING_METADATA_SOURCE:
        meta["skus"] = summary["skus"]
    if summary.get("fallback"):
        meta["fallback"] = True
    return meta


def is_offline() -> bool:
    return os.environ.get(OFFLINE_ENV, "").strip().lower() in ("1", "true", "yes")


def utc_today() -> datetime.date:
    return datetime.datetime.now(datetime.UTC).date()


def utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def parse_iso_datetime(value: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 timestamp string into a `datetime`, or None when invalid."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_iso_date(value: Any) -> datetime.date | None:
    """Parse an ISO-8601 timestamp string into its UTC calendar date."""
    parsed = parse_iso_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return parsed.astimezone(datetime.UTC).date()
