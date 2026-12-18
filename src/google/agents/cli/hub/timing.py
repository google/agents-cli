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

"""Where the time of one `/api/v1` request went: the `Server-Timing` header.

The hub opens a `RequestTiming` per request. The read cache adds `cache`, the
`agents-cli` child adds `cli` and `core`, and each hook run adds a `hook` entry.
A child cannot reach the hub's memory, so the hub names a file in
`ACC_TIMING_FILE` and the child appends lines to it. A hook may report its own
numbers the same way through `ACC_HOOK_TIMING_FILE`. Timing is advisory: every
failure here is swallowed and never changes a response.

A timing line is `name<TAB>desc<TAB>dur_ms<TAB>start_epoch` (`start_epoch` 0 when
not an interval). Hook lines are `name dur_ms`.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from google.agents.cli.extension._hook_dispatch import (
    TIMING_FILE_ENV as TIMING_FILE_ENV,
)
from google.agents.cli.extension._hook_dispatch import (
    register_timing_hooks,
)

logger = logging.getLogger(__name__)

# Child to hook: the file the hook may append `name dur_ms` lines to.
HOOK_TIMING_FILE_ENV = "ACC_HOOK_TIMING_FILE"

_NAME = re.compile(r"[a-z0-9_-]{1,32}")
_DESC = re.compile(r"[A-Za-z0-9_. -]{0,64}")
# Entries a hook may report, and lines read from any timing file.
MAX_HOOK_ENTRIES = 20
_MAX_LINES = 200
_MAX_FILE_BYTES = 64 * 1024
# Largest value one entry may carry (about 2.8 hours in ms): sums stay finite and JSON-safe.
MAX_MS = 1e7
# Names core sets itself; a hook or child file cannot report them.
_RESERVED = frozenset({"cli", "core", "hook", "total", "cache"})
# Distinct entries in one header.
_MAX_HEADER_ENTRIES = 30


@dataclass(frozen=True)
class Entry:
    name: str
    desc: str
    dur_ms: float
    # Wall-clock start of an interval entry (a hook run); 0 for a plain number.
    start: float = 0.0


def sanitize_lines(text: str, limit: int = MAX_HOOK_ENTRIES) -> list[tuple[str, float]]:
    """`(name, dur_ms)` from a hook's `name dur_ms` lines; anything else is ignored."""
    found: list[tuple[str, float]] = []
    for line in text.splitlines()[:_MAX_LINES]:
        parts = line.split()
        if len(parts) != 2 or not _NAME.fullmatch(parts[0]) or parts[0] in _RESERVED:
            continue
        try:
            value = float(parts[1])
        except ValueError:
            continue
        if not math.isfinite(value) or value < 0:
            continue
        found.append((parts[0], min(value, MAX_MS)))
        if len(found) == limit:
            break
    return found


def _clean_desc(text: str) -> str:
    text = " ".join(text.split())[:64]
    return text if _DESC.fullmatch(text) else re.sub(r"[^A-Za-z0-9_. -]", "", text)


class RequestTiming:
    """The entries one request collects; safe to add to from several threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[Entry] = []
        self._started = time.monotonic()
        self.cache = ""

    def add(self, name: str, desc: str, dur_ms: float, start: float = 0.0) -> None:
        if not _NAME.fullmatch(name) or not math.isfinite(dur_ms) or dur_ms < 0:
            return
        with self._lock:
            if len(self._entries) < _MAX_LINES:
                self._entries.append(Entry(name, _clean_desc(desc), dur_ms, start))

    def note_cache(self, state: str, dur_ms: float) -> None:
        """How the read cache answered: hit, miss, stale or joined (the last one noted wins)."""
        self.cache = state
        self.add("cache", state, dur_ms)

    def add_child(self, wall_ms: float, started: float, lines: str) -> None:
        """One `agents-cli` child: its wall time, and what it wrote to its timing file."""
        self.add("cli", "", wall_ms, started)
        hooks = []
        for entry in parse_child_lines(lines):
            self.add(entry.name, entry.desc, entry.dur_ms, entry.start)
            if entry.name == "hook" and entry.start:
                hooks.append((entry.start, entry.start + entry.dur_ms / 1000))
        end = started + wall_ms / 1000
        self.add("core", "", max(wall_ms - _union_ms(hooks, started, end), 0.0))

    def entries(self) -> list[Entry]:
        with self._lock:
            return list(self._entries)

    def total_ms(self) -> float:
        return (time.monotonic() - self._started) * 1000

    def summary(self) -> list[Entry]:
        """The entries summed by name and desc, in first-seen order, at most `_MAX_HEADER_ENTRIES`."""
        sums: dict[tuple[str, str], float] = {}
        for e in self.entries():
            key = (e.name, e.desc)
            if key in sums or len(sums) < _MAX_HEADER_ENTRIES:
                sums[key] = sums.get(key, 0.0) + e.dur_ms
        return [Entry(n, d, v) for (n, d), v in sums.items()]

    def header(self) -> str:
        """The `Server-Timing` value, or "" when it cannot be built."""
        try:
            parts = [f"total;dur={self.total_ms():.1f}"]
            for e in self.summary():
                desc = f';desc="{e.desc}"' if e.desc else ""
                parts.append(f"{e.name}{desc};dur={e.dur_ms:.1f}")
            return ", ".join(parts)
        except Exception:
            return ""

    def log_fields(self, route: str, status: int) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "route": route,
            "status": status,
            "total_ms": round(self.total_ms(), 1),
            "cache": self.cache,
        }
        extra = []
        for e in self.summary():
            if e.name in ("cli", "core") and not e.desc:
                fields[f"{e.name}_ms"] = round(e.dur_ms, 1)
            elif e.name != "cache":
                extra.append({"name": e.name, "desc": e.desc, "ms": round(e.dur_ms, 1)})
        if extra:
            fields["hooks"] = extra
        return fields

    def log_line(self, route: str, status: int) -> str:
        return "api_timing " + json.dumps(self.log_fields(route, status), sort_keys=True)


def _union_ms(intervals: list[tuple[float, float]], lo: float, hi: float) -> float:
    """Milliseconds covered by `intervals`, clipped to `[lo, hi]`; parallel hooks count once."""
    covered = 0.0
    edge = lo
    for start, end in sorted(intervals):
        start, end = max(start, edge, lo), min(end, hi)
        if end > start:
            covered += end - start
            edge = end
    return covered * 1000


def parse_child_lines(text: str) -> list[Entry]:
    """Entries from a child's timing file; a malformed line is skipped."""
    found: list[Entry] = []
    for line in text.splitlines()[:_MAX_LINES]:
        parts = line.split("\t")
        if len(parts) != 4 or not _NAME.fullmatch(parts[0]):
            continue
        try:
            dur, start = float(parts[2]), float(parts[3])
        except ValueError:
            continue
        if not (math.isfinite(dur) and math.isfinite(start)) or dur < 0 or start < 0:
            continue
        found.append(Entry(parts[0], _clean_desc(parts[1]), min(dur, MAX_MS), start))
    return found


