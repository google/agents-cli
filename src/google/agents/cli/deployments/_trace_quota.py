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

"""A per-project ListTraces budget shared by every CLI process on one machine (#830).

Cloud Trace allows 300 read units a minute per project and a list costs 25, so
12 lists a minute. The hub and standalone CLI commands share one per-project
file, under a lock, in the user's cache folder, so a 429 (`mark_full`) backs
off every reader on the machine together. Hub callers (`AGENTS_CLI_HUB_PROCESS=1`,
inherited by hub-spawned CLI children) may use up to 11 interactive / 6
background calls a minute; standalone CLI callers use lower caps (7 interactive
/ 3 background) so a CLI read leaves headroom for the hub instead of starving it.
`AGENTS_CLI_TRACE_QUOTA_DIR` moves the folder.
Quota: https://cloud.google.com/trace/docs/quotas
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from google.agents.cli.extension._paths import user_cache_root

if sys.platform != "win32":  # Windows has no flock: the budget is best effort there.
    import fcntl

WINDOW_SECONDS = 60.0
INTERACTIVE_CALLS = 11
BACKGROUND_CALLS = 6
# Standalone CLI caps in the same shared file: leave slots reserved for the hub.
CLI_INTERACTIVE_CALLS = 7
CLI_BACKGROUND_CALLS = 3
# A full window: 300 units / 25 per list.
_FULL = 12
HUB_PROCESS_ENV = "AGENTS_CLI_HUB_PROCESS"
_IN_HUB: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_trace_quota_in_hub", default=False
)

_now = time.time
_sleep = time.sleep


def _path(project: str) -> Path:
    base = os.environ.get("AGENTS_CLI_TRACE_QUOTA_DIR")
    root = Path(base) if base else user_cache_root() / "cloud_trace_quota"
    return root / hashlib.sha256(project.encode()).hexdigest()[:16]


@contextlib.contextmanager
def hub_caller() -> Iterator[None]:
    """Mark an in-process hub read (and any copied worker contexts) as a hub caller without mutating os.environ."""
    token = _IN_HUB.set(True)
    try:
        yield
    finally:
        _IN_HUB.reset(token)


def is_hub_caller() -> bool:
    """True when running an in-process hub read or a hub-spawned CLI child."""
    return _IN_HUB.get() or os.environ.get(HUB_PROCESS_ENV) == "1"


def limit_for(*, background: bool, hub: bool | None = None) -> int:
    """Per-minute ListTraces cap for this caller (hub gets the full cap; standalone CLI reserves headroom)."""
    use_hub = is_hub_caller() if hub is None else hub
    if background:
        return BACKGROUND_CALLS if use_hub else CLI_BACKGROUND_CALLS
    return INTERACTIVE_CALLS if use_hub else CLI_INTERACTIVE_CALLS


@contextlib.contextmanager
def _window(project: str) -> Iterator[list[float]]:
    """The calls of the last minute; whatever the caller leaves in the list is saved."""
    path = _path(project)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+", errors="replace") as fh:
        if sys.platform != "win32":
            fcntl.flock(fh, fcntl.LOCK_EX)
        now = _now()
        # A stamp from the future (the clock stepped back) or a garbled one does not hold a slot.
        stamps = [
            t
            for t in (_float(s) for s in fh.read().split())
            if now - WINDOW_SECONDS < t <= now
        ]
        yield stamps
        fh.seek(0)
        fh.truncate()
        fh.write("\n".join(repr(t) for t in stamps))


def _float(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        return 0.0


def take(
    project: str, *, background: bool, wait: float = 0, hub: bool | None = None
) -> bool:
    """Spend one ListTraces call, waiting up to `wait` seconds for a slot; False if none."""
    limit = limit_for(background=background, hub=hub)
    deadline = _now() + wait
    while True:
        try:
            with _window(project) as stamps:
                if len(stamps) < limit:
                    stamps.append(_now())
                    return True
                stamps.sort()
                # The slot that frees first is the oldest call beyond the limit.
                free_at = stamps[len(stamps) - limit] + WINDOW_SECONDS
        except (OSError, ValueError):
            # No usable budget file (read-only home): reads go ahead, as they did before the budget.
            return True
        if free_at > deadline:
            return False
        _sleep(max(free_at - _now(), 0.05))


def mark_full(project: str) -> None:
    """Cloud Trace said 429: every reader on this machine backs off for the minute."""
    try:
        with _window(project) as stamps:
            stamps.extend([_now()] * _FULL)
    except (OSError, ValueError):
        pass
