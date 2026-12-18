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

"""Traces of the local environment: `<repo>/artifacts/agent_events/*.jsonl`.

Local ADK runs (the hub Playground, `agents-cli run`) append BigQuery Agent
Analytics rows to one file per session (writer: `hub/runtime/local/child/
_acc_agent_events.py`). The list reads each file once for counts, with the same
rules as the `trajectory_summaries` view, and never folds; opening one folds
that file with `agent_events_to_atif`.

- Files are newest first by modification time, paged by `<mtime_ns>:<file name>`.
- The session id comes from the rows: a file name is only a sanitized form of it.
- A line that does not parse is skipped and noted. A last line with no newline
  is a row still being written and is skipped quietly.
- Only ADK files are counted right: LangChain rows (no `event_id`, other turn and
  token fields) list with zero turns, steps and tokens, while opening them folds fine.
- `env=local` reads the machine's disk, so it is refused on the team instance.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import click

from google.agents.cli.extension._hook_dispatch import HOST_ENV

from ._agent_events_atif import (
    DIRECT_ERROR_EVENT_TYPES,
    FALLBACK_ERROR_EVENT_TYPES,
    fold_tree,
    timestamp_of,
)
from ._atif import ATIF_SCHEMA_VERSION, TrajectoryDocument
from ._atif2 import ATIF2_SCHEMA_VERSION, Child
from ._atif2_ndjson import is_atif_ndjson_head, parse_trajectory_bytes
from .pricing import TokenUsage, normalize_usage, price_of

LOCAL_ENV = "local"
EVENTS_SUBDIR = ("artifacts", "agent_events")
# Files read for one list page, past the rows wanted: unreadable files do not fill a page.
EXTRA_FILES_READ = 100
# Rows read from the head of a file to find its session id.
HEAD_SCAN_ROWS = 50
# Files whose head is read to find a session by its rows.
MAX_HEAD_SCANS = 500
# A larger file is not read: the list would stall and the fold would hold it all in memory.
MAX_FILE_BYTES = 64 * 1024 * 1024
# Cap for ATIF NDJSON files in local artifacts, matching GCS/file:// single-trace cap.
MAX_ATIF_NDJSON_BYTES = 16 * 1024 * 1024
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_ERRORS = DIRECT_ERROR_EVENT_TYPES
_FALLBACK_ERRORS = FALLBACK_ERROR_EVENT_TYPES


def require_local_hub() -> None:
    """Refuse on the team instance: its disk holds no one's local runs, and any member could ask."""
    if os.environ.get(HOST_ENV) == "remote":
        raise click.ClickException("Local traces are read only on a local hub.")


def events_dir(repo_root: Path) -> Path:
    return repo_root.joinpath(*EVENTS_SUBDIR)


@dataclass(frozen=True)
class CallUsage:
    """Token counts and model of one terminal `LLM_RESPONSE` row for cost estimation."""

    utc_day: datetime.date
    model: str | None
    prompt: int
    tool_use: int
    output: int
    cached: int
    reasoning: int
    span_id: str | None = None
    cache_write: int = 0

    def to_token_usage(self) -> TokenUsage:
        return TokenUsage.from_inclusive(
            self.prompt,
            self.output,
            cached=self.cached,
            cache_write=self.cache_write,
            reasoning=self.reasoning,
            tool_use=self.tool_use,
        )


@dataclass
class _Turn:
    start: datetime.datetime
    end: datetime.datetime
    error: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int | None = None
    calls: list[CallUsage] = field(default_factory=list)


@dataclass
class FileSummary:
    """What one file holds, from one pass over its lines."""

    path: Path
    session_id: str
    start: datetime.datetime
    end: datetime.datetime
    turns: list[_Turn]
    steps: int = 0
    errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    title: str | None = None
    model: str | None = None
    schema_version: str = ATIF_SCHEMA_VERSION
    notes: list[str] = field(default_factory=list)


