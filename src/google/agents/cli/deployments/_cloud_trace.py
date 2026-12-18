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

"""One deployment's traces from Cloud Trace v1, newest first.

A project's Cloud Trace holds every service's traces, so each read filters on the
labels the deployment writes. Seen in real projects:

- Agent Runtime: `service.name` is the engine id.
- Cloud Run: the resource detector writes `faas.name` (the service), and apps
  that set `OTEL_SERVICE_NAME` write `service.name`.
- Spans without resource labels can still name the agent in `gen_ai.agent.name`
  or `gen_ai.workflow.name` (the agent name with `_` for `-`).

Only traces with an agent span are kept (`_has_agent_span`): a span named
`invocation`, `invoke_agent*`, `invoke_workflow*` or `agent_run*`, or one labelled
`gen_ai.operation.name`, `gen_ai.agent.name`, `gen_ai.workflow.name`,
`openinference.span.kind` or `gcp.vertex.agent.*`. The service's HTTP, platform
and a2a server traces are counted in `AgentTraces.skipped`, not listed.

One ListTraces call costs 25 of the project's 300 read quota units a minute,
so the labels go in one filter joined with OR. The filter docs don't list OR,
but the v1 API answers it with the union of the terms; if it ever refuses OR,
each label becomes its own query, run in parallel and merged.
Quota: https://cloud.google.com/trace/docs/quotas
Filters: https://cloud.google.com/trace/docs/trace-filters
"""

from __future__ import annotations

import base64
import binascii
import contextvars
import datetime
import json
import re
import urllib.parse
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import click

from google.agents.cli._json_output import CommandError, ErrorCode
from google.agents.cli.deployments import _trace_quota
from google.agents.cli.deployments._cloud_trace_atif import cloud_trace_to_atif
from google.agents.cli.deployments._gcp import (
    CLOUD_TRACE_API_BASE,
    GcpClient,
    GcpHttpError,
    ResolvedDeployment,
)
from google.agents.cli.deployments._telemetry_cache import (
    TraceFlight,
    current_telemetry_cache,
)
from google.agents.cli.deployments._telemetry_status import (
    CLOUD_TRACE_API,
    ServiceDisabledError,
)

# Cloud Trace returns up to this many traces per page (it honours more than 100).
_PAGE_SIZE = 250
# Pages read per filter before the list says there may be more.
_MAX_PAGES = 4
# A list or open waits this long for a free slot in the project's ListTraces budget.
_WAIT_SECONDS = 8.0
# Labels that say which service or engine wrote a span.
_SERVICE_KEYS = (
    "service.name",
    "faas.name",
    "g.co/r/cloud_run_revision/service_name",
    "g.co/r/aiplatform.googleapis.com/ReasoningEngine/reasoning_engine_id",
    "gcp.vertex.agent.engine_id",
)
_RESOURCE_KEY = "cloud.resource_id"
# Labels that name the agent; they tie a trace with no service label to it.
_NAME_KEYS = ("gen_ai.agent.name", "gen_ai.workflow.name", "adk.app")
_FILTER_NAME_KEYS = ("gen_ai.agent.name", "gen_ai.workflow.name")
# The service labels each target writes, so the ones worth a query.
_TARGET_SERVICE_KEYS = {"cloud_run": ("faas.name", "service.name")}
# Spans and labels that mark an agent run (see `_has_agent_span`).
_AGENT_SPAN_PREFIXES = ("invoke_agent", "invoke_workflow", "agent_run")
_AGENT_KEYS = (
    "gen_ai.operation.name",
    "gen_ai.agent.name",
    "gen_ai.workflow.name",
    "openinference.span.kind",
)
_AGENT_KEY_PREFIXES = ("gcp.vertex.agent.",)
_TRACE_ID_RE = re.compile(r"^[\w-]{1,64}$")
_CLOUD_TRACE_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_CLOUD_TRACE_LOOKUP_KEYS = (
    "gcp.vertex.agent.invocation_id",
    "adk.invocation_id",
    "invocation_id",
    "gcp.vertex.agent.session_id",
    "gen_ai.conversation.id",
    "adk.session_id",
    "session.id",
)
_LABEL_SCAN_LIMIT = 50
LABEL_SCAN_LIMIT = _LABEL_SCAN_LIMIT
_BARE_VALUE_RE = re.compile(r"^[a-zA-Z0-9./_][a-zA-Z0-9./_-]*$")
_ONE_MICROSECOND = datetime.timedelta(microseconds=1)
# Without a start time Cloud Trace lists about the last hour; match the BigQuery reader's day.
_DEFAULT_WINDOW = datetime.timedelta(days=1)
# A span written on a plain VM (a workstation running the agent) is not a deployment's.
_VM_KEY_PREFIX = "g.co/r/gce_instance/"


