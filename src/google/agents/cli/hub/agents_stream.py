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

"""`hub agents list --events jsonl`: a `rows` line per source as it finishes, then the result.

Each `rows` line carries every row known so far, merged by `merge_rows` as the
final list is, so a reader replaces its rows with each line's and never merges
(`contracts/proposed-cli/agents-list-events-v1.schema.json`).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import fields
from typing import Any

from google.agents.cli.hub.fleet import RemoteData, merge_rows, sort_rows
from google.agents.cli.hub.tiers import EnvSpec

ROWS = "rows"
RESULT = "result"
ERROR = "error"


class AgentsStream:
    """Writes the event lines of one listing; sources may report from any thread."""

    def __init__(self, write: Callable[[str], None]) -> None:
        self._write = write
        self._lock = threading.Lock()
        self._local: list[dict[str, Any]] = []
        self._local_records: list[dict[str, Any]] = []
        self._env_specs: dict[tuple[str, str], EnvSpec] = {}
        self._data = RemoteData()

    def set_manifest_envs(
        self,
        env_specs: Mapping[tuple[str, str], EnvSpec],
    ) -> None:
        """Declared manifest tiers and environment order, applied to every streamed line."""
        with self._lock:
            self._env_specs = dict(env_specs)

    def local(
        self,
        rows: Sequence[dict[str, Any]],
        notes: Sequence[str],
        local_record_rows: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        """The local repos' rows (and local registry records), before any remote source."""
        with self._lock:
            self._local = [dict(r) for r in rows]
            self._local_records = [dict(r) for r in local_record_rows]
            self._send("local", "ok", notes)

    def partial(
        self, source: str, status: str, data: RemoteData, notes: Sequence[str]
    ) -> None:
        """What one remote source added; the line carries every row known so far."""
        with self._lock:
            self._data = combine(self._data, data)
            self._send(source, status, notes)

    def result(self, document: Mapping[str, Any]) -> None:
        with self._lock:
            self._write(json.dumps({"type": RESULT, "result": document}))

    def error(self, message: str) -> None:
        with self._lock:
            self._write(json.dumps({"type": ERROR, "message": message}))

    def _send(self, source: str, status: str, notes: Sequence[str]) -> None:
        # merge_rows copies the rows it changes, so the kept data stays as read.
        rows = sort_rows(
            merge_rows(
                [dict(r) for r in self._local],
                self._data,
                local_record_rows=self._local_records,
                env_specs=self._env_specs,
            )
        )
        line = {
            "type": ROWS,
            "source": source,
            "status": status,
            "rows": rows,
            "notes": list(notes),
        }
        self._write(json.dumps(line))


def combine(a: RemoteData, b: RemoteData) -> RemoteData:
    """Both sources' data: tuples joined, mappings merged (b wins)."""
    joined: dict[str, Any] = {}
    for f in fields(RemoteData):
        left, right = getattr(a, f.name), getattr(b, f.name)
        joined[f.name] = left + right if isinstance(left, tuple) else {**left, **right}
    return RemoteData(**joined)
