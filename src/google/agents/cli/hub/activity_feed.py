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

"""The hub's side of the local activity feed (#915).

Tails `activity.jsonl` (the CLI appends; the hub only reads), keeps the last 500
records with their byte offsets, and serves them as one SSE stream (L2) with
focus and ended events. Polls every 250 ms: no inotify, so it works the same on
every OS.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from google.agents.cli._activity import ACTIVITY_FILE, MAX_JOB_ID_CHARS
from google.agents.cli._local_repos import add_recent_repo, prune_recent_repos
from google.agents.cli.hub.cache import ACTIVITY_AFFECT_DOMAINS
from google.agents.cli.hub.instance import IdleTimer, hub_dir

logger = logging.getLogger(__name__)

BUFFER_LINES = 500
POLL_SECONDS = 0.25
HEARTBEAT_SECONDS = 15.0
ENDED_CHECK_SECONDS = 3.0
PRUNE_SECONDS = 24 * 60 * 60
RECENT_MAX_AGE = timedelta(days=30)
_READ_CHUNK = 64 << 10  # also the longest line kept: a longer one is dropped
_LOAD_MAX_BYTES = 4 << 20
_FOCUS_KEYS = ("repo", "agent", "command_path")

_START_STR = (
    "command", "command_path", "repo", "cwd", "agent", "extension", "caller",
    "agents_cli_version",
)  # fmt: skip
_START_NULLABLE = {"command_path", "repo", "cwd", "agent", "extension"}
_START_KEYS = {"type", "invocation_id", "ts", "pid", *_START_STR}
_START_OPTIONAL_KEYS = {"job_id"}
_END_KEYS = {"type", "invocation_id", "ts", "exit_code", "error_class", "duration_ms"}
_END_OPTIONAL_KEYS = {"affects"}
_AFFECT_DOMAINS = frozenset(ACTIVITY_AFFECT_DOMAINS)


@dataclass(frozen=True)
class EndedCommand:
    """Metadata from a command's `start` record delivered to `on_command_end`."""

    command_path: str | None
    caller: str | None
    agent: str | None
    job_id: str | None = None


def activity_path() -> Path:
    return hub_dir() / ACTIVITY_FILE


def _is_int(v: object) -> bool:
    # JSON Schema's integer: `1.0` counts, a bool does not.
    return (isinstance(v, int) and not isinstance(v, bool)) or (
        isinstance(v, float) and v.is_integer()
    )


def valid_record(line: bytes) -> dict[str, Any] | None:
    """The record when `line` is a `cli-activity/v1` object, else None (never trusted).

    Mirrors `contracts/proposed-cli/cli-activity-v1.schema.json` (a test compares
    the two); `format: date-time` is an annotation there, so `ts` is any string.
    """
    try:
        r = json.loads(line)
    except ValueError:
        return None
    if not isinstance(r, dict):
        return None
    if not isinstance(r.get("invocation_id"), str) or not r["invocation_id"]:
        return None
    if not isinstance(r.get("ts"), str):
        return None
    if r.get("type") == "start":
        keys = set(r)
        if not (_START_KEYS <= keys <= (_START_KEYS | _START_OPTIONAL_KEYS)):
            return None
        if not _is_int(r["pid"]) or r["pid"] < 1:
            return None
        for key in _START_STR:
            value = r[key]
            if value is None:
                if key not in _START_NULLABLE:
                    return None
            elif not isinstance(value, str):
                return None
            elif not value and key in ("caller", "agents_cli_version", "command_path"):
                return None
        if "job_id" in r:
            job_id = r["job_id"]
            if not isinstance(job_id, str) or not (1 <= len(job_id) <= MAX_JOB_ID_CHARS):
                return None
        return r if len(r["command"]) <= 1024 else None
    if r.get("type") == "end":
        keys = set(r)
        if not (_END_KEYS <= keys <= (_END_KEYS | _END_OPTIONAL_KEYS)):
            return None
        if not (_is_int(r["exit_code"]) and _is_int(r["duration_ms"])):
            return None
        if r["duration_ms"] < 0:
            return None
        if r["error_class"] is not None and not isinstance(r["error_class"], str):
            return None
        if "affects" in r:
            affects = r["affects"]
            if not isinstance(affects, list) or not all(
                isinstance(a, str) and a in _AFFECT_DOMAINS for a in affects
            ):
                return None
        return r
    return None