@dataclass(frozen=True)
class AgentTraces:
    """A deployment's traces, newest first, and a token for older ones when there are more."""

    traces: list[Mapping[str, Any]]
    next_page_token: str | None
    # Traces of this service read but hidden for having no agent span.
    skipped: int = 0
    # The project's ListTraces budget ran out before the read finished (chart reads only).
    budget_reached: bool = False


@dataclass(frozen=True)
class _Scope:
    # The service.name / faas.name / engine values that are this deployment's.
    services: tuple[str, ...]
    name: str
    service_keys: tuple[str, ...]


class _OrRefused(Exception):
    """Cloud Trace refused a filter that joins terms with OR."""


@dataclass
class _Read:
    rows: list[tuple[datetime.datetime, Mapping[str, Any]]]
    more: bool = False
    # Ids of the service's traces with no agent span, and the oldest start scanned.
    skipped: set[str] = field(default_factory=set)
    oldest: datetime.datetime | None = None
    oldest_ids: set[str] = field(default_factory=set)
    budget_reached: bool = False


def _filter_cached_traces(
    cached: AgentTraces,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
    limit: int,
) -> AgentTraces | None:
    """Filter a complete cached `AgentTraces` to `[start_dt, end_dt]`; None if pagination needed."""
    if cached.next_page_token is not None or cached.budget_reached:
        return None
    kept: list[Mapping[str, Any]] = []
    for tr in cached.traces:
        ts = _trace_start(tr)
        if ts is not None and start_dt <= ts <= end_dt:
            kept.append(tr)
            if len(kept) > limit:
                # Truncation would require emitting a next_page_token; fall through to live query.
                return None
    return AgentTraces(kept, None, cached.skipped, False)


@dataclass(frozen=True)
class _Cursor:
    before: datetime.datetime
    skip: frozenset[str]


