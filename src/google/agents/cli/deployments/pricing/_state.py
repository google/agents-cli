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

"""Process-local cache and deduplicated warning state for pricing modules."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any


@dataclass
class PricingState:
    """Thread-safe container for process-scoped pricing caches and failure flags."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    fetch_lock: threading.Lock = field(default_factory=threading.Lock)
    warned_keys: set[str] = field(default_factory=set)
    fetch_failed_in_process: bool = False
    gcs_synced_days: set[tuple[str, str]] = field(default_factory=set)
    snapshot_cache: dict[str, tuple[int, int, dict[str, Any]]] = field(
        default_factory=dict
    )
    # (dir_path) -> (dir_mtime_ns, sorted_snapshots, days_set)
    dir_snapshot_cache: dict[str, tuple[int, list[dict[str, Any]], frozenset[str]]] = (
        field(default_factory=dict)
    )
    # Fast memo for default `resolve_price()` keyed by (model, day, cache_dir, override_key, today, context_key)
    # -> (monotonic_expires_at, price_or_none).
    price_fast_cache: dict[tuple[str, str, str, str, str, str], tuple[float, Any]] = (
        field(default_factory=dict)
    )
    memory_snapshots: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    override_cache: dict[str, tuple[int, int, Any]] = field(default_factory=dict)

    def warn_once(
        self,
        log: logging.Logger,
        key: str,
        message: str,
        *args: object,
    ) -> None:
        with self.lock:
            if key in self.warned_keys:
                return
            self.warned_keys.add(key)
        log.warning(message, *args)

    def reset(self) -> None:
        """Clear in-process caches and failure flags (for test isolation)."""
        with self.lock:
            self.warned_keys.clear()
            self.fetch_failed_in_process = False
            self.gcs_synced_days.clear()
            self.snapshot_cache.clear()
            self.dir_snapshot_cache.clear()
            self.price_fast_cache.clear()
            self.memory_snapshots.clear()
            self.override_cache.clear()


STATE = PricingState()
