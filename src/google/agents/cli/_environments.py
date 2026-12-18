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

"""Pure environment tier and manifest order rules (zero-dependency leaf).

An environment in `create_params.environments` of `agents-cli-manifest.yaml`
declares its `tier` (`dev`, `staging`, or `prod`). Without a declaration, only
the three default names (`dev`, `staging`, `prod`) imply their own tier
(`tier_guessed: true`); any other name has no tier (`None`) and counts as
non-prod.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

DEV = "dev"
STAGING = "staging"
PROD = "prod"
ENV_TIERS = (DEV, STAGING, PROD)
PROMO_RANK: Mapping[str | None, int] = MappingProxyType(
    {DEV: 0, STAGING: 1, PROD: 2, None: 3}
)
SERVING_RANK: Mapping[str | None, int] = MappingProxyType(
    {PROD: 0, STAGING: 1, DEV: 2, None: 3}
)
ENV_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "development": DEV,
        "stg": STAGING,
        "stage": STAGING,
        "prd": PROD,
        "production": PROD,
    }
)


@dataclass(frozen=True)
class EnvSpec:
    """Declared tier and zero-based manifest position for one environment."""

    tier: str | None = None
    order: int | None = None


def default_tier(env: str) -> str | None:
    """Built-in tier for the three default environment names (`dev`, `staging`, `prod`), else None."""
    lowered = env.lower()
    return lowered if lowered in ENV_TIERS else None


def env_key(env: str) -> str:
    """Canonical comparison/display key for an environment spelling (`prd` -> `prod`, `stg`/`stage` -> `staging`)."""
    lowered = env.strip().lower()
    return ENV_ALIASES.get(lowered, lowered)


def row_tier(row: Mapping[str, Any]) -> str | None:
    """Resolved tier for an `agents-list/v1` row: honors explicit `tier` (including `None`), else default name."""
    if "tier" in row:
        raw = row.get("tier")
        return raw if isinstance(raw, str) and raw in ENV_TIERS else None
    env = row.get("env")
    return default_tier(env) if isinstance(env, str) and env else None


def declared_tier(settings: Mapping[str, Any]) -> str | None:
    """The `tier` an environment's settings declare, or None when absent or not a tier."""
    tier = settings.get("tier")
    return tier if isinstance(tier, str) and tier in ENV_TIERS else None


def tier_for_env(env: str, settings: Mapping[str, Any] | None) -> tuple[str | None, bool]:
    """The environment's tier and whether it fell back to a default name.

    Returns `(tier, False)` when declared, `(tier, True)` for an undeclared
    default name (`dev`, `staging`, `prod`), or `(None, False)` when unset.
    """
    declared = declared_tier(settings) if settings is not None else None
    if declared is not None:
        return declared, False
    inferred = default_tier(env)
    if inferred is not None:
        return inferred, True
    return None, False


def stage_for_tier(tier: str | None) -> str:
    """Deprecated `stage` label derived from a resolved tier (`Dev` when unset)."""
    return tier.capitalize() if tier in ENV_TIERS else "Dev"


def parse_order(value: Any) -> int | None:
    """Non-negative integer environment order from an int or GCS metadata string, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 6:
        return int(value)
    return None


def env_order(env: str, environments: Mapping[str, Any]) -> int | None:
    """Zero-based position of `env` in `environments`, or None when not declared."""
    for idx, name in enumerate(environments):
        if name == env:
            return idx
    return None


def promotion_sort_key(
    env: str, tier: str | None, order: int | None = None
) -> tuple[int, int, str]:
    """Sort key for promotion order: `dev` < `staging` < `prod` < unset, then manifest `order`, then name."""
    return (
        PROMO_RANK.get(tier, 3),
        order
        if isinstance(order, int) and not isinstance(order, bool) and order >= 0
        else 10**9,
        env,
    )


def serving_sort_key(
    env: str, tier: str | None, order: int | None = None
) -> tuple[int, int, str]:
    """Sort key for Production-first order: `prod` < `staging` < `dev` < unset, then manifest `order`, then name."""
    return (
        SERVING_RANK.get(tier, 3),
        order
        if isinstance(order, int) and not isinstance(order, bool) and order >= 0
        else 10**9,
        env,
    )


def environment_tiers_payload() -> dict[str, Any]:
    """Wire `hub-info/v1` `environments` descriptor serialized directly from `_environments.py`."""
    return {
        "tiers": list(ENV_TIERS),
        "promotion_order": [DEV, STAGING, PROD],
        "serving_order": [PROD, STAGING, DEV],
        "aliases": dict(ENV_ALIASES),
    }


def manifest_environments(
    environments: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Ordered `[{name, tier}]` list for a manifest's `create_params.environments`."""
    return [
        {"name": name, "tier": tier_for_env(name, settings)[0]}
        for name, settings in environments.items()
    ]
