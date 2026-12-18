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

"""Model pricing resolution, Cloud Billing Catalog snapshots, and overrides."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ._billed import (
    BILLING_EXPORT_ENV,
    DEFAULT_BILLING_MAX_BYTES_BILLED,
    BilledAgentCost,
    BilledCostReader,
    BilledCostReport,
    BilledProjectSummary,
    SpendReconciliation,
    reconcile_spend,
    resolve_billing_export_table,
)
from ._http import GCS_SNAPSHOT_MAX_BYTES, authorized_session, fetch_vertex_skus
from ._labels import (
    ADK_AGENT_LABEL,
    ADK_ENV_LABEL,
    build_vertex_billing_labels,
    encode_vertex_labels_header,
    sanitize_billing_label,
)
from ._matching import extract_model_location, match_model_keys, normalize_model_name
from ._overrides import (
    CustomerOverrideProvider,
    OverrideRule,
    load_customer_overrides,
    overrides_path,
    parse_override_document,
)
from ._providers import (
    CatalogPriceProvider,
    CompositePriceProvider,
    default_price_provider,
    price_of,
    prices_digest,
    prices_for_context,
    resolve_price,
)
from ._reprice import (
    extract_cost_source,
    reprice_atif_estimates,
    reprice_eval_bundle,
)
from ._skus import build_catalog_snapshot, find_unparsed_token_skus, parse_sku
from ._snapshots import (
    GcsSnapshotStore,
    LocalSnapshotStore,
    cache_dir,
    cache_uri,
    write_snapshot,
)
from ._split import attach_case_cost_splits, case_cost_split
from ._state import STATE, PricingState
from ._types import (
    CACHE_DIR_ENV,
    CACHE_URI_ENV,
    CLAUDE_ASSUMPTIONS,
    CLOUD_BILLING_SKUS_URL,
    DEFAULT_ASSUMPTIONS,
    DEFAULT_OVERRIDE_ASSUMPTIONS,
    DEFAULT_OVERRIDES_FILENAMES,
    DEFAULT_PRICE_CONTEXT,
    LONG_CONTEXT_OVER_TOKENS,
    OFFLINE_ENV,
    OVERRIDE_METADATA_SOURCE,
    OVERRIDES_ENV,
    PRICING_METADATA_SOURCE,
    PRICING_SOURCE_URL,
    SNAPSHOT_FALLBACK_CAVEAT,
    SNAPSHOT_PARSER_VERSION,
    VERTEX_AI_SERVICE_ID,
    ParsedSku,
    Price,
    PriceContext,
    PriceProvider,
    Prices,
    SkuKey,
    SnapshotStore,
    catalog_regions_for_location,
    format_assumptions,
    format_unpriced_models_caveat,
    parse_iso_date,
    parse_iso_datetime,
    pricing_metadata,
    summarize_pricing,
)
from ._usage import (
    CostBreakdown,
    TokenUsage,
    UsageDialect,
    normalize_usage,
    price_usage,
)

if TYPE_CHECKING:
    from ._spend import (
        CORE_SPEND_TARGETS,
        AgentSpendResult,
        AgentSpikeWindow,
        CoreAgentTarget,
        SpendBasis,
        SpendProvenance,
        SpendSeriesPoint,
        compute_agent_spike_windows,
        compute_fleet_mtd_spend,
        core_targets_from_rows,
        discover_core_targets,
    )

    DIGEST: str

_SPEND_EXPORTS = frozenset(
    {
        "CORE_SPEND_TARGETS",
        "AgentSpendResult",
        "AgentSpikeWindow",
        "CoreAgentTarget",
        "SpendBasis",
        "SpendProvenance",
        "SpendSeriesPoint",
        "compute_agent_spike_windows",
        "compute_fleet_mtd_spend",
        "core_targets_from_rows",
        "discover_core_targets",
    }
)

__all__ = [
    "ADK_AGENT_LABEL",
    "ADK_ENV_LABEL",
    "BILLING_EXPORT_ENV",
    "CACHE_DIR_ENV",
    "CACHE_URI_ENV",
    "CLAUDE_ASSUMPTIONS",
    "CLOUD_BILLING_SKUS_URL",
    "CORE_SPEND_TARGETS",
    "DEFAULT_ASSUMPTIONS",
    "DEFAULT_BILLING_MAX_BYTES_BILLED",
    "DEFAULT_OVERRIDES_FILENAMES",
    "DEFAULT_OVERRIDE_ASSUMPTIONS",
    "DEFAULT_PRICE_CONTEXT",
    "DIGEST",
    "GCS_SNAPSHOT_MAX_BYTES",
    "LONG_CONTEXT_OVER_TOKENS",
    "OFFLINE_ENV",
    "OVERRIDES_ENV",
    "OVERRIDE_METADATA_SOURCE",
    "PRICING_METADATA_SOURCE",
    "PRICING_SOURCE_URL",
    "SNAPSHOT_FALLBACK_CAVEAT",
    "SNAPSHOT_PARSER_VERSION",
    "STATE",
    "VERTEX_AI_SERVICE_ID",
    "AgentSpendResult",
    "AgentSpikeWindow",
    "BilledAgentCost",
    "BilledCostReader",
    "BilledCostReport",
    "BilledProjectSummary",
    "CatalogPriceProvider",
    "CompositePriceProvider",
    "CoreAgentTarget",
    "CostBreakdown",
    "CustomerOverrideProvider",
    "GcsSnapshotStore",
    "LocalSnapshotStore",
    "OverrideRule",
    "ParsedSku",
    "Price",
    "PriceContext",
    "PriceProvider",
    "Prices",
    "PricingState",
    "SkuKey",
    "SnapshotStore",
    "SpendBasis",
    "SpendProvenance",
    "SpendReconciliation",
    "SpendSeriesPoint",
    "TokenUsage",
    "UsageDialect",
    "_reset_process_state",
    "attach_case_cost_splits",
    "authorized_session",
    "build_catalog_snapshot",
    "build_vertex_billing_labels",
    "cache_dir",
    "cache_uri",
    "case_cost_split",
    "catalog_regions_for_location",
    "compute_agent_spike_windows",
    "compute_fleet_mtd_spend",
    "core_targets_from_rows",
    "default_price_provider",
    "discover_core_targets",
    "encode_vertex_labels_header",
    "extract_cost_source",
    "extract_model_location",
    "fetch_vertex_skus",
    "find_unparsed_token_skus",
    "format_assumptions",
    "format_unpriced_models_caveat",
    "load_customer_overrides",
    "match_model_keys",
    "normalize_model_name",
    "normalize_usage",
    "overrides_path",
    "parse_iso_date",
    "parse_iso_datetime",
    "parse_override_document",
    "parse_sku",
    "price_of",
    "price_usage",
    "prices_digest",
    "prices_for_context",
    "pricing_metadata",
    "reconcile_spend",
    "reprice_atif_estimates",
    "reprice_eval_bundle",
    "resolve_billing_export_table",
    "resolve_price",
    "sanitize_billing_label",
    "summarize_pricing",
    "write_snapshot",
]


def _reset_process_state() -> None:
    """Clear in-process caches and failure flags (for test isolation)."""
    STATE.reset()


def __getattr__(name: str) -> Any:
    if name == "DIGEST":
        return prices_digest()
    if name in _SPEND_EXPORTS:
        from . import _spend

        value = getattr(_spend, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
