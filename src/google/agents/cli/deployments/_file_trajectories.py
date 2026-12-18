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

"""Read local ATIF trajectories stored as JSON files directly inside a `file://` folder."""

from __future__ import annotations

import datetime
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from google.agents.cli._json_output import CommandError
from google.agents.cli._trajectory_source import (
    InvalidTrajectorySourceError,
    parse_trajectory_source,
)
from google.agents.cli.deployments._atif import (
    UNREADABLE,
    InvalidTrajectoryError,
    TrajectoryDocument,
    TurnSummary,
    unreadable_reason,
)
from google.agents.cli.deployments._atif2_ndjson import (
    filename_for_trace_id,
    is_trajectory_filename,
    parse_trajectory_bytes,
    trace_id_for_filename,
)
from google.agents.cli.deployments._gcp import ResolvedDeployment

# Cap on files read per trace-series window, matching GCS.
MAX_FILE_OBJECTS = 200
_LIST_MAX_FILES = 500
# Single-trace cap (16 MiB) used for both list and get: local reads are cheap and exported
# sessions can pass 2 MiB, while a cap still keeps an oversized file from stalling the list.
MAX_FILE_BYTES = 16 * 1024 * 1024
_TRACE_LIST_SCHEMA = "trace-list/v1"


@dataclass(frozen=True)
class FileTurns:
    """Turn summaries distilled from local ATIF JSON files within a time window."""

    turns: tuple[TurnSummary, ...]
    complete: bool
    notes: tuple[str, ...] = ()


def list_file_traces(
    *,
    resolved: ResolvedDeployment,
    file_uri: str,
    limit: int,
    since: datetime.datetime | None = None,
    until: datetime.datetime | None = None,
    page_token: str | None = None,
    notes: Sequence[str] = (),
    atif: str = "2",
) -> dict[str, Any]:
    """List ATIF trajectories in `file_uri`, newest first by mtime, as `trace-list/v1`."""
    directory = _parse_file_uri(file_uri)
    all_notes = list(notes)
    files = _list_json_files(directory, all_notes)
    if since is not None or until is not None:
        in_window: list[tuple[int, Path]] = []
        for mtime_ns, path in files:
            updated = _mtime_dt(mtime_ns)
            if since is not None and updated < since:
                continue
            if until is not None and updated >= until:
                continue
            in_window.append((mtime_ns, path))
        files = in_window
    if len(files) > _LIST_MAX_FILES:
        files = files[:_LIST_MAX_FILES]
        all_notes.append(
            f"Showing the newest {_LIST_MAX_FILES} trajectories under {file_uri}; older files were omitted."
        )
    offset = int(page_token) if page_token and page_token.isdigit() else 0
    window = files[offset : offset + limit]
    has_more = offset + limit < len(files)

    traces: list[dict[str, Any]] = []
    for mtime_ns, path in window:
        trace_id = trace_id_for_filename(path.name)
        try:
            raw_doc, parse_notes = _read_trajectory_file(path)
            loaded = TrajectoryDocument.load(
                raw_doc,
                source="file",
                bigquery_provisioned=False,
                target_version=atif,
                reader_notes=parse_notes,
            )
            row = loaded.summary_row(
                trace_id=trace_id,
                source_kind="local",
                fallback_start=_mtime_iso(mtime_ns),
            )
            all_notes.extend(f"{path.name}: {n}" for n in loaded.reader_notes)
            traces.append(row)
        except (OSError, click.ClickException, *UNREADABLE) as exc:
            all_notes.append(f"Skipped {path.name}: {unreadable_reason(exc)}")

    out: dict[str, Any] = {
        "schema": _TRACE_LIST_SCHEMA,
        "agent": resolved.agent,
        "env": resolved.env,
        "source": "file",
        "content_captured": True,
        "bigquery_provisioned": False,
        "location": {"kind": "local", "uri": file_uri},
        "traces": traces,
    }
    if has_more:
        out["next_page_token"] = str(offset + limit)
    if all_notes:
        out["notes"] = all_notes
    return out


def get_file_trace(
    *,
    file_uri: str,
    trace_id: str,
    atif: str = "2",
) -> dict[str, Any]:
    """Read and normalize one ATIF trajectory file directly inside `file_uri`."""
    directory = _parse_file_uri(file_uri)
    path = _safe_trace_path(directory, trace_id, file_uri)
    raw_doc, parse_notes = _read_trajectory_file(path)
    try:
        return TrajectoryDocument.load(
            raw_doc,
            source="file",
            bigquery_provisioned=False,
            target_version=atif,
            reader_notes=parse_notes,
        ).as_dict()
    except InvalidTrajectoryError as exc:
        raise click.ClickException(str(exc)) from exc


