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

"""How long the hub keeps each kind of read: one table for every cached route.

A route names the class of data it reads instead of its own numbers. `HubCache`
keeps a result fresh for `ttl_seconds` from the start of its run; a class with
`stale_seconds` then serves the kept result that much longer while a background
run, as the same person, replaces it. Every class still honors `?refresh=1`, and
a job ending or an action running still drops the reads it changes.

| Class | For | Fresh | Then stale |
|---|---|---|---|
| `STATIC` | what changes only with the installed CLI or SDK (`info`, eval metrics) | a day | never |
| `CATALOG` | the fleet and what hangs off a row (agents, search, extensions, tabs, panels, bindings, revisions, projects) | 30 s | 10 min |
| `ACTIVITY` | what grows as agents run (eval runs and datasets, traces, metrics) | 10 s | 10 min |
| `LIVE` | what a person watches change (logs, actions, an extension's status, the session) | 5 s | never |

A route may keep a longer fresh time than its class (`ACTIVITY.lasting(60)`); the
stale rule always comes from the class.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from google.agents.cli.extension._spec import ExtensionSpec


@dataclass(frozen=True)
class Freshness:
    """How long a read stays fresh, then how long it may be served stale."""

    name: str
    ttl_seconds: float
    stale_seconds: float = 0

    def lasting(self, ttl_seconds: float) -> Freshness:
        """This class with another fresh time, same stale rule."""
        return replace(self, ttl_seconds=ttl_seconds)


def extension_freshness(
    base: Freshness,
    specs: Sequence[ExtensionSpec],
    extension: str | None,
    hook: str,
) -> Freshness:
    """Apply an installed extension's `acc.cache_max_age.<hook>` override (clamped to 5-300s)."""
    if not extension or base.ttl_seconds <= 0:
        return base
    spec = next((s for s in specs if s.scope == "user" and s.name == extension), None)
    if spec is None:
        spec = next((s for s in specs if s.name == extension), None)
    override = spec.cache_max_age.get(hook) if spec is not None else None
    if override is None:
        return base
    return base.lasting(max(5, min(300, override)))


_MINUTE = 60
STATIC = Freshness("static", 24 * 60 * _MINUTE)
CATALOG = Freshness("catalog", 30, 10 * _MINUTE)
ACTIVITY = Freshness("activity", 10, 10 * _MINUTE)
LIVE = Freshness("live", 5)
# Never kept, such as a local session file that grows with each turn.
UNCACHED = Freshness("uncached", 0)