def read_agent_traces(
    client: GcpClient,
    resolved: ResolvedDeployment,
    *,
    since: str | None,
    until: str | None,
    limit: int,
    page_token: str | None = None,
    background: bool = False,
    max_pages: int = _MAX_PAGES,
) -> AgentTraces:
    """Up to `limit` of the deployment's traces in `[since, until]`, newest first.

    `since` defaults to a day ago. One Cloud Trace call per page of results, at
    most `max_pages`. A `background` read (a chart) stops early, with
    `budget_reached`, once the project's ListTraces budget is low, so it never
    starves a person's list; a list waits briefly for a slot and then fails.

    Raises `click.UsageError` for a window that is not a time or a page token
    this reader did not write, and `click.ClickException` when Cloud Trace
    refuses the read.
    """
    for flag, value in (("--since", since), ("--until", until)):
        if value and _parse_time(value) is None:
            raise click.UsageError(
                f"{flag} '{value}' is not a time: use RFC 3339, "
                "for example 2026-11-02T12:00:00Z."
            )
    scope = _scope(resolved)
    cursor = _decode_cursor(page_token) if page_token else None
    now_dt = _utcnow()
    start_str = since or _iso(now_dt - _DEFAULT_WINDOW)
    start_dt = _parse_time(start_str) or (now_dt - _DEFAULT_WINDOW)
    end_dt = (_parse_time(until) if until else None) or now_dt

    # Reuse or coalesce via the active `HubCache.telemetry` when bound (in-process hub reads).
    tel_cache = current_telemetry_cache() if cursor is None else None
    my_flight: TraceFlight | None = None
    slack = datetime.timedelta(seconds=5)
    if tel_cache is not None:
        matching, join_future, my_flight = tel_cache.acquire_trace_read(
            project=resolved.project,
            scope=scope,
            start_dt=start_dt,
            end_dt=end_dt,
            limit=limit,
            background=background,
            slack=slack,
        )
        for entry in matching:
            filtered = _filter_cached_traces(entry.result, start_dt, end_dt, limit)
            if filtered is not None:
                return filtered
        if join_future is not None:
            joined = join_future.result()
            filtered = _filter_cached_traces(joined, start_dt, end_dt, limit)
            if filtered is not None:
                return filtered

    try:
        params: dict[str, Any] = {
            "view": "COMPLETE",
            "orderBy": "start desc",
            # A call costs the same at any size, so read full pages: noise-only scans end sooner.
            "pageSize": _PAGE_SIZE,
            "startTime": start_str,
        }
        if cursor is not None:
            # The window is on the root span's start; one microsecond more keeps the
            # nanoseconds the cursor dropped.
            params["endTime"] = _iso(cursor.before + _ONE_MICROSECOND)
        elif until:
            params["endTime"] = until

        def read(flt: str, joined: bool = False) -> _Read:
            return _read_filter(
                client,
                resolved.project,
                {**params, "filter": flt},
                scope=scope,
                cursor=cursor,
                want=limit + 1,
                joined=joined,
                background=background,
                max_pages=max_pages,
            )

        terms = _terms(scope)
        try:
            results = [read(" OR ".join(terms), joined=True)]
        except _OrRefused:
            # Each read runs in its own copy of the caller's context, so it reads as the same person.
            contexts = [contextvars.copy_context() for _ in terms]
            with ThreadPoolExecutor(max_workers=len(terms)) as pool:
                results = list(pool.map(lambda c, t: c.run(read, t), contexts, terms))

        merged: dict[str, tuple[datetime.datetime, Mapping[str, Any]]] = {}
        capped = False
        budget_reached = False
        skipped: set[str] = set()
        for res in results:
            capped = capped or res.more
            budget_reached = budget_reached or res.budget_reached
            skipped |= res.skipped
            for start, trace in res.rows:
                merged.setdefault(str(trace.get("traceId")), (start, trace))
        ordered = sorted(merged.items(), key=lambda kv: (kv[1][0], kv[0]), reverse=True)
        page = ordered[:limit]
        token = None
        if page and (capped or len(ordered) > limit):
            token = _next_cursor(page, cursor)
        elif capped:
            # Only noise in the pages read: resume past them rather than say "no runs".
            # Resume where the capped read that stopped earliest in time stopped.
            stopped = [r for r in results if r.more and r.oldest is not None]
            if stopped:
                oldest = max(r.oldest for r in stopped if r.oldest is not None)
                ids = set().union(*(r.oldest_ids for r in stopped if r.oldest == oldest))
                token = _cursor_token(oldest, ids, cursor)
        final = AgentTraces(
            [trace for _, (_, trace) in page], token, len(skipped), budget_reached
        )
        if tel_cache is not None and my_flight is not None:
            tel_cache.finish_trace_flight(
                project=resolved.project,
                scope=scope,
                flight=my_flight,
                result=final,
                cacheable=final.next_page_token is None and not final.budget_reached,
            )
            my_flight = None
        return final
    except BaseException as exc:
        if tel_cache is not None and my_flight is not None:
            tel_cache.finish_trace_flight(
                project=resolved.project,
                scope=scope,
                flight=my_flight,
                exc=exc,
            )
            my_flight = None
        raise
    finally:
        if tel_cache is not None and my_flight is not None:
            tel_cache.finish_trace_flight(
                project=resolved.project,
                scope=scope,
                flight=my_flight,
                exc=RuntimeError("Cloud Trace read aborted."),
            )


