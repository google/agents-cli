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

"""ATIF v2.0 NDJSON (`.atif.jsonl` and `.atif-e.jsonl`) parser and Stream Consolidator.

Pinned to Harbor RFC 0004 (PR #4134, commit 67d6caca). Dispatches strictly on line 1
`meta.document_type` (`"trajectories"` or `"events"`), never filename alone, and maps
consolidated results into the hub's `ATIF-v2.0` wire dict (`Trajectory` or
`TrajectoryBundle`) so GCS, `file://`, and local readers share one O(N) implementation
backed by `google.agent_eval._atif_events`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from google.agent_eval.atif_events import (
    assemble_wire_document as _assemble_wire_document,
)
from google.agent_eval.atif_events import (
    consolidate_events,
)
from google.agent_eval.atif_events import (
    normalize_step as _normalize_step,
)

from ._atif2 import ATIF2_SCHEMA_VERSION, parse_atif_version

NDJSON_SUFFIXES: tuple[str, ...] = (".atif-e.jsonl", ".atif.jsonl")
_TRAJECTORY_SUFFIXES: tuple[str, ...] = (*NDJSON_SUFFIXES, ".json")


def is_trajectory_filename(name: str) -> bool:
    """True for `.json` (not `.meta.json`), `.atif.jsonl`, and `.atif-e.jsonl`."""
    if name.endswith(".meta.json"):
        return False
    return name.endswith(_TRAJECTORY_SUFFIXES)


def trace_id_for_relpath(rel: str) -> str:
    """Encode a relative trajectory path (may contain `/`) into a trace id."""
    if rel.endswith(NDJSON_SUFFIXES):
        return rel.replace("/", "~")
    return rel.removesuffix(".json").replace("/", "~")


def relpath_for_trace_id(trace_id: str) -> str:
    """Decode a GCS trace id back to its relative path (`~` becomes `/`)."""
    rel = trace_id.replace("~", "/")
    if rel.endswith(_TRAJECTORY_SUFFIXES):
        return rel
    return f"{rel}.json"


def trace_id_for_filename(name: str) -> str:
    """Encode a flat folder filename (keeps `~` literal) into a trace id."""
    if name.endswith(NDJSON_SUFFIXES):
        return name
    return name.removesuffix(".json")


def filename_for_trace_id(trace_id: str) -> str:
    """Decode a flat folder trace id back to its filename (keeps `~` literal)."""
    if trace_id.endswith(_TRAJECTORY_SUFFIXES):
        return trace_id
    return f"{trace_id}.json"


def is_atif_ndjson_head(line: bytes | str) -> bool:
    """True when `line` is an ATIF v2.0 NDJSON line-1 `meta` header or headerless `event`."""
    try:
        text = line.decode("utf-8") if isinstance(line, bytes) else line
        parsed = json.loads(text)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    if not isinstance(parsed, dict):
        return False
    rec_type = parsed.get("type")
    if rec_type == "event":
        ev = parsed.get("event")
        return isinstance(ev, dict) and isinstance(ev.get("event_id"), str)
    if rec_type != "meta":
        return False
    meta = parsed.get("meta")
    if not isinstance(meta, dict):
        return False
    doc_type = meta.get("document_type")
    ver = meta.get("schema_version")
    return (
        doc_type in ("events", "trajectories")
        and isinstance(ver, str)
        and (parse_atif_version(ver) or (0,))[0] >= 2
    )


def parse_trajectory_bytes(
    raw: bytes, *, source_label: str = ""
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Parse raw UTF-8 bytes of a single-JSON or ATIF v2.0 NDJSON trajectory file.

    Returns `(wire_doc, reader_notes)`. Raises `ValueError` for any malformed payload
    or unsupported major version (never escapes `TypeError`, `AttributeError`,
    `KeyError`, or `RecursionError`).
    """
    label = f"{source_label}: " if source_label else ""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label}not valid UTF-8: {exc}") from exc
    if not text.strip():
        raise ValueError(f"{label}empty trajectory document")

    # Fast path: single JSON object (`.json` ATIF 1.x or legacy ATIF 2.0).
    single_err: Exception | None = None
    try:
        single = json.loads(text)
    except RecursionError as exc:
        raise ValueError(f"{label}not valid JSON: RecursionError") from exc
    except ValueError as exc:
        single = None
        single_err = exc

    if isinstance(single, dict) and not (
        (
            single.get("type") == "meta"
            and isinstance(single.get("meta"), dict)
            and "document_type" in single["meta"]
        )
        or (single.get("type") == "event" and isinstance(single.get("event"), dict))
    ):
        return single, ()

    if single is not None and not isinstance(single, dict):
        raise ValueError(f"{label}trajectory is not a JSON object")

    # NDJSON path (`.atif.jsonl` and `.atif-e.jsonl`).
    records, bad_lines = _parse_ndjson_lines(text)
    if not records:
        if single_err is not None:
            raise ValueError(f"{label}not valid JSON: {single_err}") from single_err
        raise ValueError(f"{label}not valid JSON or ATIF NDJSON")

    notes: list[str] = []
    if bad_lines:
        notes.append(f"Skipped {bad_lines} unreadable NDJSON line(s).")

    first = records[0]
    if first.get("type") == "event" and isinstance(first.get("event"), dict):
        # RFC 0004 4-step content sniffing: headerless ATIF-E stream.
        try:
            consolidated, cons_notes = consolidate_events({}, records, label=label)
            notes.extend(cons_notes)
            wire = _assemble_wire_document(
                schema_version=ATIF2_SCHEMA_VERSION,
                sessions=consolidated["sessions"],
                trajectories=consolidated["trajectories"],
                steps_by_traj=consolidated["steps_by_traj"],
                extensions=consolidated["extensions"],
            )
            return wire, tuple(notes)
        except ValueError:
            raise
        except (TypeError, AttributeError, KeyError, RecursionError) as exc:
            raise ValueError(
                f"{label}malformed ATIF NDJSON payload ({type(exc).__name__})"
            ) from exc

    if first.get("type") != "meta" or not isinstance(first.get("meta"), dict):
        if single_err is not None and not source_label.endswith(NDJSON_SUFFIXES):
            raise ValueError(f"{label}not valid JSON: {single_err}") from single_err
        raise ValueError(f"{label}ATIF NDJSON must start with a 'meta' header line")

    meta = first["meta"]
    schema_version = meta.get("schema_version")
    if not isinstance(schema_version, str):
        raise ValueError(f"{label}ATIF NDJSON meta header is missing schema_version")
    parsed_ver = parse_atif_version(schema_version)
    if parsed_ver is None:
        raise ValueError(f"{label}unrecognized ATIF schema_version: {schema_version!r}")
    if parsed_ver[0] >= 3:
        raise ValueError(
            f"{label}schema_version {schema_version!r} is newer than this reader understands"
        )
    if parsed_ver[0] < 2:
        raise ValueError(f"{label}NDJSON requires ATIF-v2.x, got {schema_version!r}")

    doc_type = meta.get("document_type")
    body = records[1:]
    try:
        if doc_type == "events":
            consolidated, cons_notes = consolidate_events(meta, body, label=label)
            notes.extend(cons_notes)
            wire = _assemble_wire_document(
                schema_version=schema_version,
                sessions=consolidated["sessions"],
                trajectories=consolidated["trajectories"],
                steps_by_traj=consolidated["steps_by_traj"],
                extensions=consolidated["extensions"],
            )
            return wire, tuple(notes)

        if doc_type == "trajectories":
            wire, parse_notes = _parse_trajectories_ndjson(meta, body, label=label)
            notes.extend(parse_notes)
            return wire, tuple(notes)
    except ValueError:
        raise
    except (TypeError, AttributeError, KeyError, RecursionError) as exc:
        raise ValueError(
            f"{label}malformed ATIF NDJSON payload ({type(exc).__name__})"
        ) from exc

    raise ValueError(
        f"{label}unsupported ATIF NDJSON document_type {doc_type!r}; "
        "expected 'events' or 'trajectories'"
    )