def _iter_rows(path: Path, bad: list[int]):
    """The file's rows one line at a time; `bad[0]` counts lines that are not JSON objects."""
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"{path.name} is over {MAX_FILE_BYTES // 2**20} MiB")
    with path.open("rb") as f:
        for line in f:
            if not line.endswith(b"\n"):
                break  # a row being written
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                row = None
            if isinstance(row, dict):
                yield row
            else:
                bad[0] += 1


def _bad_note(path: Path, bad: list[int]) -> list[str]:
    return [f"Skipped {bad[0]} unreadable line(s) in {path.name}."] if bad[0] else []


def read_rows(path: Path, notes: list[str]) -> list[dict[str, Any]]:
    """The file's rows; lines that are not JSON objects are skipped with a note."""
    bad = [0]
    rows = list(_iter_rows(path, bad))
    notes.extend(_bad_note(path, bad))
    return rows


def _is_atif_ndjson_file(path: Path) -> bool:
    """True when line 1 (up to `MAX_ATIF_NDJSON_BYTES`) is an ATIF v2.0 `meta` header."""
    try:
        with path.open("rb") as f:
            for _ in range(5):
                line = f.readline(MAX_ATIF_NDJSON_BYTES + 1)
                if not line:
                    return False
                if len(line) > MAX_ATIF_NDJSON_BYTES:
                    return False
                if line.strip():
                    return is_atif_ndjson_head(line)
    except OSError:
        return False
    return False


def _read_atif_ndjson_bytes(path: Path) -> bytes:
    """Bounded read of an ATIF NDJSON file without a stat-then-read race."""
    with path.open("rb") as f:
        raw = f.read(MAX_ATIF_NDJSON_BYTES + 1)
    if len(raw) > MAX_ATIF_NDJSON_BYTES:
        raise ValueError(f"{path.name} is over {MAX_ATIF_NDJSON_BYTES // 2**20} MiB")
    return raw


def _summarize_atif_ndjson(path: Path) -> FileSummary:
    raw_doc, parse_notes = parse_trajectory_bytes(
        _read_atif_ndjson_bytes(path), source_label=path.name
    )
    loaded = TrajectoryDocument.load(
        raw_doc,
        source="local",
        bigquery_provisioned=False,
        target_version="2",
        reader_notes=parse_notes,
    )
    mtime_dt = datetime.datetime.fromtimestamp(path.stat().st_mtime, tz=datetime.UTC)
    row = loaded.summary_row(
        trace_id=path.name,
        source_kind="local",
        fallback_start=_iso(mtime_dt),
    )
    session_id = str(row.get("session_id") or row.get("id") or "")
    if not session_id:
        raise ValueError(f"{path.name} has no session_id")
    start = timestamp_of(str(row["start"]))
    dur_ms = max(0, int(row.get("duration_ms") or 0))
    end = start + datetime.timedelta(milliseconds=dur_ms)
    has_err = row.get("status") == "error"
    turn = _Turn(
        start=start,
        end=end,
        error=has_err,
        input_tokens=_count(row.get("input_tokens")),
        output_tokens=_count(row.get("output_tokens")),
    )
    return FileSummary(
        path=path,
        session_id=session_id,
        start=start,
        end=end,
        turns=[turn],
        steps=_count(row.get("steps")),
        errors=1 if has_err else 0,
        input_tokens=_count(row.get("input_tokens")),
        output_tokens=_count(row.get("output_tokens")),
        title=row.get("title") if isinstance(row.get("title"), str) else None,
        model=row.get("model") if isinstance(row.get("model"), str) else None,
        schema_version=loaded.schema_version,
        notes=list(loaded.reader_notes),
    )


