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

"""The `signals/v1` document: every producer's records, deduped, with state and admission.

Each producer's readiness comes first: an `off` source (hub config) or one with
an unsatisfied requirement is not polled. The rest poll in parallel. Core stamps
each record's `source` with its producer's id and drops any record that does not
fit signals/v1, with one note per source. Records sharing an id merge into one
(the worst severity, the earliest first_seen, the latest last_seen). Then shared
state applies and the admission rule decides Needs attention. Evaluation happens
on read; the hub keeps the result for a short time.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from google.agents.cli.hub.contracts import (
    SignalProducer,
    SignalRecord,
    SignalSourceSummary,
    SignalStateEntry,
    SignalStateStore,
    SourceRequirement,
    SourceScope,
    SourceStatus,
)
from google.agents.cli.hub.signals.admission import admitted
from google.agents.cli.hub.signals.config import SignalsConfig
from google.agents.cli.hub.signals.context import ProducerContext, ProducerError
from google.agents.cli.hub.signals.validate import SEVERITIES, record_problem
from google.agents.cli.hub.signals.views import ViewFilter, producer_matches_view

SIGNALS_SCHEMA = "signals/v1"
PARALLEL = 12
MAX_SIGNALS = 2000
MAX_SOURCE_NOTE = 500
# Store-owned states cannot be set by a producer; only open/resolved come from sources.
_STORE_ONLY_STATES = frozenset({"acknowledged", "snoozed"})


@dataclass(frozen=True)
class PolledSource:
    """Cached raw result of checking and polling one signal producer."""

    status: SourceStatus
    records: tuple[SignalRecord, ...] = ()
    note: str | None = None
    notes: tuple[str, ...] = ()
    unread: tuple[dict[str, Any], ...] = ()


ProducerPoller = Callable[
    [SignalProducer, ProducerContext, Callable[[], PolledSource]],
    PolledSource,
]
SourceCallback = Callable[[dict[str, Any], str, int, int], None]


@dataclass
class _Polled:
    producer: SignalProducer
    status: SourceStatus = "ready"
    records: list[SignalRecord] = field(default_factory=list)
    note: str | None = None
    notes: list[str] = field(default_factory=list)
    unread: list[dict[str, Any]] = field(default_factory=list)


def _assemble_document(
    polled: Sequence[_Polled],
    context: ProducerContext,
    store: SignalStateStore | None,
    config: SignalsConfig,
    active_view: ViewFilter,
    *,
    state_cache: dict[str, SignalStateEntry | None] | None = None,
) -> dict[str, Any]:
    notes: list[str] = []
    records: list[SignalRecord] = []
    for result in polled:
        records += _checked(result, notes)
        notes += result.notes
    merged = _dedupe(records)
    if store is None:
        states: Mapping[str, SignalStateEntry] = {}
    elif state_cache is not None:
        missing = [r.id for r in merged if r.id not in state_cache]
        if missing:
            fetched = store.get_states(missing)
            for sid in missing:
                state_cache[sid] = fetched.get(sid)
        states = {
            r.id: entry for r in merged if (entry := state_cache.get(r.id)) is not None
        }
    else:
        states = store.get_states([r.id for r in merged]) if merged else {}
    agents = context.agents
    final = [
        replace(s, admitted_to_attention=admitted(s, agents, config))
        for s in (_with_state(r, states.get(r.id), context.now) for r in merged)
    ]
    final.sort(key=_rank)
    if len(final) > MAX_SIGNALS:
        notes.append(f"Kept the first {MAX_SIGNALS} of {len(final)} signals.")
        final = final[:MAX_SIGNALS]
    counts: dict[str, int] = {}
    for signal in final:
        counts[signal.source] = counts.get(signal.source, 0) + 1
    sources = [_summary(result, counts) for result in polled]
    shown = active_view.apply(final)
    document: dict[str, Any] = {
        "schema": SIGNALS_SCHEMA,
        "signals": [s.to_dict() for s in shown],
        "sources": [s.to_dict() for s in sources],
        "notes": notes,
    }
    unread = [u for result in polled for u in result.unread]
    if unread:
        document["unread"] = unread
    return document


def collect_signals(
    context: ProducerContext,
    producers: Sequence[SignalProducer],
    store: SignalStateStore | None,
    config: SignalsConfig,
    view: ViewFilter | None = None,
    *,
    poll_source: ProducerPoller | None = None,
    on_source: SourceCallback | None = None,
) -> dict[str, Any]:
    """The `signals/v1` document for `view` (every signal when None)."""
    active_view = view or ViewFilter()
    if on_source is None:
        polled = _poll_all(
            context, producers, config, active_view, poll_source=poll_source
        )
        return _assemble_document(polled, context, store, config, active_view)
    return _collect_streaming(
        context,
        producers,
        store,
        config,
        active_view,
        poll_source=poll_source,
        on_source=on_source,
    )


def _plan_producers(
    producers: Sequence[SignalProducer],
    config: SignalsConfig,
    active_view: ViewFilter,
) -> tuple[list[_Polled], list[_Polled]]:
    results: list[_Polled] = []
    enabled: list[_Polled] = []
    for producer in producers:
        if not producer_matches_view(producer, active_view, config):
            continue
        result = _Polled(producer)
        results.append(result)
        if not config.enabled(producer.source_id):
            result.status, result.note = "off", "Turned off in hub config."
            continue
        enabled.append(result)
    return results, enabled


def _collect_streaming(
    context: ProducerContext,
    producers: Sequence[SignalProducer],
    store: SignalStateStore | None,
    config: SignalsConfig,
    active_view: ViewFilter,
    *,
    poll_source: ProducerPoller | None,
    on_source: SourceCallback,
) -> dict[str, Any]:
    results, enabled = _plan_producers(producers, config, active_view)
    if not enabled:
        return _assemble_document(results, context, store, config, active_view)
    attention_view = ViewFilter("attention")
    is_attention = {
        id(r): producer_matches_view(r.producer, attention_view, config) for r in enabled
    }
    done_ids = {id(r) for r in results if r.status == "off"}
    pending = len(enabled)
    attention_pending = sum(1 for r in enabled if is_attention[id(r)])
    # Memoize state lookups per signal id so streaming frames never re-query Firestore.
    state_cache: dict[str, SignalStateEntry | None] = {}

    if attention_pending == 0:
        initial_polled = [r for r in results if id(r) in done_ids]
        on_source(
            _assemble_document(
                initial_polled,
                context,
                store,
                config,
                active_view,
                state_cache=state_cache,
            ),
            "",
            pending,
            0,
        )

    last_doc: dict[str, Any] | None = None
    if len(enabled) == 1:
        only = enabled[0]
        _run_producer(only, context, poll_source=poll_source)
        done_ids.add(id(only))
        last_doc = _assemble_document(
            results, context, store, config, active_view, state_cache=state_cache
        )
        on_source(last_doc, only.producer.source_id, 0, 0)
        return last_doc

    with ThreadPoolExecutor(max_workers=min(PARALLEL, len(enabled))) as pool:
        # Each worker gets the caller's context, so hooks share its extension set.
        future_map: dict[Future[Any], _Polled] = {
            pool.submit(
                contextvars.copy_context().run,
                _run_producer,
                result,
                context,
                poll_source=poll_source,
            ): result
            for result in enabled
        }
        for future in as_completed(future_map):
            future.result()
            result = future_map[future]
            done_ids.add(id(result))
            pending -= 1
            if is_attention[id(result)]:
                attention_pending -= 1
            snapshot_polled = [r for r in results if id(r) in done_ids]
            partial = _assemble_document(
                snapshot_polled,
                context,
                store,
                config,
                active_view,
                state_cache=state_cache,
            )
            on_source(partial, result.producer.source_id, pending, attention_pending)
            if pending == 0:
                last_doc = partial
    assert last_doc is not None
    return last_doc


def _poll_all(
    context: ProducerContext,
    producers: Sequence[SignalProducer],
    config: SignalsConfig,
    view: ViewFilter | None = None,
    *,
    poll_source: ProducerPoller | None = None,
) -> list[_Polled]:
    active_view = view or ViewFilter()
    results, enabled = _plan_producers(producers, config, active_view)
    if len(enabled) == 1:
        _run_producer(enabled[0], context, poll_source=poll_source)
    elif enabled:
        with ThreadPoolExecutor(max_workers=min(PARALLEL, len(enabled))) as pool:
            # Each worker gets the caller's context, so hooks share its extension set.
            futures = [
                pool.submit(
                    contextvars.copy_context().run,
                    _run_producer,
                    result,
                    context,
                    poll_source=poll_source,
                )
                for result in enabled
            ]
            for future in futures:
                future.result()
    return results


def _run_producer_direct(result: _Polled, context: ProducerContext) -> PolledSource:
    """Check requirements and immediately poll if ready, returning a cacheable `PolledSource`."""
    _check_ready(result, context)
    if result.status == "ready":
        _poll(result, context)
    return PolledSource(
        status=result.status,
        records=tuple(result.records),
        note=result.note,
        notes=tuple(result.notes),
        unread=tuple(result.unread),
    )


def _run_producer(
    result: _Polled,
    context: ProducerContext,
    *,
    poll_source: ProducerPoller | None = None,
) -> None:
    """Check requirements and immediately poll if ready, avoiding a serial readiness barrier."""
    if poll_source is None:
        _run_producer_direct(result, context)
        return
    cached = poll_source(
        result.producer,
        context,
        lambda: _run_producer_direct(_Polled(result.producer), context),
    )
    result.status = cached.status
    result.records = list(cached.records)
    result.note = cached.note
    result.notes = list(cached.notes)
    result.unread = [dict(u) for u in cached.unread]


def _check_ready(result: _Polled, context: ProducerContext) -> None:
    scope = SourceScope(context.scope.project, context.scope.catalog_projects)
    try:
        requirements = list(result.producer.check_requirements(scope))
    except ProducerError as e:
        result.status, result.note = e.status, e.note
        return
    except Exception as e:  # One source must not fail the feed.
        result.status, result.note = "unavailable", f"Could not check readiness: {e}"
        return
    status, note = readiness(requirements)
    result.status, result.note = status, note


def readiness(
    requirements: Sequence[SourceRequirement],
) -> tuple[SourceStatus, str | None]:
    """A source's status from its requirements: a missing role is `no_access`, else `needs_setup`."""
    unmet = [r for r in requirements if not r.satisfied]
    if not unmet:
        return "ready", None
    labels = "; ".join(r.label for r in unmet)
    if all(r.kind == "iam_role" for r in unmet):
        return "no_access", f"Needs {labels}."
    return "needs_setup", f"Needs {labels}."


