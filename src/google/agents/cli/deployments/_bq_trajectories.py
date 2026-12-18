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

"""Read trajectories from a BigQuery telemetry dataset (`bq://[project.]dataset`, #697).

The dataset holds `agent_events` (written by the agent), the 1:1 ATIF-E view `atif_events`,
and the incremental materialized view `trajectory_summaries` built on `atif_events` (the
list and the charts). Opening a session reads `atif_events` and consolidates the rows with
RFC 0004's Stream Consolidator (`_atif2_ndjson.consolidate_events`), shared with GCS and
local `.atif-e.jsonl`. Explicit 3-part `bq://project.dataset.table` URIs also read native
ATIF-E tables/views and 0004-D (`trajectories`, `steps`, `actions`) datasets. A closed
session's consolidated document is kept on disk (see `_cache_get`), a huge one opens
truncated.
Each function returns None when the dataset or a table is missing, the caller lacks
access or a query fails, and says why in `notes`.
Every BigQuery query below sets `maximumBytesBilled`.
"""

from __future__ import annotations

import datetime
import hashlib
import itertools
import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from google.agents.cli.deployments._agent_events_atif import FOLD_VERSION
from google.agents.cli.deployments._atif import ATIF_SCHEMA_VERSION, HUB_EXTENSION
from google.agents.cli.deployments._atif2 import ATIF2_SCHEMA_VERSION
from google.agents.cli.deployments._atif2_ndjson import (
    _assemble_wire_document,
    consolidate_events,
)
from google.agents.cli.deployments._gcp import (
    BIGQUERY_API_BASE,
    GcpClient,
    GcpHttpError,
)
from google.agents.cli.deployments._latency_histogram import (
    LATENCY_BOUNDS_MS,
    LatencyHistogram,
)
from google.agents.cli.deployments.pricing import (
    LONG_CONTEXT_OVER_TOKENS,
    Price,
    TokenUsage,
    normalize_model_name,
    normalize_usage,
    price_of,
    price_usage,
    prices_digest,
)
from google.agents.cli.extension._paths import user_cache_root

if TYPE_CHECKING:
    PRICES_DIGEST: str

# Default 10 GiB BigQuery scan cap; `AGENTS_CLI_BQ_MAX_BYTES_BILLED` (bytes) overrides it.
MAX_BYTES_BILLED = 10 * 1024 * 1024 * 1024
MAX_BYTES_BILLED_ENV = "AGENTS_CLI_BQ_MAX_BYTES_BILLED"
_LIST_FALLBACK_WINDOWS: tuple[tuple[datetime.timedelta, str], ...] = (
    (datetime.timedelta(days=7), "7d"),
    (datetime.timedelta(hours=24), "24h"),
)
# Slack so a UI preset (`since = now - 7d`, no `until`) does not retry its own window
# when hub clock lag makes `until - since` slightly exceed 7d or 24h.
_FALLBACK_SLACK = datetime.timedelta(minutes=5)
# Raw rows folded to open one session.
MAX_OPEN_ROWS = 50_000
# A session over this many steps (by its summary row) opens as its first steps only.
MAX_OPEN_STEPS = 2000
# About `MAX_OPEN_STEPS` steps of raw rows (9,300 rows held 2,500 steps in #699).
MAX_TRUNCATED_ROWS = 8000
# The raw read of a normal open; a session over it is retried with the full cap
# (a LIMIT does not shrink the scan of a clustered session).
OPEN_BYTES_CAP = 50 * 1024 * 1024
# Prompt/response text is ~4 bytes/token in raw `content` JSON; above this many tokens
# on the summary row, the 50 MiB first try cannot succeed (#2295).
_OPEN_PROBE_MAX_TOKENS = OPEN_BYTES_CAP // 4
# A refresh of a kept document written this recently answers with it, so seven clicks (or
# seven spellings of one step range) run one billed read.
REFRESH_MIN_AGE = 5
# A session that ended this recently may still grow: it is neither read from nor kept in the cache.
LIVE_SESSION = datetime.timedelta(minutes=12)  # #699: the merge interval plus two
CACHE_MAX_ENTRIES = 64
# Per home folder, so on the team instance (one HOME for every person) it is shared.
# `AGENTS_CLI_TRAJECTORY_CACHE_MB` overrides it (0 turns the cache off). Cloud Run's disk is
# memory, so there (`K_SERVICE` set) the default is `CLOUD_RUN_CACHE_MAX_BYTES`.
CACHE_MAX_BYTES = 256 * 1024 * 1024
CLOUD_RUN_CACHE_MAX_BYTES = 32 * 1024 * 1024
# The largest document one open returns (the UI downloads it whole); a longer one is cut.
MAX_DOC_BYTES = 16 * 1024 * 1024
# Result bytes read for one query, over its pages.
MAX_RESULT_BYTES = 64 * 1024 * 1024
# A temp file of a killed writer is deleted after this long.
_STALE_TMP_SECONDS = 3600
# Rows written after the summary was read still join the fold, up to this long after its end.
_LIVE_WINDOW = datetime.timedelta(days=1)
# Lookback when a brand-new session has not yet reached the stale MV (`max_staleness = 30m`).
_FRESH_SESSION_LOOKBACK = datetime.timedelta(minutes=35)
_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
_SESSION_ID_RE = re.compile(r"[^\x00-\x1f]{1,512}")
_NOT_FOUND_RE = re.compile(r"not found", re.IGNORECASE)
LANGCHAIN_CLOUD_TRACE_NOTE = (
    "LangChain sessions are read from Cloud Trace: the BigQuery reader folds "
    "ADK rows only (#682 follow-up)."
)


_SUMMARY_SELECT = (
    "SELECT session_id, UNIX_MICROS(MIN(started)) AS started_us, "
    "UNIX_MICROS(MAX(ended)) AS ended_us, SUM(turns) AS turns, "
    "SUM(approx_steps) AS approx_steps, SUM(errors) AS errors, MIN(agent) AS agent, "
    "MIN(user_id) AS user_id, MIN(model) AS model, SUM(in_tokens) AS in_tokens, "
    "SUM(out_tokens) AS out_tokens, MIN_BY(title, started) AS title "
)


@dataclass
class Telemetry:
    """One agent's telemetry dataset (or explicit ATIF-E / 0004-D table/view), and the billing project."""

    billing_project: str
    project: str
    dataset: str
    # Where the dataset lives; every query of it runs there. Set by `ensure_location`.
    location: str | None = None
    agent: str | None = None
    # Explicit 3-part `bq://project.dataset.table_or_view` target (ATIF-E or 0004-D).
    table_name: str | None = None

    def table(self, name: str) -> str:
        return f"`{self.project}.{self.dataset}.{name}`"

    @property
    def dataset_uri(self) -> str:
        return f"bq://{self.project}.{self.dataset}"

    @property
    def uri(self) -> str:
        if self.table_name:
            return f"bq://{self.project}.{self.dataset}.{self.table_name}"
        return self.dataset_uri


@dataclass
class SessionRow:
    """One `trajectory_summaries` session (its day rows summed)."""

    session_id: str
    started_us: int
    ended_us: int
    turns: int
    steps: int
    errors: int
    agent: str | None
    user_id: str | None
    model: str | None
    in_tokens: int
    out_tokens: int
    title: str | None


class OverCap(Exception):
    """A query billed more than the lower cap it was given."""


def bq_param(name: str, param_type: str, value: str) -> dict[str, Any]:
    return {
        "name": name,
        "parameterType": {"type": param_type},
        "parameterValue": {"value": value},
    }


def max_bytes_billed() -> int:
    """The BigQuery scan cap in bytes (`AGENTS_CLI_BQ_MAX_BYTES_BILLED` or 10 GiB)."""
    raw = os.environ.get(MAX_BYTES_BILLED_ENV, "").strip()
    if not raw:
        return MAX_BYTES_BILLED
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{MAX_BYTES_BILLED_ENV} must be a positive integer (bytes), got {raw!r}."
        ) from exc
    if value <= 0:
        raise ValueError(
            f"{MAX_BYTES_BILLED_ENV} must be a positive integer (bytes), got {raw!r}."
        )
    return value


def _resolve_max_bytes(notes: list[str]) -> int | None:
    try:
        return max_bytes_billed()
    except ValueError as exc:
        notes.append(str(exc))
        return None


def run_query(
    client: GcpClient,
    tel: Telemetry,
    *,
    sql: str,
    query_parameters: list[dict[str, Any]],
    notes: list[str],
    max_bytes: int | None = None,
    raise_on_cap: bool = False,
) -> Mapping[str, Any] | None:
    """Run one query with the bytes cap; None (and a note) when it cannot answer.

    Raises `OverCap` instead when `max_bytes` is below the global cap (or `raise_on_cap`
    is set) and the query exceeds it.
    """
    global_cap = _resolve_max_bytes(notes)
    if global_cap is None:
        return None
    cap = global_cap if max_bytes is None else min(max_bytes, global_cap)
    url = f"{BIGQUERY_API_BASE}/projects/{tel.billing_project}/queries"
    body: dict[str, Any] = {
        "query": sql,
        "useLegacySql": False,
        "parameterMode": "NAMED",
        "queryParameters": query_parameters,
        "maximumBytesBilled": str(cap),
        "timeoutMs": 20000,
    }
    if tel.location:
        body["location"] = tel.location
    try:
        resp = client.post_json(tel.billing_project, url, json_body=body)
    except GcpHttpError as exc:
        if exc.status_code == 404 or "Not found" in exc.message:
            if "not found in location" in exc.message.lower():
                # The dataset moved (recreated elsewhere): look its location up again next time.
                (_cache_dir() / f"{_digest(tel.dataset_uri)}.loc").unlink(missing_ok=True)
            if tel.table_name:
                notes.append(
                    f"BigQuery target `{tel.project}.{tel.dataset}.{tel.table_name}` "
                    "is missing a required table or view."
                )
            else:
                agent_arg = tel.agent or "<agent>"
                notes.append(
                    f"BigQuery dataset `{tel.project}.{tel.dataset}` is missing a required "
                    "table or view (`trajectory_summaries` / `atif_events` / `agent_events`). "
                    f"Run `agents-cli observability enable --provision-only --agent {agent_arg} "
                    f"--project {tel.project} --dataset {tel.dataset}` to create them."
                )
            return None
        if "bytes billed" in exc.message.lower():
            if cap < global_cap or raise_on_cap:
                raise OverCap from exc
            notes.append(_cap_exceeded_note(cap))
            return None
        if exc.status_code == 401:
            notes.append(_not_signed_in(tel))
            return None
        if exc.status_code == 403:
            notes.append(_denied(tel))
            return None
        notes.append(f"BigQuery trajectory query failed ({_safe_bq_error(exc)}).")
        return None
    if isinstance(resp, Mapping) and resp.get("jobComplete") is False:
        notes.append("BigQuery trajectory query exceeded 20s timeout.")
        return None
    return resp if isinstance(resp, Mapping) else None


