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

"""The local hub's instance record and its idle timer (#895).

`instance.json` tells the CLI which hub runs and how to call it. The hub writes
it once it listens and removes it on exit, but only while it is still its own.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click

from google.agents.cli.extension import _paths

INSTANCE_FILE = "instance.json"
IDLE_SECONDS = 8 * 60 * 60


def hub_dir() -> Path:
    """The hub's folder in the cache: its neutral cwd and the home of its files."""
    return _paths.user_cache_root() / "hub"


def instance_path() -> Path:
    return hub_dir() / INSTANCE_FILE


def write_instance(path: Path, *, port: int, version: str) -> None:
    """Write the record atomically (temp file, rename) with mode 0600."""
    record = {
        "pid": os.getpid(),
        "port": port,
        "version": version,
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    staged = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            # The mode of a leftover temp file survives O_CREAT, so set it.
            if os.name != "nt":
                os.fchmod(f.fileno(), 0o600)
            json.dump(record, f)
        os.replace(staged, path)
    except OSError as e:
        staged.unlink(missing_ok=True)
        raise click.ClickException(f"Could not write {path}: {e}") from e


def _read_raw_record(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(record, dict):
            return record
    except (OSError, ValueError):
        pass
    return None


@contextlib.contextmanager
def record_lock(path: Path) -> Iterator[None]:
    """Serialize record claims, spawns, and removals across concurrent local hubs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def claim_instance(
    path: Path,
    *,
    port: int,
    version: str,
    is_live: Callable[[dict[str, Any]], bool],
) -> bool:
    """Write the record if no live hub holds it; return whether this process claimed it."""
    try:
        with record_lock(path):
            existing = _read_raw_record(path)
            if existing is not None and is_live(existing):
                return False
            write_instance(path, port=port, version=version)
            return True
    except OSError as e:
        raise click.ClickException(f"Could not write {path}: {e}") from e


def remove_own_instance(path: Path) -> None:
    """Delete the record only if its pid is this process's: a newer hub's stays."""
    if not path.exists():
        return
    try:
        with record_lock(path):
            record = _read_raw_record(path)
            if record is not None and record.get("pid") == os.getpid():
                path.unlink(missing_ok=True)
    except OSError:
        pass


class IdleTimer:
    """Expires after `seconds` with no activity, no open stream and no running job.

    The hub calls `activity()` for each authenticated request. The activity
    feed (#915) also calls it for each new record, and `stream_opened()` /
    `stream_closed()` around each L2 stream. `busy` says whether a job runs.
    `clock` is injectable so tests need no sleeping.
    """

    def __init__(
        self,
        seconds: float = IDLE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        busy: Callable[[], bool] = lambda: False,
    ) -> None:
        self._seconds = seconds
        self._clock = clock
        self._busy = busy
        self._lock = threading.Lock()
        self._last = clock()
        self._streams = 0

    def activity(self) -> None:
        with self._lock:
            self._last = self._clock()

    def stream_opened(self) -> None:
        with self._lock:
            self._streams += 1

    def stream_closed(self) -> None:
        with self._lock:
            self._streams = max(0, self._streams - 1)
            self._last = self._clock()

    def expired(self) -> bool:
        busy = self._busy()
        with self._lock:
            if busy:
                self._last = self._clock()
                return False
            return self._streams == 0 and self._clock() - self._last >= self._seconds

    def watch(
        self, on_idle: Callable[[], None], interval: float = 60.0
    ) -> threading.Event:
        """Call `on_idle` once when expired; set the returned event to stop watching."""
        stop = threading.Event()

        def run() -> None:
            while not stop.wait(interval):
                if self.expired():
                    on_idle()
                    return

        threading.Thread(target=run, daemon=True).start()
        return stop
