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

"""Usage telemetry for the agents-cli commands Agent Command Center's reads run.

Hub children run with telemetry off (`runner.scoped_env`) and many reads run in
process, so no CLI exit records them. `HubUsage` records them for the hub: the
command path, exit code and duration a CLI run records, tagged `environment/acc`,
sent in batches through `_telemetry.record_batch` so no read starts a worker.
Playground turns, which the runtime proxy serves without a CLI command, get
paths of their own (`ui.playground.run`, `ui.playground.live`).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import click

from google.agents.cli import _telemetry
from google.agents.cli._click import _UNNAMED_EXTENSION, EXTENSION_PATH_SEPARATOR
from google.agents.cli.extension._shared_sets import extension_set

# A batch waits at most this long for more reads before the next read sends it.
FLUSH_SECONDS = 300.0

# Playground turns go to the agent's runtime through the hub's proxy, not through
# a CLI command, so each gets a path of its own: a `/run` or `/run_sse` turn, or a
# `/run_live` session, on the local runtime or a deployed one.
_PLAYGROUND_KINDS = {
    ("POST", "/run"): "run",
    ("POST", "/run_sse"): "run",
    ("GET", "/run_live"): "live",
}

Entry = tuple[str, int, int]


class HubUsage:
    """One signal per command path a browser request reads, sent in batches."""

    def __init__(
        self,
        root: click.Command,
        *,
        user_config_dir: Path | None = None,
        flush_seconds: float = FLUSH_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        send: Callable[[Sequence[Entry]], None] = _telemetry.record_batch,
    ) -> None:
        self._root = root
        self._user_config_dir = user_config_dir
        self._flush_seconds = flush_seconds
        self._clock = clock
        self._send = send
        self._lock = threading.Lock()
        self._pending: list[Entry] = []
        self._last_flush = clock()

    def record(
        self,
        args: Sequence[str],
        exit_code: int,
        duration_ms: int,
        seen: set[str] | None = None,
        *,
        project_dir: Path | None = None,
    ) -> None:
        """Queue `agents-cli <args>`, once per path in `seen` (one request's paths)."""
        if not _telemetry.is_telemetry_enabled():
            return
        path = self._command_path(args, project_dir)
        if path:
            self._queue(path, exit_code, duration_ms, seen)

    def _command_path(self, args: Sequence[str], project_dir: Path | None) -> str | None:
        """Resolve `args` against `self._root` plus active repo/user extensions."""
        path = _telemetry.command_path_of(self._root, args)
        if self._user_config_dir is None and project_dir is None:
            return path
        ext_path = self._extension_command_path(args, project_dir)
        return ext_path if ext_path is not None else path

    def _extension_command_path(
        self, args: Sequence[str], project_dir: Path | None
    ) -> str | None:
        head: list[str] = []
        for token in args:
            if token.startswith("-"):
                break
            head.append(token)
            if len(head) == 2:
                break
        if not head:
            return None
        try:
            commands = extension_set(project_dir, self._user_config_dir).commands
        except Exception:
            # Telemetry must never fail a browser read if a manifest is unreadable.
            return None
        if not commands:
            return None
        candidates = (f"{head[0]}.{head[1]}", head[0]) if len(head) == 2 else (head[0],)
        for dotted in candidates:
            resolved = commands.get(dotted)
            if resolved is None:
                continue
            ext_label = (
                resolved.extension_name if resolved.first_party else _UNNAMED_EXTENSION
            )
            marker = f"{EXTENSION_PATH_SEPARATOR}{ext_label}"
            if resolved.contribution.kind == "override":
                return f"{dotted}{marker}"
            if "." in dotted:
                group = dotted.split(".", 1)[0]
                return f"{group}.{marker}"
            return marker
        return None

    def record_playground(
        self,
        method: str,
        runtime_path: str,
        *,
        deployed: bool,
        exit_code: int,
        duration_ms: int,
    ) -> None:
        """Queue a Playground turn the runtime proxy served; other runtime calls are not."""
        path = runtime_path.split("?", 1)[0].rstrip("/")
        kind = _PLAYGROUND_KINDS.get((method.upper(), path))
        if kind is None or not _telemetry.is_telemetry_enabled():
            return
        where = "deployed." if deployed else ""
        self._queue(f"ui.playground.{where}{kind}", exit_code, duration_ms, None)

    def _queue(
        self, path: str, exit_code: int, duration_ms: int, seen: set[str] | None
    ) -> None:
        with self._lock:
            if seen is not None:
                if path in seen:
                    return
                seen.add(path)
            self._pending.append((path, exit_code, duration_ms))
            due = (
                len(self._pending) >= _telemetry.MAX_BATCH
                or self._clock() - self._last_flush >= self._flush_seconds
            )
            batch = self._take() if due else []
        if batch:
            self._send(batch)

    def flush(self) -> None:
        """Send what is queued; the hub calls this as it closes."""
        with self._lock:
            batch = self._take()
        if batch:
            self._send(batch)

    def _take(self) -> list[Entry]:
        batch, self._pending = self._pending, []
        self._last_flush = self._clock()
        return batch