def get_cloud_trace_trajectory(
    client: GcpClient,
    *,
    resolved: ResolvedDeployment,
    trace_id: str,
    bigquery_provisioned: bool,
    reader_notes: Sequence[str] = (),
    scan_limit: int = _LABEL_SCAN_LIMIT,
) -> dict[str, Any]:
    """Fetch one Cloud Trace trajectory by 32-hex trace id or by span-label scan merge."""
    if not _CLOUD_TRACE_ID_RE.match(trace_id):
        matched = _find_traces_by_label(
            client, resolved=resolved, target_id=trace_id, limit=scan_limit
        )
        if matched is None:
            raise CommandError(
                "not_found",
                f"Trace '{trace_id}' not found in project '{resolved.project}'.",
            )
        return cloud_trace_to_atif(
            matched,
            agent_name=resolved.agent,
            bigquery_provisioned=bigquery_provisioned,
            reader_notes=list(reader_notes),
        )
    encoded_id = urllib.parse.quote(trace_id, safe="")
    url = f"{CLOUD_TRACE_API_BASE}/projects/{resolved.project}/traces/{encoded_id}"
    try:
        trace = client.get_json(resolved.project, url)
    except GcpHttpError as exc:
        if exc.status_code == 404:
            raise CommandError(
                "not_found",
                f"Trace '{trace_id}' not found in project '{resolved.project}'.",
            ) from exc
        if exc.status_code == 403:
            raise CommandError(
                ErrorCode.FORBIDDEN,
                f"Access denied reading trace '{trace_id}' in '{resolved.project}' "
                "(grant roles/cloudtrace.user).",
            ) from exc
        if exc.status_code == 429:
            raise read_error(resolved.project, exc) from exc
        raise click.ClickException(exc.message) from exc
    if not isinstance(trace, Mapping):
        raise click.ClickException(f"Invalid Cloud Trace payload for '{trace_id}'.")
    return cloud_trace_to_atif(
        trace,
        agent_name=resolved.agent,
        bigquery_provisioned=bigquery_provisioned,
        reader_notes=list(reader_notes),
    )


def _find_traces_by_label(
    client: GcpClient,
    *,
    resolved: ResolvedDeployment,
    target_id: str,
    limit: int,
) -> Mapping[str, Any] | None:
    """Every listed trace a span label ties to `target_id`, merged into one trace.

    A session has one trace per turn, so a session id opens all of them; an
    invocation id matches its one trace. Cloud Trace's label filter does not
    match these span labels (checked live on Agent Runtime), so the deployment's
    recent traces are scanned instead.
    """
    found = read_agent_traces(client, resolved, since=None, until=None, limit=limit)
    matched = [tr for tr in found.traces if trace_has_label(tr, target_id)]
    if not matched:
        return None
    if len(matched) == 1:
        return matched[0]
    # Newest first from the reader: the newest turn names the merged trace.
    spans = [
        span
        for tr in reversed(matched)
        for span in tr.get("spans") or []
        if isinstance(span, Mapping)
    ]
    return {**matched[0], "spans": spans}


def trace_has_label(trace: Mapping[str, Any], target_id: str) -> bool:
    """True when any span label ties `trace` to `target_id` (session or invocation id)."""
    return any(
        any(labels.get(k) == target_id for k in _CLOUD_TRACE_LOOKUP_KEYS)
        for labels in _span_labels(trace)
    )


_trace_has_label = trace_has_label


def _scope(resolved: ResolvedDeployment) -> _Scope:
    # Off Cloud Run, OTEL_SERVICE_NAME is often the agent's name, or
    # `<agent>-<env>` when staging and prod share a project (a GKE URL host or
    # an engine id says nothing to the spans).
    services: list[str] = [resolved.service_name]
    if resolved.target != "cloud_run":
        for candidate in (
            resolved.agent,
            f"{resolved.agent}-{resolved.env}" if resolved.env else "",
        ):
            if candidate and candidate not in services:
                services.append(candidate)
    return _Scope(
        services=tuple(services),
        name=resolved.agent.replace("-", "_"),
        service_keys=_TARGET_SERVICE_KEYS.get(resolved.target, ("service.name",)),
    )


def _terms(scope: _Scope) -> list[str]:
    terms = [(k, v) for k in scope.service_keys for v in scope.services]
    terms += [(k, scope.name) for k in _FILTER_NAME_KEYS]
    return [f"+{key}:{_filter_value(value)}" for key, value in terms]