_current: contextvars.ContextVar[RequestTiming | None] = contextvars.ContextVar(
    "request_timing", default=None
)


def current() -> RequestTiming | None:
    return _current.get()


@contextlib.contextmanager
def collecting() -> Iterator[RequestTiming]:
    timing = RequestTiming()
    reset = _current.set(timing)
    try:
        yield timing
    finally:
        _current.reset(reset)


def stop_collecting() -> None:
    """Leave the request's timing, for work that outlives it (a background refresh)."""
    _current.set(None)


@contextlib.contextmanager
def child_timing_file() -> Iterator[tuple[dict[str, str], Any]]:
    """Env that names a fresh timing file for a child, and a `read()` for what it wrote.

    The env is empty and `read()` returns "" when no request is timed or the
    file cannot be made.
    """
    if current() is None:
        yield {}, lambda: ""
        return
    with _temp_file(TIMING_FILE_ENV) as (env, read):
        yield env, read


@contextlib.contextmanager
def hook_timing_file() -> Iterator[tuple[dict[str, str], Any]]:
    """Env that names a fresh file for one hook run, and a `read()` for what it wrote.

    Empty when nobody would read it: no request is timed here and no hub file
    was named for this process.
    """
    if current() is None and not os.environ.get(TIMING_FILE_ENV):
        yield {}, lambda: ""
        return
    with _temp_file(HOOK_TIMING_FILE_ENV) as (env, read):
        yield env, read


@contextlib.contextmanager
def _temp_file(variable: str) -> Iterator[tuple[dict[str, str], Any]]:
    path = None
    try:
        fd, path = tempfile.mkstemp(prefix="acc-timing-")
        os.close(fd)
    except OSError:
        path = None

    def read() -> str:
        if path is None:
            return ""
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.read(_MAX_FILE_BYTES)
        except OSError:
            return ""

    try:
        yield ({variable: path} if path else {}), read
    finally:
        if path is not None:
            with contextlib.suppress(OSError):
                os.unlink(path)


def record_entry(name: str, desc: str, dur_ms: float) -> None:
    """Record one timing entry in process or to `ACC_TIMING_FILE`. Never raises."""
    try:
        if not _NAME.fullmatch(name) or not math.isfinite(dur_ms) or dur_ms < 0:
            return
        value = min(dur_ms, MAX_MS)
        timing = current()
        if timing is not None:
            timing.add(name, desc, value)
            return
        path = os.environ.get(TIMING_FILE_ENV)
        if not path:
            return
        line = f"{name}\t{_clean_desc(desc)}\t{value:.3f}\t0.000000\n"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        logger.debug("Could not record timing entry", exc_info=True)


def record_hook(
    desc: str,
    started: float,
    wall_ms: float,
    hook_lines: str,
) -> None:
    """Record one hook run: its wall time, and the entries it reported itself.

    In the hub process this goes to the request's timing; in a child, to the file
    the hub named in `ACC_TIMING_FILE`. Never raises.
    """
    try:
        reported = [("hook", wall_ms, started)] + [
            (name, value, 0.0) for name, value in sanitize_lines(hook_lines)
        ]
        timing = current()
        if timing is not None:
            for name, value, start in reported:
                timing.add(name, desc, value, start)
            return
        path = os.environ.get(TIMING_FILE_ENV)
        if not path:
            return
        text = "".join(
            f"{name}\t{_clean_desc(desc)}\t{value:.3f}\t{start:.6f}\n"
            for name, value, start in reported
        )
        # No O_CREAT: if the hub has already removed the file, drop the lines.
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        logger.debug("Could not record hook timing", exc_info=True)


register_timing_hooks(hook_timing_file, record_hook, TIMING_FILE_ENV)