def summarize(path: Path) -> FileSummary:
    """One pass over the rows; ValueError when the file holds no session."""
    if _is_atif_ndjson_file(path):
        return _summarize_atif_ndjson(path)
    bad = [0]
    session_id: str | None = None
    seen: set[str] = set()
    turns: dict[Any, _Turn] = {}
    span_models: dict[str, str] = {}
    inv_models: dict[str, str] = {}
    explicit_error_invs: set[Any] = set()
    fallback_error_invs: set[Any] = set()
    out = FileSummary(path, "", _EPOCH, _EPOCH, [])
    first: datetime.datetime | None = None
    last: datetime.datetime | None = None
    for row in _iter_rows(path, bad):
        sid = row.get("session_id")
        if not isinstance(sid, str) or not sid:
            continue
        if session_id is None:
            session_id = sid
        elif sid != session_id:
            continue
        try:
            ts = timestamp_of(row["timestamp"])
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        # An at-least-once write retry repeats a row: the fold drops it too.
        event_id = row.get("event_id")
        if isinstance(event_id, str) and event_id:
            if event_id in seen:
                continue
            seen.add(event_id)
        first = ts if first is None or ts < first else first
        last = ts if last is None or ts > last else last
        kind = row.get("event_type")
        inv = row.get("invocation_id")
        inv = inv if isinstance(inv, str) else None
        if kind == "USER_MESSAGE_RECEIVED":
            out.steps += 1
            if inv not in turns:
                turns[inv] = _Turn(ts, ts)
                if out.title is None:
                    out.title = _title(row)
        turn = turns.get(inv)
        if turn is not None:
            turn.end = max(turn.end, ts)
        if kind in _ERRORS:
            out.errors += 1
            explicit_error_invs.add(inv)
            if turn is not None:
                turn.error = True
        elif kind in _FALLBACK_ERRORS:
            fallback_error_invs.add(inv)
            if turn is not None:
                turn.error = True
        elif kind == "LLM_REQUEST":
            attrs = _json_dict(row.get("attributes"))
            req_model = _non_empty_str(attrs.get("model_version")) or _non_empty_str(
                attrs.get("model")
            )
            if req_model:
                if out.model is None:
                    out.model = req_model
                req_span_id = _non_empty_str(row.get("span_id"))
                if req_span_id is not None:
                    span_models[req_span_id] = req_model
                if inv is not None and inv not in inv_models:
                    inv_models[inv] = req_model
        elif kind == "LLM_RESPONSE":
            attrs = _json_dict(row.get("attributes"))
            if attrs.get("finish_reason") is None and attrs.get("cache_type") is None:
                continue  # a streamed chunk: the terminal row carries the totals
            out.steps += 1
            usage_meta = attrs.get("usage_metadata")
            usage_payload = (
                usage_meta
                if isinstance(usage_meta, dict) and usage_meta
                else (attrs.get("usage") if isinstance(attrs.get("usage"), dict) else {})
            )
            content = _json_dict(row.get("content"))
            span_id = _non_empty_str(row.get("span_id"))
            resp_model = (
                _non_empty_str(attrs.get("model_version"))
                or _non_empty_str(attrs.get("model"))
                or _non_empty_str(content.get("model_version"))
                or (span_models.get(span_id) if span_id is not None else None)
                or (inv_models.get(inv) if inv is not None else None)
            )
            if resp_model is not None:
                if out.model is None:
                    out.model = resp_model
                if inv is not None and inv not in inv_models:
                    inv_models[inv] = resp_model
            tok = normalize_usage(usage_payload, dialect="auto", model=resp_model)
            if tok is None:
                tok = TokenUsage()
            prompt_without_tool = tok.total_input - tok.tool_use_input
            tout = tok.total_output
            out.input_tokens += tok.total_input
            out.output_tokens += tout
            if turn is not None:
                turn.input_tokens += tok.total_input
                turn.output_tokens += tout
                turn.cached_tokens = (turn.cached_tokens or 0) + tok.cache_read
                turn.calls.append(
                    CallUsage(
                        utc_day=ts.astimezone(datetime.UTC).date(),
                        model=resp_model,
                        prompt=prompt_without_tool,
                        tool_use=tok.tool_use_input,
                        output=tout,
                        cached=tok.cache_read,
                        reasoning=tok.reasoning,
                        span_id=span_id,
                        cache_write=tok.cache_write,
                    )
                )
    if session_id is None or first is None or last is None:
        raise ValueError(f"{path.name} has no rows with a session_id")
    # Count invocations that only logged NODE_ERROR / AGENT_ERROR without duplicating LLM/TOOL/INVOCATION_ERROR.
    out.errors += len(fallback_error_invs - explicit_error_invs)
    for inv_key, turn in turns.items():
        inv_fallback = (
            inv_models.get(inv_key) if isinstance(inv_key, str) else None
        ) or out.model
        if span_models or inv_fallback:
            turn.calls = [
                replace(
                    c,
                    model=(
                        span_models.get(c.span_id)
                        if c.span_id is not None and c.span_id in span_models
                        else inv_fallback
                    ),
                )
                if c.model is None
                and (
                    (c.span_id is not None and c.span_id in span_models)
                    or inv_fallback is not None
                )
                else c
                for c in turn.calls
            ]
    out.session_id, out.start, out.end = session_id, first, last
    out.turns = list(turns.values())
    out.notes = _bad_note(path, bad)
    return out