def _parse_ndjson_lines(text: str) -> tuple[list[dict[str, Any]], int]:
    """Split strictly on LF (stripping CR), never on U+2028/U+2029 inside JSON strings."""
    raw_lines = text.split("\n")
    has_trailing_lf = text.endswith("\n")
    if has_trailing_lf and raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    records: list[dict[str, Any]] = []
    bad = 0
    last_idx = len(raw_lines) - 1
    for idx, line in enumerate(raw_lines):
        if line.endswith("\r"):
            line = line[:-1]
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (ValueError, RecursionError):
            if idx == last_idx and not has_trailing_lf:
                continue  # a trailing row still being written
            bad += 1
            continue
        if isinstance(obj, dict):
            records.append(obj)
        else:
            bad += 1
    return records, bad


def _parse_trajectories_ndjson(
    meta: Mapping[str, Any], body: Sequence[Mapping[str, Any]], *, label: str = ""
) -> tuple[dict[str, Any], list[str]]:
    notes: list[str] = []
    sessions: dict[str, dict[str, Any]] = {}
    trajectories: list[tuple[str | None, str, dict[str, Any]]] = []
    traj_index: dict[str, int] = {}
    steps_by_traj: dict[str, list[dict[str, Any]]] = {}
    extensions: list[Mapping[str, Any]] = []

    manifest = meta.get("manifest")
    if isinstance(manifest, Mapping):
        raw_sessions = manifest.get("sessions")
        if isinstance(raw_sessions, list):
            for s_rec in raw_sessions:
                if isinstance(s_rec, Mapping) and isinstance(
                    s_rec.get("session_id"), str
                ):
                    s_body = s_rec.get("session")
                    if isinstance(s_body, Mapping):
                        sessions[s_rec["session_id"]] = dict(s_body)

    for rec in body:
        kind = rec.get("type")
        if kind == "session":
            sid = rec.get("session_id")
            s_body = rec.get("session")
            if isinstance(sid, str) and sid and isinstance(s_body, Mapping):
                sessions[sid] = dict(s_body)
        elif kind == "trajectory":
            tid = rec.get("trajectory_id")
            t_body = rec.get("trajectory")
            sid = rec.get("session_id")
            if isinstance(tid, str) and tid and isinstance(t_body, Mapping):
                eff_sid = sid if isinstance(sid, str) and sid else None
                if tid in traj_index:
                    prev_sid = trajectories[traj_index[tid]][0]
                    trajectories[traj_index[tid]] = (
                        eff_sid or prev_sid,
                        tid,
                        dict(t_body),
                    )
                else:
                    traj_index[tid] = len(trajectories)
                    trajectories.append((eff_sid, tid, dict(t_body)))
                steps_by_traj.setdefault(tid, [])
        elif kind == "step":
            tid = rec.get("trajectory_id")
            st = rec.get("step")
            if isinstance(tid, str) and tid and isinstance(st, Mapping):
                steps_by_traj.setdefault(tid, []).append(_normalize_step(dict(st)))
                if tid not in traj_index:
                    sid = rec.get("session_id")
                    traj_index[tid] = len(trajectories)
                    trajectories.append(
                        (
                            sid if isinstance(sid, str) and sid else None,
                            tid,
                            {},
                        )
                    )
        elif kind == "extension":
            extensions.append(rec)
        # RFC 0004: lenient readers skip unknown row types without failing.

    if not trajectories:
        raise ValueError(
            f"{label}ATIF NDJSON trajectories document contains no trajectories"
        )

    schema_version = str(meta.get("schema_version") or ATIF2_SCHEMA_VERSION)
    return (
        _assemble_wire_document(
            schema_version=schema_version,
            sessions=sessions,
            trajectories=trajectories,
            steps_by_traj=steps_by_traj,
            extensions=extensions,
        ),
        notes,
    )


__all__ = [
    "NDJSON_SUFFIXES",
    "_assemble_wire_document",
    "consolidate_events",
    "filename_for_trace_id",
    "is_atif_ndjson_head",
    "is_trajectory_filename",
    "parse_trajectory_bytes",
    "relpath_for_trace_id",
    "trace_id_for_filename",
    "trace_id_for_relpath",
]
