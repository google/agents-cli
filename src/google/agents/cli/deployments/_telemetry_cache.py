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

"""Per-person, invalidatable in-process telemetry cache owned by `HubCache`.

Lives under `deployments/` so deployment readers (`_cloud_trace`,
`_gcs_trajectories`) depend on this small cache layer without importing `hub/`.
When no cache is bound via `active_telemetry_cache()` (standalone CLI or
isolated unit tests), every reader bypasses caching completely.
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime
import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

from google.agents.cli._credentials import current_person

_TRACE_TTL_SECONDS = 15.0
_TRACE_MAX_KEYS = 64
_GCS_LIST_TTL_SECONDS = 15.0
_GCS_LIST_MAX_KEYS = 64
_GCS_TURN_MAX_ENTRIES = 2048

_TraceKey = tuple[str, str, Any]
_GcsListKey = tuple[str, str, str]
_GcsTurnKey = tuple[str, str, str, str]

_SENTINEL = object()


def _person_key() -> str | None:
    """Current viewer email, `""` on local hub, or None on an unauthenticated team call."""
    person = current_person()
    if person is not None:
        return person.email
    if os.environ.get("ACC_HOST") == "remote":
        return None
    return ""


@dataclass(frozen=True)
class CachedTraceEntry:
    """One complete Cloud Trace read kept for short-TTL sub-window reuse."""

    expires_at: float
    start_dt: datetime.datetime
    end_dt: datetime.datetime
    limit: int
    result: Any


@dataclass
class TraceFlight:
    """An in-flight Cloud Trace read eligible for single-flight joining."""

    start_dt: datetime.datetime
    end_dt: datetime.datetime
    limit: int
    background: bool
    future: Future[Any]


class TelemetryReadCache:
    """Thread-safe, per-person, invalidatable cache for Cloud Trace and GCS reads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._traces: dict[_TraceKey, list[CachedTraceEntry]] = {}
        self._trace_inflight: dict[_TraceKey, list[TraceFlight]] = {}
        self._gcs_lists: dict[
            _GcsListKey, tuple[float, tuple[str, str, list[dict[str, Any]]]]
        ] = {}
        self._gcs_turns: dict[_GcsTurnKey, Any] = {}

    def invalidate(self, *, person: str | None = None) -> None:
        """Clear cached telemetry for `person` (or every person when `person` is None)."""
        with self._lock:
            if person is None:
                self._traces.clear()
                self._gcs_lists.clear()
                self._gcs_turns.clear()
                return
            for k in [k for k in self._traces if k[0] == person]:
                del self._traces[k]
            for k in [k for k in self._gcs_lists if k[0] == person]:
                del self._gcs_lists[k]
            for k in [k for k in self._gcs_turns if k[0] == person]:
                del self._gcs_turns[k]

    # ------------------------------------------------------------ Cloud Trace

    def acquire_trace_read(
        self,
        *,
        project: str,
        scope: Any,
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
        limit: int,
        background: bool,
        slack: datetime.timedelta,
    ) -> tuple[list[CachedTraceEntry], Future[Any] | None, TraceFlight | None]:
        """Return `(fresh_entries, join_future, my_flight)` under one lock acquisition."""
        person_key = _person_key()
        if person_key is None:
            return [], None, None
        key: _TraceKey = (person_key, project, scope)
        now = time.monotonic()
        with self._lock:
            entries = [e for e in self._traces.get(key, ()) if e.expires_at > now]
            if entries:
                self._traces[key] = entries
            elif key in self._traces:
                del self._traces[key]
            matching = [
                e
                for e in entries
                if e.start_dt <= start_dt + slack and e.end_dt + slack >= end_dt
            ]
            if matching:
                return matching, None, None
            for fl in self._trace_inflight.get(key, ()):
                if (
                    fl.start_dt <= start_dt + slack
                    and fl.end_dt + slack >= end_dt
                    and fl.limit >= limit
                    and (background or not fl.background)
                ):
                    return [], fl.future, None
            flight = TraceFlight(start_dt, end_dt, limit, background, Future())
            self._trace_inflight.setdefault(key, []).append(flight)
            return [], None, flight

    def finish_trace_flight(
        self,
        *,
        project: str,
        scope: Any,
        flight: TraceFlight,
        result: Any | None = None,
        cacheable: bool = False,
        exc: BaseException | None = None,
    ) -> None:
        person_key = _person_key()
        if person_key is None:
            if exc is not None and not flight.future.done():
                flight.future.set_exception(exc)
            elif not flight.future.done():
                flight.future.set_result(result)
            return
        key: _TraceKey = (person_key, project, scope)
        with self._lock:
            if cacheable and result is not None:
                if len(self._traces) >= _TRACE_MAX_KEYS:
                    self._traces.clear()
                self._traces.setdefault(key, []).append(
                    CachedTraceEntry(
                        expires_at=time.monotonic() + _TRACE_TTL_SECONDS,
                        start_dt=flight.start_dt,
                        end_dt=flight.end_dt,
                        limit=flight.limit,
                        result=result,
                    )
                )
            flights = self._trace_inflight.get(key)
            if flights:
                remaining = [f for f in flights if f is not flight]
                if remaining:
                    self._trace_inflight[key] = remaining
                else:
                    del self._trace_inflight[key]
        if exc is not None:
            if not flight.future.done():
                flight.future.set_exception(exc)
        elif not flight.future.done():
            flight.future.set_result(result)

    # ------------------------------------------------------------ GCS trajectories

    def get_gcs_list(
        self, billing_project: str, gs_uri: str
    ) -> tuple[str, str, list[dict[str, Any]]] | None:
        person_key = _person_key()
        if person_key is None:
            return None
        key: _GcsListKey = (person_key, billing_project, gs_uri)
        now = time.monotonic()
        with self._lock:
            hit = self._gcs_lists.get(key)
            if hit is not None and hit[0] > now:
                b, p, objs = hit[1]
                return b, p, list(objs)
        return None

    def put_gcs_list(
        self,
        billing_project: str,
        gs_uri: str,
        bucket: str,
        prefix: str,
        objs: list[dict[str, Any]],
    ) -> None:
        person_key = _person_key()
        if person_key is None:
            return
        key: _GcsListKey = (person_key, billing_project, gs_uri)
        with self._lock:
            if len(self._gcs_lists) >= _GCS_LIST_MAX_KEYS:
                self._gcs_lists.clear()
            self._gcs_lists[key] = (
                time.monotonic() + _GCS_LIST_TTL_SECONDS,
                (bucket, prefix, list(objs)),
            )

    def get_gcs_turn(self, bucket: str, name: str, updated: str) -> tuple[bool, Any]:
        person_key = _person_key()
        if person_key is None:
            return False, None
        key: _GcsTurnKey = (person_key, bucket, name, updated)
        with self._lock:
            val = self._gcs_turns.get(key, _SENTINEL)
            if val is _SENTINEL:
                return False, None
            return True, val

    def put_gcs_turn(self, bucket: str, name: str, updated: str, turn: Any) -> None:
        person_key = _person_key()
        if person_key is None:
            return
        key: _GcsTurnKey = (person_key, bucket, name, updated)
        with self._lock:
            if len(self._gcs_turns) >= _GCS_TURN_MAX_ENTRIES:
                self._gcs_turns.clear()
            self._gcs_turns[key] = turn


_active_cache: contextvars.ContextVar[TelemetryReadCache | None] = contextvars.ContextVar(
    "acc_telemetry_read_cache", default=None
)


@contextlib.contextmanager
def active_telemetry_cache(cache: TelemetryReadCache | None) -> Iterator[None]:
    """Bind `cache` for deployment telemetry reads running inside this block."""
    token = _active_cache.set(cache)
    try:
        yield
    finally:
        _active_cache.reset(token)


def current_telemetry_cache() -> TelemetryReadCache | None:
    """The `TelemetryReadCache` active for this in-process hub read, or None."""
    return _active_cache.get()