_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _title(row: dict[str, Any]) -> str | None:
    content = row.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return None
    text = content.get("text_summary") if isinstance(content, dict) else None
    return text[:300] if isinstance(text, str) and text else None


def _count(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _iso(moment: datetime.datetime) -> str:
    return moment.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")


def _row(s: FileSummary, *, atif: str = "2") -> dict[str, Any]:
    schema_version = s.schema_version
    if atif == "2" and not schema_version.startswith("ATIF-v2."):
        schema_version = ATIF2_SCHEMA_VERSION
    entry: dict[str, Any] = {
        "id": s.session_id,
        "start": _iso(s.start),
        "duration_ms": max(0, int((s.end - s.start).total_seconds() * 1000)),
        "status": "error" if s.errors else "ok",
        "source": "local",
        "schema_version": schema_version,
        "session_id": s.session_id,
        "steps": s.steps,
        "turns": len(s.turns),
        "errors": s.errors,
        "input_tokens": s.input_tokens,
        "output_tokens": s.output_tokens,
    }
    if s.title:
        entry["title"] = s.title[:160]
    if s.model:
        entry["model"] = s.model
    return entry


def _files(directory: Path, notes: list[str]) -> list[tuple[int, str]]:
    """`(mtime_ns, name)` of each session file, newest first."""
    found: list[tuple[int, str]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if not entry.name.endswith(".jsonl"):
                    continue
                try:
                    if entry.is_file():
                        found.append((entry.stat().st_mtime_ns, entry.name))
                except OSError:
                    continue  # removed while listing
    except FileNotFoundError:
        return []
    except OSError as exc:
        notes.append(f"Could not read {directory}: {exc.strerror or exc}.")
        return []
    found.sort(reverse=True)
    return found


def _mtime_bound(value: str | None, flag: str, notes: list[str]) -> int | None:
    if not value:
        return None
    try:
        return int(timestamp_of(value.replace("Z", "+00:00")).timestamp() * 1e9)
    except (ValueError, OverflowError, OSError):
        notes.append(f"{flag} '{value}' is not ISO-8601; it is ignored.")
        return None


def list_local_traces(
    repo_root: Path,
    *,
    agent: str,
    limit: int,
    page_token: str | None = None,
    since: str | None = None,
    until: str | None = None,
    notes: list[str] | None = None,
    atif: str = "2",
) -> dict[str, Any]:
    """A `trace-list/v1` document of the sessions on disk, newest first."""
    notes = [] if notes is None else notes
    directory = events_dir(repo_root)
    after = _page_after(page_token, notes)
    lo, hi = _mtime_bound(since, "since", notes), _mtime_bound(until, "until", notes)
    rows: list[dict[str, Any]] = []
    examined = 0
    next_token = None
    rows_last = (0, "")
    skipped: list[str] = []
    for mtime, name in _files(directory, notes):
        if (
            (after is not None and (mtime, name) >= after)
            or (lo is not None and mtime < lo)
            or (hi is not None and mtime >= hi)
        ):
            continue
        if len(rows) >= limit or examined >= limit + EXTRA_FILES_READ:
            next_token = f"{rows_last[0]}:{rows_last[1]}"
            break
        examined += 1
        rows_last = (mtime, name)
        try:
            summary = summarize(directory / name)
        except (OSError, ValueError) as exc:
            skipped.append(f"Skipped {name}: {exc}.")
            continue
        notes.extend(summary.notes)
        rows.append(_row(summary, atif=atif))
    notes.extend(skipped)
    doc: dict[str, Any] = {
        "schema": "trace-list/v1",
        "agent": agent,
        "env": LOCAL_ENV,
        "source": "local",
        # Local runs always capture content: a title is missing only for a file with no user row.
        "content_captured": True,
        "bigquery_provisioned": False,
        "location": {"kind": "local", "uri": "/".join(EVENTS_SUBDIR)},
        "traces": rows,
    }
    if next_token:
        doc["next_page_token"] = next_token
    if notes:
        doc["notes"] = notes
    return doc


def _page_after(token: str | None, notes: list[str]) -> tuple[int, str] | None:
    if not token:
        return None
    stamp, _, name = token.partition(":")
    if stamp.isdigit() and name:
        return int(stamp), name
    notes.append("The page token is not one this list made; it starts from the newest.")
    return None


def _stem(session_id: str) -> str:
    """The writer's file stem for a session id (`_file_stem` in the child module)."""
    safe = _UNSAFE.sub("_", session_id)
    if safe == session_id and session_id and len(session_id) <= 200:
        return session_id
    digest = hashlib.sha1(session_id.encode(), usedforsecurity=False).hexdigest()[:8]
    return f"{safe[:200] or 'unknown'}-{digest}"


def _first_session(path: Path) -> str | None:
    """First `session_id` (or `trajectory_id` for ATIF NDJSON with omitted `session_id`)."""
    is_atif = False
    fallback_tid: str | None = None
    try:
        with path.open("rb") as f:
            for idx, line in zip(range(HEAD_SCAN_ROWS), f, strict=False):
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(row, dict):
                    continue
                if idx == 0 and is_atif_ndjson_head(line):
                    is_atif = True
                    if row.get("type") == "meta":
                        continue
                sid = row.get("session_id")
                if isinstance(sid, str) and sid:
                    return sid
                if is_atif and fallback_tid is None:
                    tid = row.get("trajectory_id")
                    if isinstance(tid, str) and tid:
                        fallback_tid = tid
    except OSError:
        return None
    return fallback_tid


def find_session_file(repo_root: Path, session_id: str) -> Path | None:
    """The file whose rows name `session_id`: the writer's name first, then a scan."""
    directory = events_dir(repo_root)
    guess = directory / f"{_stem(session_id)}.jsonl"
    if guess.is_file() and _first_session(guess) == session_id:
        return guess
    notes: list[str] = []
    for _, name in _files(directory, notes)[:MAX_HEAD_SCANS]:
        if _first_session(directory / name) == session_id:
            return directory / name
    return None


def open_local_tree(
    repo_root: Path, session_id: str, *, agent: str | None, link: bool = True
) -> tuple[dict[str, Any], list[Child], list[str]] | None:
    """The session's ATIF document (1.8 for `agent_events`, 2.0 for ATIF NDJSON), children, and notes.

    None with no such file. Raises ValueError (or OSError) when the file holds nothing foldable.
    """
    path = find_session_file(repo_root, session_id)
    if path is None:
        return None
    if _is_atif_ndjson_file(path):
        wire_doc, parse_notes = parse_trajectory_bytes(
            _read_atif_ndjson_bytes(path), source_label=path.name
        )
        return wire_doc, [], list(parse_notes)
    notes: list[str] = []
    doc, children = fold_tree(
        read_rows(path, notes),
        session_id=session_id,
        agent_name=agent,
        link=link,
        prices=price_of,
    )
    return doc, children, notes


def recent_summaries(
    repo_root: Path, since: datetime.datetime, max_files: int, notes: list[str]
) -> tuple[list[FileSummary], bool]:
    """Summaries of the files written since `since`, newest first, and whether none were left out."""
    directory = events_dir(repo_root)
    names = [n for m, n in _files(directory, notes) if m >= since.timestamp() * 1e9]
    out: list[FileSummary] = []
    for name in names[:max_files]:
        try:
            out.append(summarize(directory / name))
        except (OSError, ValueError) as exc:
            notes.append(f"Skipped {name}: {exc}.")
    return out, len(names) <= max_files