def _poll(result: _Polled, context: ProducerContext) -> None:
    producer = result.producer
    try:
        result.records = list(producer.poll(context.scope))
    except ProducerError as e:
        result.status, result.note = e.status, e.note
    except Exception as e:  # One source must not fail the feed.
        result.status, result.note = "unavailable", f"Could not read: {e}"
    # A producer may report what it could not read (extension hooks do).
    result.notes = [str(n) for n in getattr(producer, "notes", ())]
    result.unread = [dict(u) for u in getattr(producer, "unread", ())]


def _checked(result: _Polled, notes: list[str]) -> list[SignalRecord]:
    """The producer's records stamped with its id, without those that fail signals/v1."""
    source = result.producer.source_id
    kept: list[SignalRecord] = []
    dropped, first = 0, None
    for record in result.records:
        if not isinstance(record, SignalRecord):
            dropped += 1
            first = first or "not a SignalRecord"
            continue
        state = "open" if record.state in _STORE_ONLY_STATES else record.state
        stamped = replace(
            record,
            source=source,
            state=state,
            state_by=None,
            state_at=None,
            snooze_until=None,
            admitted_to_attention=False,
        )
        problem = record_problem(stamped)
        if problem:
            dropped += 1
            first = first or problem
            continue
        kept.append(stamped)
    if dropped:
        notes.append(
            f"Dropped {dropped} signal{'s' if dropped != 1 else ''} of source "
            f"{source}; the first: {first}."
        )
    return kept


