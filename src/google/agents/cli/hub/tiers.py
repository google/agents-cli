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

"""Environment tiers: hub helpers over `_environments.py`."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from google.agents.cli._environments import (
    DEV,
    ENV_ALIASES,
    PROD,
    PROMO_RANK,
    SERVING_RANK,
    STAGING,
    EnvSpec,
    declared_tier,
    default_tier,
    env_key,
    env_order,
    parse_order,
    promotion_sort_key,
    row_tier,
    serving_sort_key,
    stage_for_tier,
    tier_for_env,
)
from google.agents.cli._environments import (
    ENV_TIERS as TIERS,
)

if TYPE_CHECKING:
    from google.agents.cli._local_repos import LocalRepo

__all__ = [
    "DEV",
    "ENV_ALIASES",
    "PROD",
    "PROMO_RANK",
    "SERVING_RANK",
    "STAGING",
    "TIERS",
    "EnvSpec",
    "declared_env_specs",
    "declared_tier",
    "default_tier",
    "env_key",
    "env_order",
    "parse_order",
    "promotion_sort_key",
    "row_tier",
    "serving_sort_key",
    "stage_for_tier",
    "tier_for_env",
]


def declared_env_specs(repos: Iterable[LocalRepo]) -> dict[tuple[str, str], EnvSpec]:
    """Each declared environment's tier and manifest position, keyed by agent and env.

    The first repo of an agent that declares an environment wins.
    """
    found: dict[tuple[str, str], EnvSpec] = {}
    for repo in repos:
        for idx, (env, settings) in enumerate(repo.config.environments.items()):
            found.setdefault(
                (repo.agent, env),
                EnvSpec(tier=declared_tier(settings), order=idx),
            )
    return found