def _parse_ts(ts: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _pid_alive(pid: int, started: datetime | None = None) -> bool:
    """Whether the CLI that wrote a record at `started` still runs.

    A process that began after the record is a reused pid, so the CLI is gone.
    """
    import psutil  # os.kill(pid, 0) is unsafe on Windows

    try:
        born = psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return False
    except psutil.Error:
        return True
    return started is None or born <= started.timestamp() + 2


def prune_recent(now: datetime | None = None) -> None:
    """Drop `recent.json` entries whose folder is gone, in a temp dir, or over 30 days old."""
    prune_recent_repos(RECENT_MAX_AGE, now=now)


def _sse(event: str, data: object, event_id: int | None) -> bytes:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


class ActivityFeed:
    """Ring buffer of the last 500 records, kept current by a polling thread."""

    def __init__(
        self,
        path: Path,
        idle: IdleTimer,
        *,
        poll: float = POLL_SECONDS,
        heartbeat: float = HEARTBEAT_SECONDS,
        ended_check: float = ENDED_CHECK_SECONDS,
        pid_alive: Callable[[int, datetime | None], bool] = _pid_alive,
        learn_repo: Callable[[Path, str | None], None] = add_recent_repo,
        on_command_end: Callable[[EndedCommand], None] | None = None,
        affects_for_command: Callable[[str | None], Sequence[str]] | None = None,
    ) -> None:
        self._path = path
        self._idle = idle
        self._poll = poll
        self._heartbeat = heartbeat
        self._ended_check = ended_check
        self._pid_alive = pid_alive
        self._learn_repo = learn_repo
        self._on_command_end = on_command_end
        self._affects_for_command = affects_for_command
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._records: deque[tuple[int, dict[str, Any]]] = deque(maxlen=BUFFER_LINES)
        # (seq, event, id, data) for live events only; replay is built from the buffer.
        self._log: deque[tuple[int, str, int | None, dict[str, Any]]] = deque(
            maxlen=4 * BUFFER_LINES
        )
        self._seq = 0
        # Bumped when the file's offsets restart: an open stream then resends the buffer.
        self._epoch = 0
        self._focus: tuple[int, dict[str, Any]] | None = None
        # invocation_id -> (pid, start time): starts with no end yet
        self._open: dict[str, tuple[int, datetime | None]] = {}
        # invocation_id -> start metadata for invalidating caches on end
        self._open_meta: dict[str, EndedCommand] = {}
        self._ended: dict[str, None] = {}
        self._pos = 0
        self._inode: int | None = None
        self._skipping = False  # inside a line longer than a read chunk

    def start(self) -> None:
        self._load()
        self._check_ended()
        prune_recent()  # also when there is no file to load
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="activity-feed"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _replay(self, offset: int) -> tuple[list[bytes], int, int, int]:
        """(messages, cursor, epoch, last record offset sent): the buffer after `offset`.

        Caller holds the lock. An offset that is not a buffered record's end
        (older than the buffer, from another file, or junk) replays it all.
        """
        ends = {o for o, _ in self._records}
        if offset and offset not in ends:
            offset = 0
        messages = [_sse("activity", r, o) for o, r in self._records if o > offset]
        # The baseline a tab never jumps on; no `id:`, so a reconnect never rewinds.
        focus = self._focus[1] if self._focus else dict.fromkeys(_FOCUS_KEYS)
        messages.append(_sse("focus", {**focus, "current": True}, None))
        messages += [_sse("ended", {"invocation_id": i}, None) for i in self._ended]
        sent = self._records[-1][0] if self._records else 0
        return messages, self._seq, self._epoch, max(sent, offset)

    def stream(self, offset: int) -> Iterator[bytes]:
        """SSE bytes: the buffer after `offset`, the current focus, pending ends, then live events."""
        self._idle.stream_opened()
        try:
            with self._cond:
                messages, cursor, epoch, sent = self._replay(offset)
            yield from messages
            while not self._stop.is_set():
                with self._cond:
                    if self._seq == cursor and self._epoch == epoch:
                        self._cond.wait(self._heartbeat)
                    # Offsets restarted, or the log dropped events this stream had not read:
                    # resend from the buffer rather than skip them silently.
                    lost = self._log and self._log[0][0] > cursor + 1
                    if self._epoch != epoch or lost:
                        resync = 0 if self._epoch != epoch else sent
                        messages, cursor, epoch, sent = self._replay(resync)
                        fresh = []
                    else:
                        messages = []
                        fresh = [e for e in self._log if e[0] > cursor]
                        cursor = self._seq
                yield from messages
                if not (fresh or messages):
                    yield b": keepalive\n\n"
                for _, event, event_id, data in fresh:
                    if event == "activity" and event_id is not None:
                        sent = event_id
                    yield _sse(event, data, event_id)
        finally:
            self._idle.stream_closed()

    def _run(self) -> None:
        next_ended = time.monotonic() + self._ended_check
        next_prune = time.monotonic() + PRUNE_SECONDS
        while not self._stop.wait(self._poll):
            try:
                self._follow()
                now = time.monotonic()
                if now >= next_ended:
                    next_ended = now + self._ended_check
                    self._check_ended()
                if now >= next_prune:
                    next_prune = now + PRUNE_SECONDS
                    prune_recent()
            except Exception:
                logger.exception("Activity feed poll failed")

    def _load(self) -> None:
        """Fill the buffer from the file's last 500 lines."""
        with self._cond:
            self._records.clear()
            self._open.clear()
            self._open_meta.clear()
            self._ended.clear()
            self._focus = None
            self._pos = 0
            self._inode = None
            self._skipping = False
        try:
            with self._path.open("rb") as f:
                size = os.fstat(f.fileno()).st_size
                inode = os.fstat(f.fileno()).st_ino
                start, data = size, b""
                while (
                    start > 0
                    and data.count(b"\n") <= BUFFER_LINES
                    and len(data) < _LOAD_MAX_BYTES
                ):
                    step = min(start, 64 * 1024)
                    start -= step
                    f.seek(start)
                    data = f.read(step) + data
        except OSError:
            return
        if start > 0:  # the first line is cut: drop it
            cut = data.find(b"\n") + 1
            start, data = start + cut, data[cut:]
        lines = data.split(b"\n")
        lines.pop()  # the unfinished tail (or empty): the follower reads it once whole
        self._inode = inode
        self._pos = start + sum(len(x) + 1 for x in lines)
        keep = lines[-BUFFER_LINES:]
        learned, _ = self._ingest(
            keep, self._pos - sum(len(x) + 1 for x in keep), live=False
        )
        latest = dict(learned)  # one entry per repo, newest wins
        for repo, seen in latest.items():
            self._learn_repo(repo, seen)
        prune_recent()  # history older than 30 days must not linger in recent.json

    def _follow(self) -> None:
        try:
            st = self._path.stat()
        except OSError:
            if self._inode is not None:
                self._reset()
            return
        if (
            self._inode is not None and st.st_ino != self._inode
        ) or st.st_size < self._pos:
            self._reset()
            return
        self._inode = st.st_ino
        while self._pos < st.st_size:
            with self._path.open("rb") as f:
                f.seek(self._pos)
                data = f.read(_READ_CHUNK)
            if not data:  # the file shrank while skipping: the next poll resets
                return
            end = data.find(b"\n")
            if self._skipping:  # the rest of a line already dropped
                self._pos += end + 1 if end >= 0 else len(data)
                self._skipping = end < 0
                continue
            end = data.rfind(b"\n")
            if end < 0:
                if (
                    len(data) == _READ_CHUNK
                ):  # no newline in a whole chunk: drop that line
                    self._pos += len(data)
                    self._skipping = True
                    continue
                return  # an unfinished line: wait for its newline
            start = self._pos
            self._pos += end + 1
            learned, ended = self._ingest(
                data[:end].split(b"\n"), start, live=True, notify=False
            )
            self._finish_ingest(learned, ended)
            with self._cond:
                self._cond.notify_all()

    def _reset(self) -> None:
        """The file shrank, was replaced or vanished: its offsets mean something else now."""
        self._load()
        # After the load, so a stream that resyncs sees the new buffer whole.
        with self._cond:
            self._epoch += 1
            self._cond.notify_all()

    def emit_invalidated(
        self,
        affects: Sequence[str],
        *,
        agents: Sequence[str] = (),
    ) -> None:
        """Broadcast a live `invalidated` SSE event after the hub cache has been cleared."""
        domains = [a for a in affects if a in _AFFECT_DOMAINS]
        if not domains:
            return
        payload: dict[str, Any] = {"affects": domains}
        names = [a for a in agents if isinstance(a, str) and a]
        if names:
            payload["agents"] = names
        with self._cond:
            self._emit("invalidated", None, payload, live=True)
            self._cond.notify_all()

    def _finish_ingest(
        self,
        learned: list[tuple[Path, str | None]],
        ended: Sequence[EndedCommand] = (),
    ) -> None:
        for repo, seen in learned:
            self._learn_repo(repo, seen)
        if self._on_command_end is not None:
            for command in ended:
                try:
                    self._on_command_end(command)
                except Exception:
                    logger.exception("Activity command-end hook failed")

    def _ingest(
        self, lines: list[bytes], offset: int, *, live: bool, notify: bool = True
    ) -> tuple[list[tuple[Path, str | None]], list[EndedCommand]]:
        """Add records; returns (learned repos, ended commands)."""
        learned: list[tuple[Path, str | None]] = []
        ended: list[EndedCommand] = []
        with self._cond:
            for line in lines:
                offset += len(line) + 1
                record = valid_record(line) if len(line) < _READ_CHUNK else None
                if record is None:
                    continue
                inv = record["invocation_id"]
                if len(self._records) == BUFFER_LINES:
                    gone = self._records[0][1]["invocation_id"]
                    self._open.pop(gone, None)
                    self._open_meta.pop(gone, None)
                    self._ended.pop(gone, None)
                if record["type"] == "end":
                    self._open.pop(inv, None)
                    meta = self._open_meta.pop(inv, None)
                    self._ended.pop(inv, None)
                    if meta is not None:
                        if self._affects_for_command is not None:
                            affects = [
                                a
                                for a in self._affects_for_command(meta.command_path)
                                if a in _AFFECT_DOMAINS
                            ]
                            if affects:
                                record = {**record, "affects": affects}
                        if live:
                            ended.append(meta)
                    self._records.append((offset, record))
                    self._emit("activity", offset, record, live)
                    continue
                self._records.append((offset, record))
                self._emit("activity", offset, record, live)
                started = _parse_ts(record["ts"])
                self._open[inv] = (int(record["pid"]), started)
                self._open_meta[inv] = EndedCommand(
                    command_path=record.get("command_path"),
                    caller=record.get("caller"),
                    agent=record.get("agent"),
                    job_id=record.get("job_id"),
                )
                repo = record["repo"]
                if not (record["agent"] and repo and Path(repo).is_absolute()):
                    continue
                learned.append((Path(repo), record["ts"] if started else None))
                if record["caller"] != "acc" and (
                    self._focus is None or self._focus[1]["repo"] != repo
                ):
                    focus = {
                        "repo": repo,
                        "agent": record["agent"],
                        "command_path": record["command_path"],
                    }
                    self._focus = (offset, focus)
                    self._emit("focus", offset, focus, live)
            if notify:
                self._cond.notify_all()
        return learned, ended

    def _emit(
        self, event: str, event_id: int | None, data: dict[str, Any], live: bool
    ) -> None:
        if not live:
            return
        self._seq += 1
        self._log.append((self._seq, event, event_id, data))
        if event == "activity":
            self._idle.activity()

    def _check_ended(self) -> None:
        with self._cond:
            pending = list(self._open.items())
        # psutil outside the lock: a slow lookup must not stall streams or the poll.
        dead = [
            inv for inv, (pid, started) in pending if not self._pid_alive(pid, started)
        ]
        with self._cond:
            for inv in dead:
                if self._open.pop(inv, None) is None:  # an end record came meanwhile
                    continue
                self._ended[inv] = None
                self._emit("ended", None, {"invocation_id": inv}, True)
            if dead:
                self._cond.notify_all()