def _dedupe(records: Sequence[SignalRecord]) -> list[SignalRecord]:
    by_id: dict[str, SignalRecord] = {}
    for record in records:
        kept = by_id.get(record.id)
        if kept is None:
            by_id[record.id] = record
            continue
        worse = record if _severity(record) < _severity(kept) else kept
        by_id[record.id] = replace(
            worse,
            first_seen=min(kept.first_seen, record.first_seen, key=_ts),
            last_seen=max(kept.last_seen, record.last_seen, key=_ts),
        )
    return list(by_id.values())


def _with_state(
    record: SignalRecord, entry: SignalStateEntry | None, now: datetime
) -> SignalRecord:
    """The record with its shared state; a lapsed snooze falls back to the producer's state.

    A producer-resolved signal stays resolved even when an older store entry is
    acknowledged or snoozed (a stored `resolved` entry still attaches its
    `state_by`/`state_at`). A state sticks to its id, so a producer puts what
    makes a new occurrence (an incident, a revision) in the id: a new one is
    open again.
    """
    if entry is None or entry.state == "open":
        return record
    # Don't let an older ack/snooze reopen a signal the producer already resolved.
    if record.state == "resolved" and entry.state != "resolved":
        return record
    if entry.state == "snoozed" and entry.snooze_until is not None:
        until = _moment(entry.snooze_until)
        if until is not None and until <= now:
            return record
    return replace(
        record,
        state=entry.state,
        state_by=entry.updated_by,
        state_at=entry.updated_at,
        snooze_until=entry.snooze_until,
    )


def _summary(result: _Polled, counts: Mapping[str, int]) -> SignalSourceSummary:
    producer = result.producer
    note = result.note[:MAX_SOURCE_NOTE] if result.note else None
    return SignalSourceSummary(
        source=producer.source_id,
        status=result.status,
        count=counts.get(producer.source_id, 0),
        category=getattr(producer, "summary_category", producer.category),
        note=note,
    )


def _severity(record: SignalRecord) -> int:
    return SEVERITIES.index(record.severity)


def _rank(record: SignalRecord) -> tuple[bool, int, float, str]:
    return (
        not record.admitted_to_attention,
        _severity(record),
        -_ts(record.last_seen),
        record.id,
    )


def _ts(value: str) -> float:
    moment = _moment(value)
    return moment.timestamp() if moment else 0.0


def _moment(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None