def _format_bytes(n: int) -> str:
    for unit, size in (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if n >= size:
            return f"{n // size} {unit}" if n % size == 0 else f"{n / size:.1f} {unit}"
    return f"{n} bytes"


def _cap_exceeded_note(cap: int) -> str:
    return (
        f"BigQuery scan estimate is over the {_format_bytes(cap)} cap. "
        f"Set {MAX_BYTES_BILLED_ENV} (bytes) to raise it."
    )


def _fallback_window_note(window_label: str, cap: int) -> str:
    return (
        f"Showing the last {window_label}: the requested window's BigQuery scan estimate "
        f"exceeded the {_format_bytes(cap)} cap. "
        f"Set {MAX_BYTES_BILLED_ENV} (bytes) to raise it."
    )


def _safe_bq_error(exc: GcpHttpError) -> str:
    # Avoid "not found" in non-id errors so the Playground does not mistake them for ingestion lag.
    return _NOT_FOUND_RE.sub("missing", exc.message)


def _denied(tel: Telemetry) -> str:
    return (
        f"Cannot read BigQuery dataset `{tel.project}.{tel.dataset}` as project "
        f"'{tel.billing_project}' (grant roles/bigquery.jobUser on '{tel.billing_project}' "
        "and roles/bigquery.dataViewer on the dataset)."
    )


def _not_signed_in(tel: Telemetry) -> str:
    return (
        f"Not signed in to read BigQuery dataset `{tel.project}.{tel.dataset}` as "
        f"project '{tel.billing_project}'. Sign in again."
    )


def bq_auth_error_code(notes: Sequence[str]) -> str | None:
    """Return ``'not_signed_in'`` or ``'forbidden'`` when BigQuery notes report auth failure."""
    for note in notes:
        if note.startswith("Not signed in to read BigQuery dataset "):
            return "not_signed_in"
    for note in notes:
        if note.startswith("Cannot read BigQuery dataset "):
            return "forbidden"
    return None


def ensure_location(client: GcpClient, tel: Telemetry, notes: list[str]) -> bool:
    """Set `tel.location` (kept on disk: a dataset never moves). False when there is no dataset.

    The lookup doubles as the existence check, so a missing dataset costs one free
    metadata call and no query.
    """
    if tel.location:
        return True
    where = _cache_dir() / f"{_digest(tel.dataset_uri)}.loc"
    try:
        tel.location = where.read_text(encoding="utf-8").strip() or None
    except OSError:
        tel.location = None
    if tel.location:
        return True
    url = f"{BIGQUERY_API_BASE}/projects/{tel.project}/datasets/{tel.dataset}"
    try:
        meta = client.get_json(tel.billing_project, url)
    except GcpHttpError as exc:
        if exc.status_code == 401:
            notes.append(_not_signed_in(tel))
        elif exc.status_code == 403:
            notes.append(_denied(tel))
        elif exc.status_code == 404:
            agent_arg = tel.agent or "<agent>"
            notes.append(
                f"BigQuery dataset `{tel.project}.{tel.dataset}` does not exist. "
                f"Run `agents-cli observability enable --provision-only --agent {agent_arg} "
                f"--project {tel.project} --dataset {tel.dataset}` to create it."
            )
        else:
            notes.append(f"BigQuery dataset lookup failed ({_safe_bq_error(exc)}).")
        return False
    location = meta.get("location") if isinstance(meta, Mapping) else None
    if isinstance(location, str) and location:
        tel.location = location
        _write_private(where, location.encode())
    return True


def parse_rows(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Rows of a query response as dicts of the raw cell values (strings, lists or None)."""
    fields = (payload.get("schema") or {}).get("fields")
    names = [str(f.get("name") or f"col_{i}") for i, f in enumerate(fields or [])]
    parsed: list[dict[str, Any]] = []
    for r in payload.get("rows") or []:
        cells: Any = r.get("f") if isinstance(r, dict) else None
        if isinstance(cells, list):
            parsed.append(
                {
                    name: cast("dict[str, Any]", cell).get("v")
                    for name, cell in zip(names, cells, strict=False)
                    if isinstance(cell, dict)
                }
            )
    return parsed


def _query_rows(
    client: GcpClient,
    tel: Telemetry,
    sql: str,
    params: list[dict[str, Any]],
    notes: list[str],
    *,
    cap: int | None = None,
    max_bytes: int | None = None,
    out_of_budget: list[bool] | None = None,
    raise_on_cap: bool = False,
) -> list[dict[str, Any]] | None:
    """All rows of a query (following result pages up to `cap` rows and `MAX_RESULT_BYTES`).

    None as `run_query`. Reaching the byte budget stops the paging and sets `out_of_budget`.
    """
    payload = run_query(
        client,
        tel,
        sql=sql,
        query_parameters=params,
        notes=notes,
        max_bytes=max_bytes,
        raise_on_cap=raise_on_cap,
    )
    if payload is None:
        return None
    rows = parse_rows(payload)
    job = payload.get("jobReference")
    token = payload.get("pageToken")
    read = len(json.dumps(payload.get("rows") or []))
    while token and isinstance(job, Mapping) and (cap is None or len(rows) < cap):
        if read > MAX_RESULT_BYTES:
            if out_of_budget is not None:
                out_of_budget.append(True)
            break
        url = f"{BIGQUERY_API_BASE}/projects/{tel.billing_project}/queries/{job.get('jobId')}"
        query: dict[str, Any] = {"pageToken": token}
        if job.get("location"):
            query["location"] = job["location"]
        try:
            page = client.get_json(tel.billing_project, url, params=query)
        except GcpHttpError as exc:
            notes.append(f"BigQuery result page failed ({_safe_bq_error(exc)}).")
            return None
        if not isinstance(page, Mapping):
            return None
        rows += parse_rows(page)
        read += len(json.dumps(page.get("rows") or []))
        token = page.get("pageToken")
    return rows


def _int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _us_to_dt(us: int) -> datetime.datetime:
    return _EPOCH + datetime.timedelta(microseconds=us)


def _iso(dt: datetime.datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _list_windows(
    since: datetime.datetime, until: datetime.datetime
) -> list[tuple[datetime.datetime, str | None]]:
    span = until - since
    windows: list[tuple[datetime.datetime, str | None]] = [(since, None)]
    for delta, label in _LIST_FALLBACK_WINDOWS:
        if span > delta + _FALLBACK_SLACK:
            windows.append((until - delta, label))
    return windows


def list_sessions(
    client: GcpClient,
    tel: Telemetry,
    *,
    since: datetime.datetime,
    until: datetime.datetime,
    limit: int,
    page_token: str | None,
    search: str | None,
    notes: list[str],
) -> tuple[list[SessionRow], str | None] | None:
    """One page of sessions active in `[since, until)`, newest end first, and the next token.

    The token is `<ended_us>:<session_id>` of the last row (keyset paging).
    """
    cap = _resolve_max_bytes(notes)
    if cap is None or not ensure_location(client, tel, notes):
        return None
    if tel.table_name:
        return _list_explicit_atif_table(
            client,
            tel,
            since=since,
            until=until,
            limit=limit,
            page_token=page_token,
            search=search,
            notes=notes,
            cap=cap,
        )
    summaries = tel.table("trajectory_summaries")
    rest_params = [
        bq_param("to_ts", "TIMESTAMP", _iso(until)),
        bq_param("page_size", "INT64", str(limit + 1)),
    ]
    day_where = ""
    if search:
        # Matches the opening message, or exactly the agent, the user or a session id prefix.
        day_where = (
            " AND (STRPOS(LOWER(title), LOWER(@q)) > 0 OR agent = @q"
            " OR user_id = @q OR STARTS_WITH(session_id, @q))"
        )
        rest_params.append(bq_param("q", "STRING", search))
    having = "MAX(ended) >= @from_ts AND MIN(started) < @to_ts"
    cursor = (page_token or "").partition(":")
    if cursor[0].isdigit() and cursor[2]:
        having += (
            " AND (UNIX_MICROS(MAX(ended)) < @before_us OR "
            "(UNIX_MICROS(MAX(ended)) = @before_us AND session_id < @before_id))"
        )
        rest_params += [
            bq_param("before_us", "INT64", cursor[0]),
            bq_param("before_id", "STRING", cursor[2]),
        ]
    sql = (
        _SUMMARY_SELECT + f"FROM {summaries} "
        # `day` prunes the view's partitions.
        f"WHERE day >= TIMESTAMP_TRUNC(@from_ts, DAY) AND day < @to_ts{day_where} "
        f"GROUP BY session_id HAVING {having} "
        "ORDER BY ended_us DESC, session_id DESC LIMIT @page_size"
    )
    windows = _list_windows(since, until)
    rows: list[dict[str, Any]] | None = None
    shown_label: str | None = None
    for i, (win_since, label) in enumerate(windows):
        params = [bq_param("from_ts", "TIMESTAMP", _iso(win_since)), *rest_params]
        try:
            rows = _query_rows(
                client,
                tel,
                sql,
                params,
                notes,
                raise_on_cap=i + 1 < len(windows),
            )
        except OverCap:
            continue
        shown_label = label
        break
    if rows is None:
        return None
    if shown_label is not None:
        notes.append(_fallback_window_note(shown_label, cap))
    sessions = [_session_row(r) for r in rows]
    page = sessions[:limit]
    token = (
        f"{page[-1].ended_us}:{page[-1].session_id}" if len(sessions) > limit else None
    )
    return page, token


def _session_row(r: Mapping[str, Any]) -> SessionRow:
    raw_title = r.get("title")
    raw_agent = r.get("agent")
    raw_user = r.get("user_id")
    raw_model = r.get("model")
    return SessionRow(
        session_id=str(r.get("session_id") or ""),
        started_us=_int(r.get("started_us")),
        ended_us=_int(r.get("ended_us")),
        turns=_int(r.get("turns")),
        steps=_int(r.get("approx_steps")),
        errors=_int(r.get("errors")),
        agent=raw_agent if isinstance(raw_agent, str) and raw_agent else None,
        user_id=raw_user if isinstance(raw_user, str) and raw_user else None,
        model=raw_model if isinstance(raw_model, str) and raw_model else None,
        in_tokens=_int(r.get("in_tokens")),
        out_tokens=_int(r.get("out_tokens")),
        title=raw_title if isinstance(raw_title, str) and raw_title else None,
    )


def summary_to_trace_row(row: SessionRow) -> dict[str, Any]:
    """A `trace-list/v1` row for one session; the session id opens it."""
    entry: dict[str, Any] = {
        "id": row.session_id,
        "start": _iso(_us_to_dt(row.started_us)),
        "duration_ms": max(0, (row.ended_us - row.started_us) // 1000),
        "status": "error" if row.errors else "ok",
        "source": "deployed",
        "schema_version": ATIF2_SCHEMA_VERSION,
        "session_id": row.session_id,
        "steps": row.steps,
        "turns": row.turns,
        "errors": row.errors,
        "input_tokens": row.in_tokens,
        "output_tokens": row.out_tokens,
    }
    if row.title:
        entry["title"] = row.title[:160]
    if row.model:
        entry["model"] = row.model
    return entry


def open_session(
    client: GcpClient,
    tel: Telemetry,
    session_id: str,
    *,
    agent_name: str,
    notes: list[str],
    now: datetime.datetime | None = None,
    refresh: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    """One session as an ATIF 2.0 document, and whether the dataset answered at all.

    The document is None when the dataset has no such session, has no foldable rows or
    cannot be read (`notes` says why). A session over `MAX_OPEN_STEPS` steps, over
    `MAX_OPEN_ROWS` events or over `MAX_DOC_BYTES` opens truncated, and `notes` says so.
    The summary row is read every time, so the dataset's access check runs even for a
    document served from the cache.

    `refresh` reads again and keeps the fresh result, unless the kept document was written
    under `REFRESH_MIN_AGE` ago (repeated refreshes run one billed read).
    """
    if not _SESSION_ID_RE.fullmatch(session_id):
        notes.append("Invalid session id.")
        return None, False
    global_cap = _resolve_max_bytes(notes)
    if global_cap is None or not ensure_location(client, tel, notes):
        return None, False
    now = now or datetime.datetime.now(tz=datetime.UTC)
    if tel.table_name:
        return _open_explicit_atif_table(
            client,
            tel,
            session_id,
            agent_name=agent_name,
            notes=notes,
            now=now,
            refresh=refresh,
            global_cap=global_cap,
        )
    return _open_atife_session(
        client,
        tel,
        session_id,
        table_name="atif_events",
        agent_name=agent_name,
        has_user_id=True,
        companion_mv="trajectory_summaries",
        notes=notes,
        now=now,
        refresh=refresh,
        global_cap=global_cap,
    )


def _skip_open_probe(row: SessionRow, global_cap: int) -> bool:
    """True when the 50 MiB first try cannot succeed or the cap was raised past 10 GiB."""
    return (
        row.steps > MAX_OPEN_STEPS
        or global_cap > MAX_BYTES_BILLED
        or row.in_tokens + row.out_tokens >= _OPEN_PROBE_MAX_TOKENS
    )


def _stamp_bq_hub_extension(doc: dict[str, Any]) -> None:
    exts = dict(doc.get("extensions") or {})
    hub_meta = dict(exts.get(HUB_EXTENSION) or {})
    hub_meta.setdefault("source", "bigquery")
    hub_meta.setdefault("bigquery_provisioned", True)
    exts[HUB_EXTENSION] = hub_meta
    doc["extensions"] = exts


def _fit_size(doc: dict[str, Any], notes: list[str]) -> None:
    """Cut the steps in halves until the document is within `MAX_DOC_BYTES`."""
    if isinstance(doc.get("steps"), list):
        steps = doc["steps"]
        extra = len(json.dumps(doc.get("extra") or {}))
        if doc.get("extensions"):
            extra += len(json.dumps(doc["extensions"]))
        while len(steps) > 1 and len(json.dumps(steps)) + extra > MAX_DOC_BYTES:
            steps = steps[: len(steps) // 2]
        if len(steps) < len(doc["steps"]):
            doc["steps"] = steps
            if "step_count" in doc:
                doc["step_count"] = len(steps)
            notes.append(
                f"Truncated to the first {len(steps)} steps: the document size is "
                f"limited to {MAX_DOC_BYTES} bytes."
            )
        return
    # ATIF 2.0 bundle: bound total serialized size by trimming root trajectory steps.
    trajs = doc.get("trajectories")
    if isinstance(trajs, list) and trajs and len(json.dumps(doc)) > MAX_DOC_BYTES:
        root = trajs[0]
        if isinstance(root, dict) and isinstance(root.get("steps"), list):
            steps = root["steps"]
            while len(steps) > 1 and len(json.dumps(doc)) > MAX_DOC_BYTES:
                steps = steps[: len(steps) // 2]
                root["steps"] = steps
                root["step_count"] = len(steps)
            notes.append(
                f"Truncated to the first {len(steps)} steps: the document size is "
                f"limited to {MAX_DOC_BYTES} bytes."
            )


def _apply_atif2_pricing(doc: dict[str, Any]) -> None:
    """Populate per-step `cost_usd` and recompute `final_metrics` on an ATIF 2.0 trajectory."""
    steps = doc.get("steps")
    if not isinstance(steps, list):
        return
    traj_model = ((doc.get("agent") or {}).get("model") or {}).get("name")
    traj_day = _parse_utc_day(doc.get("start_time"), 0) if doc.get("start_time") else None
    total_in = 0
    total_out = 0
    total_cache = 0
    total_cache_write = 0
    total_reasoning = 0
    has_in = False
    has_out = False
    has_cache = False
    has_cache_write = False
    has_reasoning = False
    total_cost = 0.0
    priced_steps = 0
    unpriced_steps = 0
    for step in steps:
        if not isinstance(step, dict):
            continue
        metrics = step.get("metrics")
        if not isinstance(metrics, dict):
            continue
        in_tok = _int(metrics.get("input_tokens"))
        out_tok = _int(metrics.get("output_tokens"))
        cache_tok = _int(metrics.get("cache_read_tokens"))
        cache_write_tok = _int(metrics.get("cache_write_tokens"))
        reason_tok = _int(metrics.get("reasoning_tokens"))
        if metrics.get("input_tokens") is not None:
            has_in = True
        if metrics.get("output_tokens") is not None:
            has_out = True
        if metrics.get("cache_read_tokens") is not None:
            has_cache = True
        if metrics.get("cache_write_tokens") is not None:
            has_cache_write = True
        if metrics.get("reasoning_tokens") is not None:
            has_reasoning = True
        total_in += in_tok
        total_out += out_tok
        total_cache += cache_tok
        total_cache_write += cache_write_tok
        total_reasoning += reason_tok
        if isinstance(metrics.get("cost_usd"), int | float):
            total_cost += float(metrics["cost_usd"])
            priced_steps += 1
            continue
        model = ((step.get("model") or {}).get("name") or traj_model or "").strip()
        tok = normalize_usage(metrics, dialect="atif2", model=model)
        if tok is None or not tok.has_tokens:
            continue
        step_day = (
            _parse_utc_day(step.get("start_time"), 0)
            if step.get("start_time")
            else traj_day
        )
        rate = price_of(model, step_day) if (model and step_day is not None) else None
        if rate is None:
            unpriced_steps += 1
            continue
        step_cost = price_usage(tok, rate).total_usd
        metrics["cost_usd"] = step_cost
        total_cost += step_cost
        priced_steps += 1
    fm = dict(doc.get("final_metrics") or {})
    fm["total_steps"] = len(steps)
    if has_in or has_out:
        fm["total_input_tokens"] = total_in
        fm["total_output_tokens"] = total_out
    else:
        fm.pop("total_input_tokens", None)
        fm.pop("total_output_tokens", None)
    if has_cache:
        fm["total_cache_read_tokens"] = total_cache
    else:
        fm.pop("total_cache_read_tokens", None)
    if has_cache_write:
        fm["total_cache_write_tokens"] = total_cache_write
    else:
        fm.pop("total_cache_write_tokens", None)
    if has_reasoning:
        fm["total_reasoning_tokens"] = total_reasoning
    else:
        fm.pop("total_reasoning_tokens", None)
    if priced_steps and not unpriced_steps:
        fm["total_cost_usd"] = total_cost
    else:
        fm.pop("total_cost_usd", None)
    doc["final_metrics"] = fm


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _cache_dir() -> Path:
    return user_cache_root() / "trajectories"


def _cache_file(tel: Telemetry, row: SessionRow, *, flavor: str = "") -> Path:
    key = "\0".join(
        str(part)
        for part in (
            FOLD_VERSION,
            prices_digest(),
            ATIF_SCHEMA_VERSION,
            ATIF2_SCHEMA_VERSION if flavor else "",
            flavor,
            MAX_OPEN_STEPS,
            MAX_OPEN_ROWS,
            MAX_TRUNCATED_ROWS,
            MAX_RESULT_BYTES,
            MAX_DOC_BYTES,
            tel.uri,
            row.session_id,
            row.ended_us,
        )
    )
    return _cache_dir() / f"{_digest(key)}.json"


def _cache_max_bytes() -> int:
    mb = os.environ.get("AGENTS_CLI_TRAJECTORY_CACHE_MB", "")
    if mb.isdigit():
        return int(mb) * 1024 * 1024
    return CLOUD_RUN_CACHE_MAX_BYTES if os.environ.get("K_SERVICE") else CACHE_MAX_BYTES


def _cache_get(path: Path) -> dict[str, Any] | None:
    """The kept `{"doc", "notes"}` of a path, or None for a missing or malformed entry."""
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(entry, dict)
        and isinstance(entry.get("doc"), dict)
        and isinstance(entry.get("notes"), list)
    ):
        _touch_newest(path)  # most recently used survives eviction
        return entry
    return None


def _write_private(path: Path, data: bytes) -> None:
    """Write atomically with mode 0600 in a 0700 folder; a failure just means no cache."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        tmp.replace(path)
    except OSError:
        return


def _cache_put(path: Path, entry: dict[str, Any]) -> None:
    """Keep `entry` for the next open; the cache holds `CACHE_MAX_ENTRIES` and `_cache_max_bytes()`."""
    data = json.dumps(entry).encode()
    limit = _cache_max_bytes()
    if len(data) > limit:
        return
    _write_private(path, data)
    _touch_newest(path)
    try:
        for stale in path.parent.glob("*.tmp"):
            if time.time() - stale.stat().st_mtime > _STALE_TMP_SECONDS:
                stale.unlink(missing_ok=True)
        files = sorted(
            path.parent.glob("*.json"),
            key=lambda p: (_stat_mtime_ns(p), p == path),
            reverse=True,
        )
        total = 0
        for i, f in enumerate(files):
            total += f.stat().st_size
            if i >= CACHE_MAX_ENTRIES or total > limit:
                f.unlink(missing_ok=True)
    except OSError:
        return


def _touch_newest(path: Path) -> None:
    """Stamp `path` strictly newer than siblings so LRU order holds on coarse clocks."""
    try:
        # Coarse kernel inode clocks (e.g. 4ms Linux jiffies) quantize touch()/replace()
        # to the same mtime; an explicit nanosecond utime preserves exact access order.
        newest = max((_stat_mtime_ns(p) for p in path.parent.glob("*.json")), default=0)
        ts_ns = max(time.time_ns(), newest + 1_000)
        os.utime(path, ns=(ts_ns, ts_ns))
    except OSError:
        # Eviction ordering is best-effort; failure must not drop a valid cache entry.
        return


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def series_buckets(
    client: GcpClient,
    tel: Telemetry,
    *,
    start: datetime.datetime,
    until: datetime.datetime,
    bucket_seconds: int,
    notes: list[str],
    offset: int = 0,
) -> dict[int, dict[str, int]] | None:
    """Sums per bucket start (epoch seconds) of the sessions' day rows that began in it.

    Buckets start on the epoch grid shifted by `offset` seconds.
    """
    if _resolve_max_bytes(notes) is None or not ensure_location(client, tel, notes):
        return None
    if tel.table_name:
        return _series_explicit_atif_table(
            client,
            tel,
            start=start,
            until=until,
            bucket_seconds=bucket_seconds,
            notes=notes,
            offset=offset,
        )
    sql = (
        "SELECT DIV(UNIX_SECONDS(started) - @off, @bucket) * @bucket + @off AS bucket_start, "
        "SUM(turns) AS turns, SUM(errors) AS errors, SUM(in_tokens) AS input_tokens, "
        "SUM(out_tokens) AS output_tokens, COUNT(DISTINCT session_id) AS sessions "
        f"FROM {tel.table('trajectory_summaries')} "
        "WHERE day >= TIMESTAMP_TRUNC(@start_ts, DAY) AND day < @end_ts "
        "AND started >= @start_ts AND started < @end_ts "
        "GROUP BY bucket_start ORDER BY bucket_start"
    )
    params = [
        bq_param("start_ts", "TIMESTAMP", _iso(start)),
        bq_param("end_ts", "TIMESTAMP", _iso(until)),
        bq_param("bucket", "INT64", str(bucket_seconds)),
        bq_param("off", "INT64", str(offset)),
    ]
    rows = _query_rows(client, tel, sql, params, notes)
    if rows is None:
        return None
    return {
        _int(r.get("bucket_start")): {
            k: _int(r.get(k))
            for k in ("turns", "errors", "input_tokens", "output_tokens", "sessions")
        }
        for r in rows
    }


@dataclass(frozen=True)
class CostBucket:
    """Priced call totals for one BigQuery series bucket."""

    cost_usd: float
    priced_calls: int
    unpriced_calls: int
    by_model: Mapping[str, float] = field(default_factory=dict)
    cached_tokens: int = 0
    tokens_by_model: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class SeriesCost:
    """Per-bucket cost totals and pricing provenance from BigQuery telemetry."""

    buckets: Mapping[int, CostBucket]
    prices: tuple[Price, ...]
    by_utc_day: Mapping[str, CostBucket] = field(default_factory=dict)
    unpriced_models: tuple[str, ...] = ()
    reported_calls: int = 0


_SERIES_COST_SQL = f"""\
WITH events AS (
  SELECT
    timestamp,
    event_type,
    invocation_id,
    span_id,
    attributes
  FROM {{table}}
  WHERE (
    (event_type = 'LLM_RESPONSE' AND timestamp >= @start_ts AND timestamp < @end_ts)
    OR (
      event_type = 'LLM_REQUEST'
      AND timestamp >= TIMESTAMP_SUB(@start_ts, INTERVAL 10 MINUTE)
      AND timestamp < @end_ts
    )
  )
),
requests AS (
  SELECT
    span_id,
    ANY_VALUE(NULLIF(COALESCE(
      NULLIF(JSON_VALUE(attributes, '$.model_version'), ''),
      NULLIF(JSON_VALUE(attributes, '$.model'), '')
    ), '')) AS model
  FROM events
  WHERE event_type = 'LLM_REQUEST' AND span_id IS NOT NULL
  GROUP BY span_id
),
inv_requests AS (
  SELECT
    invocation_id,
    ANY_VALUE(NULLIF(COALESCE(
      NULLIF(JSON_VALUE(attributes, '$.model_version'), ''),
      NULLIF(JSON_VALUE(attributes, '$.model'), '')
    ), '')) AS model
  FROM events
  WHERE event_type = 'LLM_REQUEST' AND invocation_id IS NOT NULL
  GROUP BY invocation_id
),
responses AS (
  SELECT
    DIV(UNIX_SECONDS(e.timestamp) - @off, @bucket) * @bucket + @off AS bucket_start,
    FORMAT_TIMESTAMP('%Y-%m-%d', e.timestamp, 'UTC') AS utc_day,
    COALESCE(
      NULLIF(JSON_VALUE(e.attributes, '$.model_version'), ''),
      NULLIF(JSON_VALUE(e.attributes, '$.model'), ''),
      r.model,
      ir.model,
      ''
    ) AS model,
    COALESCE(
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.prompt_token_count') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.input_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage.prompt_tokens') AS INT64),
      0
    ) AS prompt_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.tool_use_prompt_token_count') AS INT64), 0) AS tool_use_tokens,
    COALESCE(
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.candidates_token_count') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.output_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage.completion_tokens') AS INT64),
      0
    ) AS candidates_tokens,
    COALESCE(
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.thoughts_token_count') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.output_token_details.reasoning') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage.completion_tokens_details.reasoning_tokens') AS INT64),
      0
    ) AS thoughts_tokens,
    COALESCE(
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.cached_content_token_count') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.cache_read_input_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.input_token_details.cache_read') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage.prompt_tokens_details.cached_tokens') AS INT64),
      0
    ) AS cached_tokens,
    COALESCE(
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.cache_creation_input_tokens') AS INT64),
      SAFE_CAST(JSON_VALUE(e.attributes, '$.usage_metadata.input_token_details.cache_creation') AS INT64),
      0
    ) AS cache_write_tokens,
    (
      JSON_VALUE(e.attributes, '$.usage_metadata.prompt_token_count') IS NULL
      AND JSON_VALUE(e.attributes, '$.usage_metadata.input_tokens') IS NOT NULL
      AND JSON_VALUE(e.attributes, '$.usage_metadata.input_token_details.cache_read') IS NULL
      AND JSON_VALUE(e.attributes, '$.usage_metadata.input_token_details.cache_creation') IS NULL
      AND (
        JSON_VALUE(e.attributes, '$.usage_metadata.cache_read_input_tokens') IS NOT NULL
        OR JSON_VALUE(e.attributes, '$.usage_metadata.cache_creation_input_tokens') IS NOT NULL
        OR LOWER(COALESCE(
          NULLIF(JSON_VALUE(e.attributes, '$.model_version'), ''),
          NULLIF(JSON_VALUE(e.attributes, '$.model'), ''),
          r.model,
          ir.model,
          ''
        )) LIKE 'claude%'
      )
    ) AS is_exclusive_input,
    (JSON_VALUE(e.attributes, '$.usage_metadata.candidates_token_count') IS NOT NULL) AS output_excludes_reasoning
  FROM events e
  LEFT JOIN requests r ON e.span_id = r.span_id
  LEFT JOIN inv_requests ir ON e.invocation_id = ir.invocation_id
  WHERE e.event_type = 'LLM_RESPONSE'
    AND (
      JSON_VALUE(e.attributes, '$.finish_reason') IS NOT NULL
      OR JSON_VALUE(e.attributes, '$.cache_type') IS NOT NULL
      OR (
        JSON_QUERY(e.attributes, '$.usage') IS NOT NULL
        AND JSON_VALUE(e.attributes, '$.usage_metadata.prompt_token_count') IS NULL
      )
    )
)
SELECT
  bucket_start,
  utc_day,
  model,
  (prompt_tokens + tool_use_tokens + IF(is_exclusive_input, cached_tokens + cache_write_tokens, 0)) > {LONG_CONTEXT_OVER_TOKENS} AS long_context,
  SUM(prompt_tokens + tool_use_tokens + IF(is_exclusive_input, cached_tokens + cache_write_tokens, 0)) AS input_tokens,
  SUM(candidates_tokens + IF(output_excludes_reasoning, thoughts_tokens, 0)) AS output_tokens,
  SUM(cached_tokens) AS cached_tokens,
  SUM(cache_write_tokens) AS cache_write_tokens,
  SUM(thoughts_tokens) AS reasoning_tokens,
  COUNT(*) AS calls
FROM responses
GROUP BY bucket_start, utc_day, model, long_context
ORDER BY bucket_start"""


_ATIF_E_SERIES_COST_SQL = f"""\
WITH session_models AS (
  SELECT
    session_id,
    ANY_VALUE(NULLIF(JSON_VALUE(TO_JSON(event.trajectory), '$.agent.model.name'), '')) AS model
  FROM {{table}}
  WHERE timestamp >= TIMESTAMP_SUB(@start_ts, INTERVAL 10 MINUTE)
    AND timestamp < @end_ts
    AND session_id IS NOT NULL
    AND event.trajectory IS NOT NULL
  GROUP BY session_id
),
step_rows AS (
  SELECT
    DIV(UNIX_SECONDS(e.timestamp) - @off, @bucket) * @bucket + @off AS bucket_start,
    FORMAT_TIMESTAMP('%Y-%m-%d', e.timestamp, 'UTC') AS utc_day,
    COALESCE(
      NULLIF(JSON_VALUE(s.step_json, '$.model.name'), ''),
      NULLIF(JSON_VALUE(s.step_json, '$.model_name'), ''),
      sm.model,
      ''
    ) AS model,
    COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.input_tokens') AS INT64), 0) AS input_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.output_tokens') AS INT64), 0) AS output_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.cache_read_tokens') AS INT64), 0) AS cached_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.cache_write_tokens') AS INT64), 0) AS cache_write_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.reasoning_tokens') AS INT64), 0) AS reasoning_tokens,
    SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.cost_usd') AS FLOAT64) AS reported_cost_usd
  FROM {{table}} AS e
  CROSS JOIN UNNEST([TO_JSON(e.event.step)]) AS s(step_json)
  LEFT JOIN session_models AS sm ON e.session_id = sm.session_id
  WHERE e.timestamp >= @start_ts AND e.timestamp < @end_ts
    AND e.event.step IS NOT NULL
    AND (
      COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.input_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.output_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.cache_read_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.cache_write_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.reasoning_tokens') AS INT64), 0) > 0
      OR SAFE_CAST(JSON_VALUE(s.step_json, '$.metrics.cost_usd') AS FLOAT64) IS NOT NULL
    )
)
SELECT
  bucket_start,
  utc_day,
  model,
  input_tokens > {LONG_CONTEXT_OVER_TOKENS} AS long_context,
  SUM(input_tokens) AS input_tokens,
  SUM(output_tokens) AS output_tokens,
  SUM(cached_tokens) AS cached_tokens,
  SUM(cache_write_tokens) AS cache_write_tokens,
  SUM(reasoning_tokens) AS reasoning_tokens,
  SUM(COALESCE(reported_cost_usd, 0.0)) AS reported_cost_usd,
  COUNTIF(reported_cost_usd IS NOT NULL) AS reported_calls,
  COUNT(*) AS calls
FROM step_rows
GROUP BY bucket_start, utc_day, model, long_context, (reported_cost_usd IS NOT NULL)
ORDER BY bucket_start"""

_0004D_STEPS_SERIES_COST_SQL = f"""\
WITH step_rows AS (
  SELECT
    DIV(UNIX_SECONDS(COALESCE(s.start_time, t.start_time, t.end_time)) - @off, @bucket) * @bucket + @off AS bucket_start,
    FORMAT_TIMESTAMP('%Y-%m-%d', COALESCE(s.start_time, t.start_time, t.end_time), 'UTC') AS utc_day,
    COALESCE(
      NULLIF(JSON_VALUE(sj.step_json, '$.model.name'), ''),
      NULLIF(JSON_VALUE(sj.step_json, '$.model_name'), ''),
      NULLIF(JSON_VALUE(TO_JSON(t.agent), '$.model.name'), ''),
      ''
    ) AS model,
    COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.input_tokens') AS INT64), 0) AS input_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.output_tokens') AS INT64), 0) AS output_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.cache_read_tokens') AS INT64), 0) AS cached_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.cache_write_tokens') AS INT64), 0) AS cache_write_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.reasoning_tokens') AS INT64), 0) AS reasoning_tokens,
    SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.cost_usd') AS FLOAT64) AS reported_cost_usd
  FROM {{steps_table}} AS s
  INNER JOIN {{traj_table}} AS t ON s.trajectory_id = t.trajectory_id
  CROSS JOIN UNNEST([TO_JSON(s)]) AS sj(step_json)
  CROSS JOIN UNNEST([TO_JSON(s.metrics)]) AS mj(metrics_json)
  WHERE t.parent_trajectory_id IS NULL
    AND COALESCE(s.start_time, t.start_time, t.end_time) >= @start_ts
    AND COALESCE(s.start_time, t.start_time, t.end_time) < @end_ts
    AND (
      COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.input_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.output_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.cache_read_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.cache_write_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.reasoning_tokens') AS INT64), 0) > 0
      OR SAFE_CAST(JSON_VALUE(mj.metrics_json, '$.cost_usd') AS FLOAT64) IS NOT NULL
    )
)
SELECT
  bucket_start,
  utc_day,
  model,
  input_tokens > {LONG_CONTEXT_OVER_TOKENS} AS long_context,
  SUM(input_tokens) AS input_tokens,
  SUM(output_tokens) AS output_tokens,
  SUM(cached_tokens) AS cached_tokens,
  SUM(cache_write_tokens) AS cache_write_tokens,
  SUM(reasoning_tokens) AS reasoning_tokens,
  SUM(COALESCE(reported_cost_usd, 0.0)) AS reported_cost_usd,
  COUNTIF(reported_cost_usd IS NOT NULL) AS reported_calls,
  COUNT(*) AS calls
FROM step_rows
GROUP BY bucket_start, utc_day, model, long_context, (reported_cost_usd IS NOT NULL)
ORDER BY bucket_start"""

_0004D_TRAJ_SERIES_COST_SQL = """\
WITH traj_rows AS (
  SELECT
    DIV(UNIX_SECONDS(COALESCE(start_time, end_time)) - @off, @bucket) * @bucket + @off AS bucket_start,
    FORMAT_TIMESTAMP('%Y-%m-%d', COALESCE(start_time, end_time), 'UTC') AS utc_day,
    COALESCE(NULLIF(JSON_VALUE(TO_JSON(agent), '$.model.name'), ''), '') AS model,
    COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_input_tokens') AS INT64), 0) AS input_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_output_tokens') AS INT64), 0) AS output_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_cache_read_tokens') AS INT64), 0) AS cached_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_cache_write_tokens') AS INT64), 0) AS cache_write_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_reasoning_tokens') AS INT64), 0) AS reasoning_tokens,
    SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_cost_usd') AS FLOAT64) AS reported_cost_usd
  FROM {table}
  CROSS JOIN UNNEST([TO_JSON(final_metrics)]) AS fj(fm_json)
  WHERE parent_trajectory_id IS NULL
    AND COALESCE(start_time, end_time) >= @start_ts
    AND COALESCE(start_time, end_time) < @end_ts
    AND (
      COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_input_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_output_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_cache_read_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_cache_write_tokens') AS INT64), 0) > 0
      OR COALESCE(SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_reasoning_tokens') AS INT64), 0) > 0
      OR SAFE_CAST(JSON_VALUE(fj.fm_json, '$.total_cost_usd') AS FLOAT64) IS NOT NULL
    )
)
SELECT
  bucket_start,
  utc_day,
  model,
  FALSE AS long_context,
  SUM(input_tokens) AS input_tokens,
  SUM(output_tokens) AS output_tokens,
  SUM(cached_tokens) AS cached_tokens,
  SUM(cache_write_tokens) AS cache_write_tokens,
  SUM(reasoning_tokens) AS reasoning_tokens,
  SUM(COALESCE(reported_cost_usd, 0.0)) AS reported_cost_usd,
  COUNTIF(reported_cost_usd IS NOT NULL) AS reported_calls,
  COUNT(*) AS calls
FROM traj_rows
GROUP BY bucket_start, utc_day, model, long_context, (reported_cost_usd IS NOT NULL)
ORDER BY bucket_start"""


def _series_cost_sql(client: GcpClient, tel: Telemetry, notes: list[str]) -> str | None:
    if not tel.table_name:
        return _SERIES_COST_SQL.format(table=tel.table("agent_events"))
    flavor, _, _ = _detect_table_flavor(client, tel, notes)
    if flavor is None:
        return None
    if flavor == "atif_e":
        return _ATIF_E_SERIES_COST_SQL.format(table=tel.table(tel.table_name))
    if _table_schema_fields(client, tel, "steps", [], optional=True):
        return _0004D_STEPS_SERIES_COST_SQL.format(
            steps_table=tel.table("steps"),
            traj_table=tel.table(tel.table_name),
        )
    return _0004D_TRAJ_SERIES_COST_SQL.format(table=tel.table(tel.table_name))


def series_cost_buckets(
    client: GcpClient,
    tel: Telemetry,
    *,
    start: datetime.datetime,
    until: datetime.datetime,
    bucket_seconds: int,
    notes: list[str],
    offset: int = 0,
) -> SeriesCost | None:
    """Cost per bucket start (epoch seconds) across `agent_events`, ATIF-E, or 0004-D."""
    if not ensure_location(client, tel, notes):
        return None
    sql = _series_cost_sql(client, tel, notes)
    if sql is None:
        return None
    params = [
        bq_param("start_ts", "TIMESTAMP", _iso(start)),
        bq_param("end_ts", "TIMESTAMP", _iso(until)),
        bq_param("bucket", "INT64", str(bucket_seconds)),
        bq_param("off", "INT64", str(offset)),
    ]
    err_notes: list[str] = []
    rows = _query_rows(client, tel, sql, params, err_notes)
    if rows is None:
        if not err_notes:
            target_desc = (
                f"`{tel.project}.{tel.dataset}.{tel.table_name}`"
                if tel.table_name
                else "BigQuery `agent_events` table"
            )
            notes.append(f"Cost unavailable: {target_desc} could not be queried.")
        else:
            notes.append(f"Cost unavailable: {err_notes[0]}")
        return None

    totals: dict[int, list[Any]] = {}
    model_totals: dict[int, dict[str, float]] = {}
    token_model_totals: dict[int, dict[str, int]] = {}
    day_totals: dict[str, list[Any]] = {}
    day_model_totals: dict[str, dict[str, float]] = {}
    day_token_model_totals: dict[str, dict[str, int]] = {}
    prices: list[Price] = []
    unpriced_models: set[str] = set()
    reported_calls_total = 0
    for r in rows:
        bucket_start = _int(r.get("bucket_start"))
        utc_day = _parse_utc_day(r.get("utc_day"), bucket_start)
        day_str = utc_day.isoformat()
        model = str(r.get("model") or "").strip()
        long_context = r.get("long_context") in (True, "true", 1, "1")
        input_tokens = max(0, _int(r.get("input_tokens")))
        output_tokens = max(0, _int(r.get("output_tokens")))
        cached_tokens = max(0, _int(r.get("cached_tokens")))
        cache_write_tokens = max(0, _int(r.get("cache_write_tokens")))
        reasoning_tokens = max(0, _int(r.get("reasoning_tokens")))
        raw_calls = r.get("calls")
        calls = 1 if raw_calls is None else max(0, _int(raw_calls))
        rep_calls = _int(r.get("reported_calls"))
        acc = totals.setdefault(bucket_start, [0.0, 0, 0, 0])
        day_acc = day_totals.setdefault(day_str, [0.0, 0, 0, 0])
        acc[3] += cached_tokens
        day_acc[3] += cached_tokens
        model_key = (normalize_model_name(model) or model) if model else ""
        span_tokens = input_tokens + output_tokens
        if model_key and span_tokens > 0:
            per_tok_model = token_model_totals.setdefault(bucket_start, {})
            per_tok_model[model_key] = per_tok_model.get(model_key, 0) + span_tokens
            per_day_tok_model = day_token_model_totals.setdefault(day_str, {})
            per_day_tok_model[model_key] = (
                per_day_tok_model.get(model_key, 0) + span_tokens
            )
        if rep_calls > 0:
            raw_reported = r.get("reported_cost_usd")
            try:
                call_cost = max(0.0, float(raw_reported or 0.0))
            except (TypeError, ValueError):
                call_cost = 0.0
            reported_calls_total += calls
        else:
            rate = price_of(model, utc_day) if model else None
            if rate is None:
                acc[2] += calls
                day_acc[2] += calls
                if model_key:
                    unpriced_models.add(model_key)
                continue
            usage = TokenUsage.from_inclusive(
                input_tokens,
                output_tokens,
                cached=cached_tokens,
                cache_write=cache_write_tokens,
                reasoning=reasoning_tokens,
            )
            call_cost = price_usage(usage, rate, long_context=long_context).total_usd
            prices.append(rate)
        acc[0] += call_cost
        acc[1] += calls
        day_acc[0] += call_cost
        day_acc[1] += calls
        if model_key and call_cost > 0:
            per_model = model_totals.setdefault(bucket_start, {})
            per_model[model_key] = per_model.get(model_key, 0.0) + call_cost
            per_day_model = day_model_totals.setdefault(day_str, {})
            per_day_model[model_key] = per_day_model.get(model_key, 0.0) + call_cost

    return SeriesCost(
        buckets={
            k: CostBucket(
                cost_usd=v[0],
                priced_calls=v[1],
                unpriced_calls=v[2],
                by_model=model_totals.get(k, {}),
                cached_tokens=v[3],
                tokens_by_model=token_model_totals.get(k, {}),
            )
            for k, v in totals.items()
        },
        prices=tuple(prices),
        by_utc_day={
            d: CostBucket(
                cost_usd=v[0],
                priced_calls=v[1],
                unpriced_calls=v[2],
                by_model=day_model_totals.get(d, {}),
                cached_tokens=v[3],
                tokens_by_model=day_token_model_totals.get(d, {}),
            )
            for d, v in day_totals.items()
        },
        unpriced_models=tuple(sorted(unpriced_models)),
        reported_calls=reported_calls_total,
    )


@dataclass(frozen=True)
class LatencyBucket:
    """Turn latency percentiles and fixed-bound histogram for one BigQuery series bucket."""

    p50_ms: int | None
    p95_ms: int | None
    histogram: LatencyHistogram | None


def _latency_histogram_sql() -> str:
    parts = [f"COUNTIF(duration_ms < {int(LATENCY_BOUNDS_MS[0])})"]
    for lo, hi in itertools.pairwise(LATENCY_BOUNDS_MS):
        parts.append(f"COUNTIF(duration_ms >= {int(lo)} AND duration_ms < {int(hi)})")
    parts.append(f"COUNTIF(duration_ms >= {int(LATENCY_BOUNDS_MS[-1])})")
    return "TO_JSON_STRING([" + ", ".join(parts) + "])"


_SERIES_LATENCY_SQL = f"""\
WITH turn_events AS (
  SELECT
    session_id,
    invocation_id,
    timestamp,
    event_type,
    SAFE_CAST(JSON_VALUE(latency_ms, '$.total_ms') AS FLOAT64) AS total_ms
  FROM {{table}}
  WHERE timestamp >= @start_ts AND timestamp < @end_ts
    AND session_id IS NOT NULL
    AND invocation_id IS NOT NULL
),
turns AS (
  SELECT
    DIV(UNIX_SECONDS(MIN(IF(event_type = 'USER_MESSAGE_RECEIVED', timestamp, NULL))) - @off, @bucket) * @bucket + @off AS bucket_start,
    COALESCE(
      MAX(IF(event_type = 'INVOCATION_COMPLETED' AND total_ms >= 0, total_ms, NULL)),
      GREATEST(0.0, CAST(TIMESTAMP_DIFF(MAX(timestamp), MIN(IF(event_type = 'USER_MESSAGE_RECEIVED', timestamp, NULL)), MILLISECOND) AS FLOAT64))
    ) AS duration_ms
  FROM turn_events
  GROUP BY session_id, invocation_id
  HAVING COUNTIF(event_type = 'USER_MESSAGE_RECEIVED') > 0
)
SELECT
  bucket_start,
  CAST(ROUND(APPROX_QUANTILES(duration_ms, 100)[OFFSET(50)]) AS INT64) AS p50_ms,
  CAST(ROUND(APPROX_QUANTILES(duration_ms, 100)[OFFSET(95)]) AS INT64) AS p95_ms,
  {_latency_histogram_sql()} AS histogram_counts
FROM turns
WHERE bucket_start IS NOT NULL AND duration_ms IS NOT NULL
GROUP BY bucket_start
ORDER BY bucket_start"""


def _optional_non_negative_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip():
        try:
            parsed = int(value.strip())
        except ValueError:
            return None
        return parsed if parsed >= 0 else None
    return None


def _parse_histogram_counts(raw: Any) -> LatencyHistogram | None:
    expected = len(LATENCY_BOUNDS_MS) + 1
    parsed: Any = raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(parsed, list) or len(parsed) != expected:
        return None
    counts: list[int] = []
    for item in parsed:
        count = _optional_non_negative_int(item)
        if count is None:
            return None
        counts.append(count)
    if sum(counts) <= 0:
        return None
    return LatencyHistogram(LATENCY_BOUNDS_MS, tuple(counts))


def series_latency_buckets(
    client: GcpClient,
    tel: Telemetry,
    *,
    start: datetime.datetime,
    until: datetime.datetime,
    bucket_seconds: int,
    notes: list[str],
    offset: int = 0,
) -> dict[int, LatencyBucket] | None:
    """Turn p50, p95 and mergeable latency histogram per bucket from BigQuery `agent_events`."""
    if not ensure_location(client, tel, notes):
        return None
    sql = _SERIES_LATENCY_SQL.format(table=tel.table("agent_events"))
    params = [
        bq_param("start_ts", "TIMESTAMP", _iso(start)),
        bq_param("end_ts", "TIMESTAMP", _iso(until)),
        bq_param("bucket", "INT64", str(bucket_seconds)),
        bq_param("off", "INT64", str(offset)),
    ]
    err_notes: list[str] = []
    rows = _query_rows(client, tel, sql, params, err_notes)
    if rows is None:
        if err_notes:
            notes.append(f"Turn latency unavailable: {err_notes[0]}")
        return None
    out: dict[int, LatencyBucket] = {}
    for r in rows:
        bucket_start = _int(r.get("bucket_start"))
        p50 = _optional_non_negative_int(r.get("p50_ms"))
        p95 = _optional_non_negative_int(r.get("p95_ms"))
        hist = _parse_histogram_counts(r.get("histogram_counts"))
        if p50 is None and p95 is None and hist is None:
            continue
        out[bucket_start] = LatencyBucket(p50_ms=p50, p95_ms=p95, histogram=hist)
    return out


def _parse_utc_day(raw: Any, bucket_start: int) -> datetime.date:
    if isinstance(raw, str) and raw:
        try:
            return datetime.date.fromisoformat(raw[:10])
        except ValueError:
            pass
    return datetime.datetime.fromtimestamp(bucket_start, datetime.UTC).date()


# --- Explicit 3-part `bq://project.dataset.table_or_view` (ATIF-E & 0004-D) -----------

_ATIF_E_OPEN_SQL = """\
SELECT
  COALESCE(type, 'event') AS type,
  session_id,
  COALESCE(trajectory_id, session_id) AS trajectory_id,
  FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%E6SZ', timestamp) AS timestamp,
  TO_JSON_STRING(event) AS event_json
FROM {table}
WHERE timestamp >= @from_ts AND timestamp < @to_ts
  AND session_id = @session_id{user_clause}
ORDER BY timestamp, event.event_id
LIMIT @row_cap"""

_ATIF_E_DIRECT_SUMMARY_SELECT = (
    "SELECT session_id, "
    "UNIX_MICROS(MIN(timestamp)) AS started_us, "
    "UNIX_MICROS(MAX(timestamp)) AS ended_us, "
    "COUNTIF(event.step.source = 'user') AS turns, "
    "COUNTIF(event.step.source IN ('user', 'agent')) AS approx_steps, "
    "COUNTIF(event.step.error IS NOT NULL OR event.action.errored = TRUE) AS errors, "
    "MIN(event.trajectory.agent.name) AS agent, "
    "{user_col} AS user_id, "
    "MIN_BY(event.trajectory.agent.model.name, "
    "IF(event.trajectory.agent.model.name IS NOT NULL, timestamp, NULL)) AS model, "
    "SUM(IFNULL(event.step.metrics.input_tokens, 0)) AS in_tokens, "
    "SUM(IFNULL(event.step.metrics.output_tokens, 0)) AS out_tokens, "
    "MIN_BY(SUBSTR(e.event.step.content[SAFE_OFFSET(0)].text, 1, 300), "
    "IF(e.event.step.source = 'user', e.timestamp, NULL)) AS title "
)

_0004D_LIST_SELECT = (
    "SELECT trajectory_id AS session_id, "
    "UNIX_MICROS(COALESCE(start_time, end_time)) AS started_us, "
    "UNIX_MICROS(end_time) AS ended_us, "
    "COALESCE(step_count, 0) AS turns, "
    "COALESCE(step_count, 0) AS approx_steps, "
    "IF(status IN ('failed', 'cancelled') OR error IS NOT NULL, 1, 0) AS errors, "
    "agent.name AS agent, "
    "CAST(NULL AS STRING) AS user_id, "
    "agent.model.name AS model, "
    "IFNULL(final_metrics.total_input_tokens, 0) AS in_tokens, "
    "IFNULL(final_metrics.total_output_tokens, 0) AS out_tokens, "
    "title "
)


def _table_schema_fields(
    client: GcpClient,
    tel: Telemetry,
    table_name: str,
    notes: list[str],
    *,
    optional: bool = False,
) -> frozenset[str] | None:
    """Free metadata lookup of a BigQuery table/view's top-level column names."""
    url = (
        f"{BIGQUERY_API_BASE}/projects/{tel.project}/datasets/{tel.dataset}"
        f"/tables/{table_name}"
    )
    try:
        meta = client.get_json(tel.billing_project, url)
    except GcpHttpError as exc:
        if optional and exc.status_code == 404:
            return None
        if exc.status_code == 403:
            notes.append(_denied(tel))
        elif exc.status_code == 404:
            notes.append(
                f"BigQuery table or view `{tel.project}.{tel.dataset}.{table_name}` "
                "does not exist."
            )
        else:
            notes.append(f"BigQuery table lookup failed ({_safe_bq_error(exc)}).")
        return None
    fields = (
        ((meta.get("schema") or {}).get("fields") or [])
        if isinstance(meta, Mapping)
        else []
    )
    return frozenset(
        str(f.get("name")) for f in fields if isinstance(f, Mapping) and f.get("name")
    )


def _detect_table_flavor(
    client: GcpClient, tel: Telemetry, notes: list[str]
) -> tuple[str | None, frozenset[str], str | None]:
    """Classify an explicit 3-part BigQuery target as `atif_e` or `atif_0004d`."""
    assert tel.table_name is not None
    fields = _table_schema_fields(client, tel, tel.table_name, notes)
    if fields is None:
        return None, frozenset(), None
    if "event" in fields and "timestamp" in fields:
        mv_name = f"{tel.table_name}_summaries"
        mv_fields = _table_schema_fields(client, tel, mv_name, [], optional=True)
        return "atif_e", fields, mv_name if mv_fields is not None else None
    if "trajectory_id" in fields and "end_time" in fields:
        return "atif_0004d", fields, None
    notes.append(
        f"BigQuery `{tel.project}.{tel.dataset}.{tel.table_name}` does not match "
        "ATIF-E (expected `event` and `timestamp` columns) or 0004-D "
        "(expected `trajectory_id` and `end_time` columns)."
    )
    return None, fields, None


def _list_explicit_atif_table(
    client: GcpClient,
    tel: Telemetry,
    *,
    since: datetime.datetime,
    until: datetime.datetime,
    limit: int,
    page_token: str | None,
    search: str | None,
    notes: list[str],
    cap: int,
) -> tuple[list[SessionRow], str | None] | None:
    flavor, fields, companion_mv = _detect_table_flavor(client, tel, notes)
    if flavor is None:
        return None
    assert tel.table_name is not None
    if flavor == "atif_e":
        if companion_mv is not None:
            return _list_from_summary_mv(
                client,
                tel,
                mv_name=companion_mv,
                since=since,
                until=until,
                limit=limit,
                page_token=page_token,
                search=search,
                notes=notes,
                cap=cap,
            )
        return _list_atife_direct(
            client,
            tel,
            has_user_id="user_id" in fields,
            since=since,
            until=until,
            limit=limit,
            page_token=page_token,
            search=search,
            notes=notes,
            cap=cap,
        )
    return _list_0004d_table(
        client,
        tel,
        since=since,
        until=until,
        limit=limit,
        page_token=page_token,
        search=search,
        notes=notes,
        cap=cap,
    )


def _list_from_summary_mv(
    client: GcpClient,
    tel: Telemetry,
    *,
    mv_name: str,
    since: datetime.datetime,
    until: datetime.datetime,
    limit: int,
    page_token: str | None,
    search: str | None,
    notes: list[str],
    cap: int,
) -> tuple[list[SessionRow], str | None] | None:
    summaries = tel.table(mv_name)
    rest_params = [
        bq_param("to_ts", "TIMESTAMP", _iso(until)),
        bq_param("page_size", "INT64", str(limit + 1)),
    ]
    day_where = ""
    if search:
        day_where = (
            " AND (STRPOS(LOWER(title), LOWER(@q)) > 0 OR agent = @q"
            " OR user_id = @q OR STARTS_WITH(session_id, @q))"
        )
        rest_params.append(bq_param("q", "STRING", search))
    having = "MAX(ended) >= @from_ts AND MIN(started) < @to_ts"
    cursor = (page_token or "").partition(":")
    if cursor[0].isdigit() and cursor[2]:
        having += (
            " AND (UNIX_MICROS(MAX(ended)) < @before_us OR "
            "(UNIX_MICROS(MAX(ended)) = @before_us AND session_id < @before_id))"
        )
        rest_params += [
            bq_param("before_us", "INT64", cursor[0]),
            bq_param("before_id", "STRING", cursor[2]),
        ]
    sql = (
        _SUMMARY_SELECT + f"FROM {summaries} "
        f"WHERE day >= TIMESTAMP_TRUNC(@from_ts, DAY) AND day < @to_ts{day_where} "
        f"GROUP BY session_id HAVING {having} "
        "ORDER BY ended_us DESC, session_id DESC LIMIT @page_size"
    )
    return _run_windowed_list(
        client,
        tel,
        sql=sql,
        rest_params=rest_params,
        since=since,
        until=until,
        limit=limit,
        notes=notes,
        cap=cap,
    )


def _list_atife_direct(
    client: GcpClient,
    tel: Telemetry,
    *,
    has_user_id: bool,
    since: datetime.datetime,
    until: datetime.datetime,
    limit: int,
    page_token: str | None,
    search: str | None,
    notes: list[str],
    cap: int,
) -> tuple[list[SessionRow], str | None] | None:
    assert tel.table_name is not None
    rest_params = [
        bq_param("to_ts", "TIMESTAMP", _iso(until)),
        bq_param("page_size", "INT64", str(limit + 1)),
    ]
    user_col = "MIN(e.user_id)" if has_user_id else "CAST(NULL AS STRING)"
    having_parts = ["MAX(e.timestamp) >= @from_ts", "MIN(e.timestamp) < @to_ts"]
    if search:
        user_match = " OR MIN(e.user_id) = @q" if has_user_id else ""
        having_parts.append(
            "(STRPOS(LOWER(IFNULL(MIN_BY(SUBSTR(e.event.step.content[SAFE_OFFSET(0)].text, 1, 300), "
            "IF(e.event.step.source = 'user', e.timestamp, NULL)), '')), LOWER(@q)) > 0"
            " OR MIN(e.event.trajectory.agent.name) = @q"
            f"{user_match} OR STARTS_WITH(e.session_id, @q))"
        )
        rest_params.append(bq_param("q", "STRING", search))
    cursor = (page_token or "").partition(":")
    if cursor[0].isdigit() and cursor[2]:
        having_parts.append(
            "(UNIX_MICROS(MAX(e.timestamp)) < @before_us OR "
            "(UNIX_MICROS(MAX(e.timestamp)) = @before_us AND e.session_id < @before_id))"
        )
        rest_params += [
            bq_param("before_us", "INT64", cursor[0]),
            bq_param("before_id", "STRING", cursor[2]),
        ]
    sql = (
        _ATIF_E_DIRECT_SUMMARY_SELECT.format(user_col=user_col)
        + f"FROM {tel.table(tel.table_name)} AS e "
        "WHERE e.timestamp >= @from_ts AND e.timestamp < @to_ts AND e.session_id IS NOT NULL "
        f"GROUP BY e.session_id HAVING {' AND '.join(having_parts)} "
        "ORDER BY ended_us DESC, session_id DESC LIMIT @page_size"
    )
    return _run_windowed_list(
        client,
        tel,
        sql=sql,
        rest_params=rest_params,
        since=since,
        until=until,
        limit=limit,
        notes=notes,
        cap=cap,
    )


def _list_0004d_table(
    client: GcpClient,
    tel: Telemetry,
    *,
    since: datetime.datetime,
    until: datetime.datetime,
    limit: int,
    page_token: str | None,
    search: str | None,
    notes: list[str],
    cap: int,
) -> tuple[list[SessionRow], str | None] | None:
    assert tel.table_name is not None
    rest_params = [
        bq_param("to_ts", "TIMESTAMP", _iso(until)),
        bq_param("page_size", "INT64", str(limit + 1)),
    ]
    where_parts = [
        "parent_trajectory_id IS NULL",
        "end_time >= @from_ts",
        "end_time < @to_ts",
    ]
    if search:
        where_parts.append(
            "(STRPOS(LOWER(IFNULL(title, '')), LOWER(@q)) > 0 "
            "OR agent.name = @q OR STARTS_WITH(trajectory_id, @q))"
        )
        rest_params.append(bq_param("q", "STRING", search))
    cursor = (page_token or "").partition(":")
    if cursor[0].isdigit() and cursor[2]:
        where_parts.append(
            "(UNIX_MICROS(end_time) < @before_us OR "
            "(UNIX_MICROS(end_time) = @before_us AND trajectory_id < @before_id))"
        )
        rest_params += [
            bq_param("before_us", "INT64", cursor[0]),
            bq_param("before_id", "STRING", cursor[2]),
        ]
    sql = (
        _0004D_LIST_SELECT + f"FROM {tel.table(tel.table_name)} "
        f"WHERE {' AND '.join(where_parts)} "
        "ORDER BY ended_us DESC, session_id DESC LIMIT @page_size"
    )
    return _run_windowed_list(
        client,
        tel,
        sql=sql,
        rest_params=rest_params,
        since=since,
        until=until,
        limit=limit,
        notes=notes,
        cap=cap,
    )


def _run_windowed_list(
    client: GcpClient,
    tel: Telemetry,
    *,
    sql: str,
    rest_params: list[dict[str, Any]],
    since: datetime.datetime,
    until: datetime.datetime,
    limit: int,
    notes: list[str],
    cap: int,
) -> tuple[list[SessionRow], str | None] | None:
    windows = _list_windows(since, until)
    rows: list[dict[str, Any]] | None = None
    shown_label: str | None = None
    for i, (win_since, label) in enumerate(windows):
        params = [bq_param("from_ts", "TIMESTAMP", _iso(win_since)), *rest_params]
        try:
            rows = _query_rows(
                client,
                tel,
                sql,
                params,
                notes,
                raise_on_cap=i + 1 < len(windows),
            )
        except OverCap:
            continue
        shown_label = label
        break
    if rows is None:
        return None
    if shown_label is not None:
        notes.append(_fallback_window_note(shown_label, cap))
    sessions = [_session_row(r) for r in rows]
    page = sessions[:limit]
    token = (
        f"{page[-1].ended_us}:{page[-1].session_id}" if len(sessions) > limit else None
    )
    return page, token


def _open_explicit_atif_table(
    client: GcpClient,
    tel: Telemetry,
    session_id: str,
    *,
    agent_name: str,
    notes: list[str],
    now: datetime.datetime,
    refresh: bool,
    global_cap: int,
) -> tuple[dict[str, Any] | None, bool]:
    flavor, fields, companion_mv = _detect_table_flavor(client, tel, notes)
    if flavor is None:
        return None, False
    if flavor == "atif_e":
        assert tel.table_name is not None
        return _open_atife_session(
            client,
            tel,
            session_id,
            table_name=tel.table_name,
            agent_name=agent_name,
            has_user_id="user_id" in fields,
            companion_mv=companion_mv,
            notes=notes,
            now=now,
            refresh=refresh,
            global_cap=global_cap,
        )
    return _open_0004d_trajectory(
        client,
        tel,
        session_id,
        agent_name=agent_name,
        notes=notes,
        now=now,
        refresh=refresh,
    )


def _open_atife_session(
    client: GcpClient,
    tel: Telemetry,
    session_id: str,
    *,
    table_name: str,
    agent_name: str,
    has_user_id: bool,
    companion_mv: str | None,
    notes: list[str],
    now: datetime.datetime,
    refresh: bool,
    global_cap: int,
) -> tuple[dict[str, Any] | None, bool]:
    row: SessionRow | None = None
    if companion_mv is not None:
        sql_sum = (
            _SUMMARY_SELECT
            + f"FROM {tel.table(companion_mv)} WHERE session_id = @session_id GROUP BY session_id"
        )
        found = _query_rows(
            client, tel, sql_sum, [bq_param("session_id", "STRING", session_id)], notes
        )
        if found is None:
            return None, False
        if found:
            row = _session_row(found[0])

    if row is None:
        # No MV row (brand-new session or View-only ATIF-E): bound scan window.
        lookback = (
            _FRESH_SESSION_LOOKBACK
            if companion_mv is not None
            else datetime.timedelta(days=30)
        )
        row = SessionRow(
            session_id=session_id,
            started_us=int((now - lookback - _EPOCH).total_seconds() * 1_000_000),
            ended_us=int((now - _EPOCH).total_seconds() * 1_000_000),
            turns=0,
            steps=0,
            errors=0,
            agent=None,
            user_id=None,
            model=None,
            in_tokens=0,
            out_tokens=0,
            title=None,
        )

    live = now - _us_to_dt(row.ended_us) < LIVE_SESSION
    cache_file = _cache_file(tel, row, flavor="atif_e")
    cached = None if live else _cache_get(cache_file)
    if cached is not None:
        written = cached.get("written")
        just_written = (
            isinstance(written, int | float)
            and 0 <= time.time() - written < REFRESH_MIN_AGE
        )
        if not refresh or just_written:
            notes.extend(cached["notes"])
            return cached["doc"], True

    row_cap = MAX_TRUNCATED_ROWS if row.steps > MAX_OPEN_STEPS else MAX_OPEN_ROWS
    first_cap = None if _skip_open_probe(row, global_cap) else OPEN_BYTES_CAP
    user_clause = " AND user_id = @user_id" if (has_user_id and row.user_id) else ""
    sql = _ATIF_E_OPEN_SQL.format(table=tel.table(table_name), user_clause=user_clause)
    params = [
        bq_param("session_id", "STRING", session_id),
        bq_param("from_ts", "TIMESTAMP", _iso(_us_to_dt(row.started_us))),
        bq_param("to_ts", "TIMESTAMP", _iso(_us_to_dt(row.ended_us) + _LIVE_WINDOW)),
        bq_param("row_cap", "INT64", str(row_cap + 1)),
    ]
    if has_user_id and row.user_id:
        params.append(bq_param("user_id", "STRING", row.user_id))

    out_of_budget: list[bool] = []
    fold_notes: list[str] = []
    try:
        raw_rows = _query_rows(
            client,
            tel,
            sql,
            params,
            fold_notes,
            cap=row_cap + 1,
            max_bytes=first_cap,
            out_of_budget=out_of_budget,
        )
    except OverCap:
        raw_rows = _query_rows(
            client,
            tel,
            sql,
            params,
            fold_notes,
            cap=row_cap + 1,
            max_bytes=None,
            out_of_budget=out_of_budget,
        )
    if not raw_rows:
        if cached is not None:
            notes.extend(cached["notes"])
            notes.append(
                f"{' '.join(fold_notes)} Showing the kept trajectory instead.".strip()
            )
            return cached["doc"], True
        notes.extend(fold_notes)
        return None, True

    more_events = len(raw_rows) > row_cap or bool(out_of_budget)
    records: list[dict[str, Any]] = []
    for r in raw_rows[:row_cap]:
        ev_raw = r.get("event_json")
        if not isinstance(ev_raw, str):
            continue
        try:
            ev_obj = json.loads(ev_raw)
        except ValueError:
            continue
        if not isinstance(ev_obj, dict):
            continue
        ev_obj = _clean_bq_event(ev_obj)
        if not ev_obj.get("timestamp") and isinstance(r.get("timestamp"), str):
            ev_obj["timestamp"] = r["timestamp"]
        records.append(
            {
                "type": r.get("type") or "event",
                "session_id": r.get("session_id") or session_id,
                "trajectory_id": r.get("trajectory_id") or session_id,
                "event": ev_obj,
            }
        )
    try:
        consolidated, cons_notes = consolidate_events(
            {"schema_version": ATIF2_SCHEMA_VERSION, "document_type": "events"},
            records,
            label=f"{tel.uri}: ",
        )
        doc = _assemble_wire_document(
            schema_version=ATIF2_SCHEMA_VERSION,
            sessions=consolidated["sessions"],
            trajectories=consolidated["trajectories"],
            steps_by_traj=consolidated["steps_by_traj"],
            extensions=consolidated["extensions"],
        )
    except ValueError as exc:
        notes.append(f"Could not consolidate ATIF-E rows ({exc}).")
        return None, True

    fold_notes.extend(cons_notes)
    if isinstance(doc.get("steps"), list):
        agent_obj = doc.get("agent")
        if isinstance(agent_obj, dict) and agent_obj.get("name") in (None, "", "unknown"):
            agent_obj["name"] = row.agent or agent_name
        steps = doc["steps"]
        if more_events and len(steps) > 1:
            steps = steps[:-1]
        total = len(steps)
        shown = min(total, MAX_OPEN_STEPS)
        if more_events or shown < total:
            if total > MAX_OPEN_STEPS:
                reason = (
                    f"it has more than {MAX_OPEN_STEPS} steps"
                    if more_events
                    else f"it has {total} steps, over {MAX_OPEN_STEPS}"
                )
            else:
                reason = (
                    f"the session has more events than the {len(raw_rows[:row_cap])} read"
                )
            fold_notes.append(f"Truncated to the first {shown} steps: {reason}.")
        doc["steps"] = steps[:shown]
        doc["step_count"] = len(doc["steps"])
        _fit_size(doc, fold_notes)
        _apply_atif2_pricing(doc)
    else:
        if more_events:
            fold_notes.append(
                f"Truncated: the session has more events than the {row_cap} read."
            )
        _fit_size(doc, fold_notes)
    _stamp_bq_hub_extension(doc)
    notes.extend(fold_notes)
    if not live:
        _cache_put(cache_file, {"doc": doc, "notes": fold_notes, "written": time.time()})
    return doc, True


_BQ_KEEP_NULL_KEYS = frozenset({"arguments", "data", "extensions"})


def _drop_struct_nulls(obj: Mapping[str, Any]) -> dict[str, Any]:
    """Omit explicit `null` fields that BigQuery `TO_JSON_STRING(STRUCT(...))` emits."""
    out: dict[str, Any] = {}
    for k, v in obj.items():
        if v is None:
            continue
        if k in _BQ_KEEP_NULL_KEYS:
            out[k] = v
        elif isinstance(v, Mapping):
            out[k] = _drop_struct_nulls(v)
        elif isinstance(v, list):
            out[k] = [
                _drop_struct_nulls(item) if isinstance(item, Mapping) else item
                for item in v
            ]
        else:
            out[k] = v
    return out


def _clean_bq_event(ev: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = _drop_struct_nulls(ev)
    action = cleaned.get("action")
    if isinstance(action, dict) and "duration_ms" in action:
        dur = action.pop("duration_ms")
        if dur is not None:
            metrics = action.get("metrics")
            if not isinstance(metrics, dict):
                metrics = {}
                action["metrics"] = metrics
            metrics.setdefault("duration_ms", dur)
    return cleaned


def _parse_json_cell(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return None
    return raw


def _open_0004d_trajectory(
    client: GcpClient,
    tel: Telemetry,
    trajectory_id: str,
    *,
    agent_name: str,
    notes: list[str],
    now: datetime.datetime,
    refresh: bool,
) -> tuple[dict[str, Any] | None, bool]:
    assert tel.table_name is not None
    t_sql = (
        "SELECT TO_JSON_STRING(t) AS traj_json "
        f"FROM {tel.table(tel.table_name)} AS t "
        "WHERE trajectory_id = @tid LIMIT 1"
    )
    t_rows = _query_rows(
        client, tel, t_sql, [bq_param("tid", "STRING", trajectory_id)], notes
    )
    if t_rows is None:
        return None, False
    if not t_rows:
        return None, True
    traj_obj = _parse_json_cell(t_rows[0].get("traj_json"))
    if not isinstance(traj_obj, dict):
        notes.append(f"Malformed 0004-D trajectory row for '{trajectory_id}'.")
        return None, True

    raw_end = traj_obj.get("end_time")
    end_dt: datetime.datetime | None = None
    if isinstance(raw_end, str) and raw_end:
        try:
            parsed = datetime.datetime.fromisoformat(raw_end.replace("Z", "+00:00"))
            end_dt = parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC)
        except ValueError:
            end_dt = None
    # A trajectory with no end_time (or still running) must never be cached as closed.
    live = (
        end_dt is None
        or traj_obj.get("status") == "running"
        or (now - end_dt < LIVE_SESSION)
    )
    row = SessionRow(
        session_id=trajectory_id,
        started_us=0,
        ended_us=int(((end_dt or _EPOCH) - _EPOCH).total_seconds() * 1_000_000),
        turns=0,
        steps=_int(traj_obj.get("step_count")),
        errors=0,
        agent=None,
        user_id=None,
        model=None,
        in_tokens=0,
        out_tokens=0,
        title=None,
    )
    cache_file = _cache_file(tel, row, flavor="atif_0004d")
    cached = None if live else _cache_get(cache_file)
    if cached is not None:
        written = cached.get("written")
        just_written = (
            isinstance(written, int | float)
            and 0 <= time.time() - written < REFRESH_MIN_AGE
        )
        if not refresh or just_written:
            notes.extend(cached["notes"])
            return cached["doc"], True

    steps_sql = (
        "SELECT TO_JSON_STRING(s) AS step_json "
        f"FROM {tel.table('steps')} AS s "
        "WHERE trajectory_id = @tid ORDER BY step_id LIMIT @step_cap"
    )
    s_rows = _query_rows(
        client,
        tel,
        steps_sql,
        [
            bq_param("tid", "STRING", trajectory_id),
            bq_param("step_cap", "INT64", str(MAX_OPEN_STEPS + 1)),
        ],
        notes,
    )
    if s_rows is None:
        return None, False

    fold_notes: list[str] = []
    truncated = len(s_rows) > MAX_OPEN_STEPS
    steps: list[dict[str, Any]] = []
    steps_by_id: dict[int, dict[str, Any]] = {}
    for r in s_rows[:MAX_OPEN_STEPS]:
        s_obj = _parse_json_cell(r.get("step_json"))
        if not isinstance(s_obj, dict):
            continue
        # Drop SQL warehouse convenience / join columns not in the ATIF Step schema.
        for col in ("session_id", "trajectory_id", "content_text", "content_reasoning"):
            s_obj.pop(col, None)
        steps.append(s_obj)
        sid_num = s_obj.get("step_id")
        if isinstance(sid_num, int):
            steps_by_id[sid_num] = s_obj

    # Attach actions from `<dataset>.actions` if that table exists.
    if steps_by_id and _table_schema_fields(client, tel, "actions", [], optional=True):
        act_sql = (
            "SELECT step_id, TO_JSON_STRING(a) AS action_json "
            f"FROM {tel.table('actions')} AS a "
            "WHERE trajectory_id = @tid AND step_id <= @max_step "
            "ORDER BY step_id, action_id LIMIT @act_cap"
        )
        a_rows = _query_rows(
            client,
            tel,
            act_sql,
            [
                bq_param("tid", "STRING", trajectory_id),
                bq_param("max_step", "INT64", str(max(steps_by_id))),
                bq_param("act_cap", "INT64", str(MAX_OPEN_ROWS)),
            ],
            fold_notes,
        )
        for ar in a_rows or ():
            a_obj = _parse_json_cell(ar.get("action_json"))
            st_num = _int(ar.get("step_id"))
            owner = steps_by_id.get(st_num)
            if isinstance(a_obj, dict) and owner is not None:
                for col in (
                    "session_id",
                    "trajectory_id",
                    "step_id",
                    "action_index",
                    "original_trajectory_id",
                    "output_text",
                ):
                    a_obj.pop(col, None)
                owner.setdefault("actions", []).append(a_obj)

    if truncated:
        fold_notes.append(
            f"Truncated to the first {MAX_OPEN_STEPS} steps: it has more than {MAX_OPEN_STEPS} steps."
        )

    doc: dict[str, Any] = {
        "schema_version": str(traj_obj.get("schema_version") or ATIF2_SCHEMA_VERSION),
        "schema_kind": "trajectory",
        "session_id": str(traj_obj.get("session_id") or trajectory_id),
        "trajectory_id": trajectory_id,
    }
    doc.update(traj_obj)
    if not isinstance(doc.get("agent"), Mapping) or not doc["agent"].get("name"):
        doc["agent"] = {"name": agent_name or "unknown"}
    doc["steps"] = steps
    doc["step_count"] = len(steps)
    _fit_size(doc, fold_notes)
    _stamp_bq_hub_extension(doc)
    notes.extend(fold_notes)
    if not live:
        _cache_put(cache_file, {"doc": doc, "notes": fold_notes, "written": time.time()})
    return doc, True


def _series_explicit_atif_table(
    client: GcpClient,
    tel: Telemetry,
    *,
    start: datetime.datetime,
    until: datetime.datetime,
    bucket_seconds: int,
    notes: list[str],
    offset: int,
) -> dict[int, dict[str, int]] | None:
    flavor, _, companion_mv = _detect_table_flavor(client, tel, notes)
    if flavor is None:
        return None
    assert tel.table_name is not None
    params = [
        bq_param("start_ts", "TIMESTAMP", _iso(start)),
        bq_param("end_ts", "TIMESTAMP", _iso(until)),
        bq_param("bucket", "INT64", str(bucket_seconds)),
        bq_param("off", "INT64", str(offset)),
    ]
    if flavor == "atif_e" and companion_mv is not None:
        sql = (
            "SELECT DIV(UNIX_SECONDS(started) - @off, @bucket) * @bucket + @off AS bucket_start, "
            "SUM(turns) AS turns, SUM(errors) AS errors, SUM(in_tokens) AS input_tokens, "
            "SUM(out_tokens) AS output_tokens, COUNT(DISTINCT session_id) AS sessions "
            f"FROM {tel.table(companion_mv)} "
            "WHERE day >= TIMESTAMP_TRUNC(@start_ts, DAY) AND day < @end_ts "
            "AND started >= @start_ts AND started < @end_ts "
            "GROUP BY bucket_start ORDER BY bucket_start"
        )
    elif flavor == "atif_e":
        sql = (
            "SELECT DIV(UNIX_SECONDS(timestamp) - @off, @bucket) * @bucket + @off AS bucket_start, "
            "COUNTIF(event.step.source = 'user') AS turns, "
            "COUNTIF(event.step.error IS NOT NULL OR event.action.errored = TRUE) AS errors, "
            "SUM(IFNULL(event.step.metrics.input_tokens, 0)) AS input_tokens, "
            "SUM(IFNULL(event.step.metrics.output_tokens, 0)) AS output_tokens, "
            "COUNT(DISTINCT session_id) AS sessions "
            f"FROM {tel.table(tel.table_name)} "
            "WHERE timestamp >= @start_ts AND timestamp < @end_ts AND session_id IS NOT NULL "
            "GROUP BY bucket_start ORDER BY bucket_start"
        )
    else:
        sql = (
            "SELECT DIV(UNIX_SECONDS(COALESCE(start_time, end_time)) - @off, @bucket) * @bucket + @off AS bucket_start, "
            "SUM(IFNULL(step_count, 0)) AS turns, "
            "COUNTIF(status IN ('failed', 'cancelled') OR error IS NOT NULL) AS errors, "
            "SUM(IFNULL(final_metrics.total_input_tokens, 0)) AS input_tokens, "
            "SUM(IFNULL(final_metrics.total_output_tokens, 0)) AS output_tokens, "
            "COUNT(DISTINCT trajectory_id) AS sessions "
            f"FROM {tel.table(tel.table_name)} "
            "WHERE parent_trajectory_id IS NULL "
            "AND COALESCE(start_time, end_time) >= @start_ts "
            "AND COALESCE(start_time, end_time) < @end_ts "
            "GROUP BY bucket_start ORDER BY bucket_start"
        )
    rows = _query_rows(client, tel, sql, params, notes)
    if rows is None:
        return None
    return {
        _int(r.get("bucket_start")): {
            k: _int(r.get(k))
            for k in ("turns", "errors", "input_tokens", "output_tokens", "sessions")
        }
        for r in rows
    }


def __getattr__(name: str) -> Any:
    if name == "PRICES_DIGEST":
        return prices_digest()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