def _filter_value(value: str) -> str:
    if _BARE_VALUE_RE.match(value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _read_filter(
    client: GcpClient,
    project: str,
    params: dict[str, Any],
    *,
    scope: _Scope,
    cursor: _Cursor | None,
    want: int,
    joined: bool,
    background: bool,
    max_pages: int,
) -> _Read:
    """The filter's owned traces, newest first, and whether Cloud Trace holds more.

    Raises `_OrRefused` when Cloud Trace answers 400 to the first page of the
    `joined` (OR) filter.
    """
    url = f"{CLOUD_TRACE_API_BASE}/projects/{project}/traces"
    out = _Read(rows=[])
    for _ in range(max_pages):
        if not _trace_quota.take(
            project, background=background, wait=0 if background else _WAIT_SECONDS
        ):
            if background:
                out.more = out.budget_reached = True
                return out
            if out.rows or out.skipped:
                # Page 1 already cost 25 units: hand back what it read, with a cursor for the rest.
                out.more = True
                return out
            raise _quota_error(project)
        try:
            payload = client.get_json(project, url, params=params)
        except GcpHttpError as exc:
            if exc.status_code == 400 and joined and "pageToken" not in params:
                raise _OrRefused from exc
            raise read_error(project, exc) from exc
        raw = payload.get("traces") if isinstance(payload, Mapping) else None
        for trace in raw if isinstance(raw, list) else []:
            if not isinstance(trace, Mapping) or not _owns(scope, trace):
                continue
            start = _trace_start(trace)
            if start is None or _listed_earlier(start, trace, cursor):
                continue
            trace_id = str(trace.get("traceId"))
            if out.oldest is None or start < out.oldest:
                out.oldest, out.oldest_ids = start, set()
            if start == out.oldest:
                out.oldest_ids.add(trace_id)
            if _has_agent_span(trace):
                out.rows.append((start, trace))
            else:
                out.skipped.add(trace_id)
        token = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
        if not isinstance(token, str) or not token:
            return out
        if len(out.rows) >= want:
            out.more = True
            return out
        params = {**params, "pageToken": token}
    out.more = True
    return out


def read_error(project: str, exc: GcpHttpError) -> click.ClickException:
    if exc.is_service_disabled:
        return ServiceDisabledError(CLOUD_TRACE_API, project)
    if exc.status_code == 403:
        return CommandError(
            ErrorCode.FORBIDDEN,
            f"Access denied reading Cloud Trace in project '{project}' "
            "(grant roles/cloudtrace.user).",
        )
    if exc.status_code == 429:
        _trace_quota.mark_full(project)
        return _quota_error(project)
    return click.ClickException(exc.message)


TRACE_QUOTA_ERROR_CODE = "trace_quota_exceeded"


def _quota_error(project: str) -> CommandError:
    return CommandError(
        TRACE_QUOTA_ERROR_CODE,
        f"Project '{project}''s Cloud Trace read quota is used up "
        "(300 units a minute, 25 per list, shared by everyone on the project "
        "and by Home's charts); retry in a minute.",
    )


def _owns(scope: _Scope, trace: Mapping[str, Any]) -> bool:
    labelled = False
    named = False
    for labels in _span_labels(trace):
        for key in _SERVICE_KEYS:
            value = labels.get(key)
            if isinstance(value, str) and value:
                # `faas.name` is a Cloud Run service's: off Cloud Run it is someone else's.
                if value in scope.services and (
                    key != "faas.name" or key in scope.service_keys
                ):
                    return True
                labelled = True
        resource = labels.get(_RESOURCE_KEY)
        if isinstance(resource, str) and resource:
            if _resource_is_ours(resource, scope.services):
                return True
            labelled = True
        labelled = labelled or any(k.startswith(_VM_KEY_PREFIX) for k in labels)
        named = named or any(labels.get(k) == scope.name for k in _NAME_KEYS)
    return named and not labelled


def _has_agent_span(trace: Mapping[str, Any]) -> bool:
    """Whether any span marks an agent run, not a platform call or a server's internals.

    A project's Cloud Trace also holds the service's HTTP and gRPC spans
    (`/list-apps`, `/google.cloud.resourcemanager.v3.Projects/GetProject`) and a2a
    server internals. Agent runs show up as ADK `invocation` / `invoke_agent`
    spans (`gcp.vertex.agent.*`), LangChain's GenAI spans (`invoke_workflow`,
    `chat`) and the Claude template's `invoke_agent` span.
    """
    spans = trace.get("spans")
    for span in spans if isinstance(spans, list) else []:
        if not isinstance(span, Mapping):
            continue
        name = span.get("name")
        if isinstance(name, str) and (
            name == "invocation" or name.startswith(_AGENT_SPAN_PREFIXES)
        ):
            return True
        labels = span.get("labels")
        if isinstance(labels, Mapping) and any(
            k in _AGENT_KEYS or k.startswith(_AGENT_KEY_PREFIXES) for k in labels
        ):
            return True
    return False


def _resource_is_ours(resource: str, services: tuple[str, ...]) -> bool:
    # `//run.googleapis.com/.../revisions/<service>-00004-v6h` or `.../reasoningEngines/<id>`.
    kind, _, name = resource.rpartition("/")
    if kind.endswith(("/services", "/reasoningEngines")):
        return name in services
    if kind.endswith("/revisions"):
        return any(re.fullmatch(rf"{re.escape(s)}-\d+-\w+", name) for s in services)
    return False


def _span_labels(trace: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    spans = trace.get("spans")
    out: list[Mapping[str, Any]] = []
    for span in spans if isinstance(spans, list) else []:
        labels = span.get("labels") if isinstance(span, Mapping) else None
        if isinstance(labels, Mapping):
            out.append(labels)
    return out


def _trace_start(trace: Mapping[str, Any]) -> datetime.datetime | None:
    """The root span's start, as Cloud Trace orders and windows by; else the earliest span's."""
    raw = trace.get("spans")
    spans = [s for s in raw if isinstance(s, Mapping)] if isinstance(raw, list) else []
    roots = [s for s in spans if not s.get("parentSpanId")] or spans
    starts = [t for s in roots if (t := _parse_time(s.get("startTime"))) is not None]
    return min(starts) if starts else None


def _listed_earlier(
    start: datetime.datetime, trace: Mapping[str, Any], cursor: _Cursor | None
) -> bool:
    """Whether an earlier page already held this trace."""
    if cursor is None:
        return False
    if start > cursor.before:
        return True
    return start == cursor.before and str(trace.get("traceId")) in cursor.skip


def _next_cursor(
    page: Sequence[tuple[str, tuple[datetime.datetime, Mapping[str, Any]]]],
    cursor: _Cursor | None,
) -> str:
    last = page[-1][1][0]
    skip = {trace_id for trace_id, (start, _) in page if start == last}
    return _cursor_token(last, skip, cursor)


def _cursor_token(last: datetime.datetime, skip: set[str], cursor: _Cursor | None) -> str:
    if cursor is not None and cursor.before == last:
        skip |= cursor.skip
    doc = {"before": _iso(last), "skip": sorted(skip)}
    return base64.urlsafe_b64encode(json.dumps(doc).encode()).decode().rstrip("=")


def _decode_cursor(token: str) -> _Cursor:
    bad = click.UsageError(
        "This page token is not from `deployments traces`: pass the "
        "next_page_token of an earlier list, or leave it out for the newest traces."
    )
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        doc = json.loads(raw)
    except (binascii.Error, ValueError) as exc:
        raise bad from exc
    if not isinstance(doc, Mapping):
        raise bad
    before = _parse_time(doc.get("before"))
    skip = doc.get("skip")
    if (
        before is None
        or not isinstance(skip, list)
        or not all(isinstance(s, str) and _TRACE_ID_RE.match(s) for s in skip)
    ):
        raise bad
    return _Cursor(before=before, skip=frozenset(str(s) for s in skip))


def _parse_time(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC)


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.UTC)


def _iso(moment: datetime.datetime) -> str:
    return (
        moment.astimezone(datetime.UTC)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )
