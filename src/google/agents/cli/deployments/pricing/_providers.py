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

"""Composable price providers and public lookup entry points."""

from __future__ import annotations

import datetime
import hashlib
import os
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import _http
from ._matching import (
    extract_model_location,
    match_snapshot_entry,
    normalize_model_name,
)
from ._overrides import OVERRIDES_ENV, load_customer_overrides, overrides_path
from ._skus import build_catalog_snapshot
from ._snapshots import (
    GcsSnapshotStore,
    LocalSnapshotStore,
    cache_dir,
    cache_uri,
)
from ._state import STATE
from ._types import (
    DEFAULT_ASSUMPTIONS,
    DEFAULT_PRICE_CONTEXT,
    EMPTY_DIGEST,
    PRICING_METADATA_SOURCE,
    PRICING_SOURCE_URL,
    SNAPSHOT_PARSER_VERSION,
    Price,
    PriceContext,
    PriceProvider,
    Prices,
    SnapshotStore,
    catalog_regions_for_location,
    is_offline,
    utc_today,
)


def _effective_context(model: str, context: PriceContext | None) -> PriceContext:
    if context is not None:
        return context.normalized()
    if loc := extract_model_location(model):
        return PriceContext(location=loc).normalized()
    return DEFAULT_PRICE_CONTEXT


def _is_current_parser_snapshot(snapshot: Mapping[str, Any]) -> bool:
    version = snapshot.get("parser_version")
    return (
        isinstance(version, int)
        and not isinstance(version, bool)
        and version >= SNAPSHOT_PARSER_VERSION
    )


def _has_current_today(snapshots: Sequence[Mapping[str, Any]], day: str) -> bool:
    return any(
        str(s.get("snapshot_date")) == day and _is_current_parser_snapshot(s)
        for s in snapshots
    )


def _select_entry_slice(
    entry: Mapping[str, Any], ctx: PriceContext
) -> Mapping[str, Any] | None:
    variants = entry.get("variants")
    variants_map = variants if isinstance(variants, Mapping) else {}
    for region in catalog_regions_for_location(ctx.location):
        if (region, ctx.tier, ctx.modality) == ("global", "standard", "text"):
            return entry
        variant = variants_map.get(f"{region}:{ctx.tier}:{ctx.modality}")
        if isinstance(variant, Mapping):
            return variant
    return None


class CatalogPriceProvider:
    """Layer 2 price provider backed by Cloud Billing Catalog daily snapshots."""

    def __init__(
        self,
        *,
        store: SnapshotStore | None = None,
        cache_root: Path | None = None,
        mirror_uri: str | None = None,
        page_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    ) -> None:
        if store is None:
            local = LocalSnapshotStore(cache_root)
            uri = cache_uri() if mirror_uri is None else mirror_uri.strip()
            store = GcsSnapshotStore(uri, local) if uri else local
        self._store = store
        self._page_fetcher = page_fetcher

    def resolve(
        self,
        model: str,
        when: datetime.date | None = None,
        *,
        context: PriceContext | None = None,
    ) -> Price | None:
        name = normalize_model_name(model)
        if not name:
            return None
        selected = self._select_snapshot(when=when)
        if selected is None:
            return None
        snapshot, fallback = selected
        entry = match_snapshot_entry(name, snapshot.get("entries"))
        if entry is None:
            return None
        ctx = _effective_context(model, context)
        chosen = _select_entry_slice(entry, ctx)
        if chosen is None:
            return None
        return Price(
            input=float(chosen["input_per_million"]),
            output=float(chosen["output_per_million"]),
            cached=(
                float(chosen["cached_input_per_million"])
                if chosen.get("cached_input_per_million") is not None
                else None
            ),
            reasoning=(
                float(chosen["reasoning_per_million"])
                if chosen.get("reasoning_per_million") is not None
                else None
            ),
            cache_write=(
                float(chosen["cache_write_per_million"])
                if chosen.get("cache_write_per_million") is not None
                else None
            ),
            long_context=(
                dict(chosen["long_context"])
                if isinstance(chosen.get("long_context"), Mapping)
                else None
            ),
            source=str(chosen.get("source") or entry.get("source") or PRICING_SOURCE_URL),
            skus=tuple(str(s) for s in chosen.get("skus") or ()),
            snapshot_date=str(snapshot["snapshot_date"]),
            snapshot_fallback=fallback,
            assumptions=str(chosen.get("assumptions") or DEFAULT_ASSUMPTIONS),
            provider_source=PRICING_METADATA_SOURCE,
        )

    def digest(self) -> str:
        selected = self._select_snapshot(when=None)
        if selected is None:
            return ""
        snapshot, _ = selected
        digest = snapshot.get("digest")
        return str(digest) if isinstance(digest, str) and digest else ""

    def _select_snapshot(
        self, *, when: datetime.date | None
    ) -> tuple[dict[str, Any], bool] | None:
        today = utc_today()
        snapshots = self._store.load_all()
        fetched = self._ensure_today_snapshot(today, snapshots)
        if fetched is not None:
            snapshots = self._store.load_all()
            day = today.isoformat()
            by_date = {str(s.get("snapshot_date")): s for s in snapshots}
            if day not in by_date or not _is_current_parser_snapshot(by_date[day]):
                by_date[day] = fetched
                snapshots = [by_date[d] for d in sorted(by_date)]
        if not snapshots:
            return None
        target_day = (when or today).isoformat()
        eligible = [s for s in snapshots if str(s["snapshot_date"]) <= target_day]
        if eligible:
            return eligible[-1], False
        return snapshots[0], True

    def _ensure_today_snapshot(
        self,
        today: datetime.date,
        existing_snapshots: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any] | None:
        day = today.isoformat()
        if _has_current_today(existing_snapshots, day) or is_offline():
            return None
        if self._page_fetcher is None:
            with STATE.lock:
                if STATE.fetch_failed_in_process:
                    return None
        # Single-flight lock prevents parallel fleet workers from stampeding Cloud Billing API.
        with STATE.fetch_lock:
            current_snapshots = self._store.load_all()
            if _has_current_today(current_snapshots, day):
                # Winner thread just saved today's snapshot; return it so caller reloads fresh data.
                for snap in reversed(current_snapshots):
                    if str(
                        snap.get("snapshot_date")
                    ) == day and _is_current_parser_snapshot(snap):
                        return snap
                return None
            if is_offline():
                return None
            if self._page_fetcher is None:
                with STATE.lock:
                    if STATE.fetch_failed_in_process:
                        return None
            skus = _http.fetch_vertex_skus(page_fetcher=self._page_fetcher)
            if skus is None:
                if self._page_fetcher is None:
                    with STATE.lock:
                        STATE.fetch_failed_in_process = True
                return None
            snapshot = build_catalog_snapshot(skus, snapshot_date=day)
            self._store.save(snapshot)
            return snapshot


class CompositePriceProvider:
    """Ordered chain of `PriceProvider` instances; first non-None match wins."""

    def __init__(self, providers: Sequence[PriceProvider]) -> None:
        self._providers = tuple(providers)

    def resolve(
        self,
        model: str,
        when: datetime.date | None = None,
        *,
        context: PriceContext | None = None,
    ) -> Price | None:
        for provider in self._providers:
            price = provider.resolve(model, when, context=context)
            if price is not None:
                return price
        return None

    def digest(self) -> str:
        active = [d for p in self._providers if (d := p.digest())]
        if not active:
            return EMPTY_DIGEST
        if len(active) == 1:
            return active[0]
        return hashlib.sha256(":".join(active).encode("utf-8")).hexdigest()[:12]


def default_price_provider(
    *,
    cache_root: Path | None = None,
    page_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    override_path: Path | None = None,
    mirror_uri: str | None = None,
) -> CompositePriceProvider:
    """Build default provider chain: customer overrides -> Cloud Billing catalog."""
    return CompositePriceProvider(
        (
            load_customer_overrides(override_path),
            CatalogPriceProvider(
                cache_root=cache_root,
                mirror_uri=mirror_uri,
                page_fetcher=page_fetcher,
            ),
        )
    )


_PRICE_FAST_TTL_SECONDS = 2.0


def _stat_mtime_ns(path: Path | None) -> int:
    if path is None:
        return 0
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def resolve_price(
    model: str,
    when: datetime.date | None = None,
    *,
    context: PriceContext | None = None,
    cache_root: Path | None = None,
    page_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    override_path: Path | None = None,
    mirror_uri: str | None = None,
    providers: Sequence[PriceProvider] | None = None,
) -> Price | None:
    """Resolve `model` price on `when` (UTC date, default today) via provider chain."""
    use_fast_cache = (
        providers is None
        and page_fetcher is None
        and mirror_uri is None
        and not cache_uri()
    )
    if use_fast_cache:
        today = utc_today()
        target_day = (when or today).isoformat()
        eff_ctx = _effective_context(model, context)
        context_key = f"{eff_ctx.location}:{eff_ctx.tier}:{eff_ctx.modality}"
        eff_cache_path = cache_root if cache_root is not None else cache_dir()
        eff_override_path = (
            override_path if override_path is not None else overrides_path()
        )
        with STATE.lock:
            mem_count = len(STATE.memory_snapshots)
        cache_stamp = (
            f"{eff_cache_path}:{_stat_mtime_ns(eff_cache_path)}"
            f"|{eff_override_path}:{_stat_mtime_ns(eff_override_path)}"
            f"|{os.environ.get(OVERRIDES_ENV, '').strip()}|{mem_count}"
        )
        fast_key = (
            model,
            target_day,
            cache_stamp,
            str(is_offline()),
            today.isoformat(),
            context_key,
        )
        now = time.monotonic()
        with STATE.lock:
            hit = STATE.price_fast_cache.get(fast_key)
            if hit is not None and now < hit[0]:
                return hit[1]
        chain = default_price_provider(
            cache_root=cache_root,
            override_path=override_path,
        )
        price = chain.resolve(model, when, context=context)
        if price is not None:
            with STATE.lock:
                if len(STATE.price_fast_cache) >= 512:
                    STATE.price_fast_cache.clear()
                STATE.price_fast_cache[fast_key] = (now + _PRICE_FAST_TTL_SECONDS, price)
        return price

    chain = (
        CompositePriceProvider(providers)
        if providers is not None
        else default_price_provider(
            cache_root=cache_root,
            page_fetcher=page_fetcher,
            override_path=override_path,
            mirror_uri=mirror_uri,
        )
    )
    return chain.resolve(model, when, context=context)


def prices_digest(
    *,
    cache_root: Path | None = None,
    page_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    override_path: Path | None = None,
    mirror_uri: str | None = None,
    providers: Sequence[PriceProvider] | None = None,
) -> str:
    """Digest of active pricing sources, changing when overrides or catalog change."""
    chain = (
        CompositePriceProvider(providers)
        if providers is not None
        else default_price_provider(
            cache_root=cache_root,
            page_fetcher=page_fetcher,
            override_path=override_path,
            mirror_uri=mirror_uri,
        )
    )
    return chain.digest()


def price_of(
    model: str,
    when: datetime.date | None = None,
    *,
    context: PriceContext | None = None,
) -> Price | None:
    """Resolve `model` price on `when` (default UTC today), or None when unpriced.

    The fold passes the step's UTC date, so re-read trajectories keep their day's rate.
    """
    return resolve_price(model, when=when, context=context)


def prices_for_context(context: PriceContext | None) -> Prices:
    """Return a `Prices` lookup callback bound to `context` (or `price_of` if default)."""
    if context is None or context.is_default:
        return price_of
    norm_ctx = context.normalized()

    def _lookup(model: str, when: datetime.date | None = None) -> Price | None:
        return price_of(model, when=when, context=norm_ctx)

    return _lookup