def read_file_turns(
    *,
    file_uri: str,
    start: datetime.datetime,
    until: datetime.datetime,
    max_files: int = MAX_FILE_OBJECTS,
) -> FileTurns:
    """Read up to `max_files` trajectories modified in `[start, until]` as `TurnSummary` items."""
    directory = _parse_file_uri(file_uri)
    read_notes: list[str] = []
    files = _list_json_files(directory, read_notes)
    in_window: list[tuple[datetime.datetime, Path]] = []
    for mtime_ns, path in files:
        updated = _mtime_dt(mtime_ns)
        if updated < start or updated > until:
            continue
        in_window.append((updated, path))

    complete = len(in_window) <= max_files
    if not complete:
        read_notes.append(
            f"Read the newest {max_files} of {len(in_window)} trajectories under "
            f"{file_uri}; earlier buckets undercount."
        )

    turns: list[TurnSummary] = []
    for updated, path in in_window[:max_files]:
        try:
            raw, parse_notes = _read_trajectory_file(path)
            doc = TrajectoryDocument.load(
                raw,
                source="file",
                bigquery_provisioned=False,
                target_version="1",
                reader_notes=parse_notes,
            )
            turn = doc.turn_summary(fallback_time=updated)
        except (OSError, click.ClickException, *UNREADABLE) as exc:
            read_notes.append(f"Skipped {path.name}: {unreadable_reason(exc)}")
            continue
        if turn is not None:
            turns.append(turn)

    return FileTurns(turns=tuple(turns), complete=complete, notes=tuple(read_notes))


def _parse_file_uri(file_uri: str) -> Path:
    try:
        parsed = parse_trajectory_source(file_uri)
    except InvalidTrajectorySourceError as exc:
        raise click.ClickException(f"{exc} Got '{file_uri}'.") from exc
    if parsed.kind != "file" or not parsed.path:
        raise click.ClickException(
            f"A file:// trajectories value must be file:///ABSOLUTE/DIR. Got '{file_uri}'."
        )
    return Path(parsed.path)


def _list_json_files(
    directory: Path,
    notes: list[str],
    *,
    max_files: int | None = None,
) -> list[tuple[int, Path]]:
    try:
        root_resolved = directory.resolve()
        with os.scandir(directory) as it:
            entries = list(it)
    except FileNotFoundError:
        notes.append(f"Trajectories folder not found: {directory}.")
        return []
    except OSError as exc:
        raise click.ClickException(
            f"Could not read trajectories folder {directory}: {exc.strerror or exc}"
        ) from exc

    found: list[tuple[int, Path]] = []
    for entry in entries:
        name = entry.name
        if not is_trajectory_filename(name):
            continue
        try:
            if not entry.is_file():
                continue
            path = Path(entry.path)
            # A symlink could point the hub at any file on the disk.
            if path.resolve().parent != root_resolved:
                continue
            found.append((entry.stat().st_mtime_ns, path))
        except OSError:
            continue  # removed while listing
    found.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    return found[:max_files] if max_files is not None else found


def _safe_trace_path(directory: Path, trace_id: str, file_uri: str) -> Path:
    if (
        not trace_id
        or trace_id in (".", "..")
        or ".." in trace_id
        or "/" in trace_id
        or "\\" in trace_id
        or "\x00" in trace_id
        or os.sep in trace_id
        or (os.altsep is not None and os.altsep in trace_id)
    ):
        raise CommandError("bad_param", f"Invalid trace id '{trace_id}'.")
    filename = filename_for_trace_id(trace_id)
    if filename.endswith(".meta.json"):
        raise CommandError("bad_param", f"Invalid trace id '{trace_id}'.")
    candidate = directory / filename
    try:
        root_resolved = directory.resolve()
        resolved = candidate.resolve()
    except OSError as exc:
        raise CommandError(
            "not_found",
            f"Trajectory '{trace_id}' not found under {file_uri}.",
        ) from exc
    if resolved.parent != root_resolved or resolved.name != filename:
        raise CommandError("bad_param", f"Invalid trace id '{trace_id}'.")
    if not candidate.is_file():
        raise CommandError(
            "not_found",
            f"Trajectory '{trace_id}' not found under {file_uri}.",
        )
    return candidate


def _read_trajectory_file(path: Path) -> tuple[dict[str, Any], tuple[str, ...]]:
    limit = MAX_FILE_BYTES
    limit_label = (
        f"{limit // (1024 * 1024)} MiB"
        if limit >= 1024 * 1024 and limit % (1024 * 1024) == 0
        else f"{limit} bytes"
    )
    try:
        size = path.stat().st_size
        if size > limit:
            raise click.ClickException(
                f"{path.name} is {size} bytes, over the {limit_label} limit."
            )
        with path.open("rb") as f:
            raw = f.read(limit + 1)
    except OSError as exc:
        raise click.ClickException(f"{path.name}: {exc.strerror or exc}") from exc
    if len(raw) > limit:
        raise click.ClickException(f"{path.name} exceeds the {limit_label} limit.")
    try:
        return parse_trajectory_bytes(raw, source_label=path.name)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def _mtime_dt(mtime_ns: int) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=datetime.UTC)


def _mtime_iso(mtime_ns: int) -> str:
    return _mtime_dt(mtime_ns).isoformat().replace("+00:00", "Z")
