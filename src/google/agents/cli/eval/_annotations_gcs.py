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

"""GCS home-catalog mirroring and multi-source readers for trajectory `Label` files.

Mirrors local `<repo>/artifacts/labels/human/<reviewer>.jsonl` append-only to
`gs://<home>-agents-cli/evals/<agent>/labels/human/<reviewer>.jsonl` using
generation-checked CAS merges (`ifGenerationMatch`) so concurrent writers on
different machines never clobber earlier rows, and reads merged `HUMAN` +
`EXTERNAL` labels across local files, home catalog buckets, and configured
remote `eval_sources` / `harbor.yaml` prefixes (#2015, #921, #733).
"""

from __future__ import annotations

import contextvars
import errno
import json
import logging
import math
import os
import re
import stat
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import click

from google.agents.cli._gcp_client import (
    HTTP_POOL_SIZE,
    GcpClient,
    GcpHttpError,
    GcsObject,
    catalog_bucket_name,
)
from google.agents.cli._json_output import CommandError, OutputMode, output_mode
from google.agents.cli._project import ProjectConfig, has_manifest, read_project_config
from google.agents.cli._text import CONTROL_CHARS as _CONTROL_CHARS_INLINE
from google.agents.cli.deployments._gcp import configured_catalog_projects
from google.agents.cli.eval import _bundles, _paths
from google.agents.cli.eval._publish import publish_enabled, resolve_eval_home
from google.agents.cli.hub import records as hub_records
from google.agents.cli.hub.local_store import is_team_host

logger = logging.getLogger(__name__)

EVAL_LABELS_LIST_SCHEMA = "eval-labels-list/v1"

MAX_LABEL_FILES = 128
MAX_REMOTE_LABEL_BYTES = 16 * 1024 * 1024
_MAX_CAS_ATTEMPTS = 3

_LABEL_PRODUCERS: frozenset[str] = frozenset({"HUMAN", "EXTERNAL"})
_VALID_VERDICTS: frozenset[str] = frozenset(
    {"POSITIVE", "NEGATIVE", "INFORMATIONAL", "NEEDS_REVIEW"}
)
_VALID_ROLES: frozenset[str] = frozenset({"ANNOTATOR", "ADJUDICATOR"})
_SAFE_LABEL_STEM_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9._-]{0,127}\Z")


@dataclass(frozen=True)
class LabelSyncResult:
    """Outcome of mirroring one local human label JSONL file to GCS."""

    status: str  # "synced", "already_synced", "skipped", "failed"
    uri: str | None = None
    added_count: int = 0
    error: str | None = None
    conflicts: tuple[str, ...] = ()
    parse_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class _GcsLabelLocation:
    uri: str
    bucket: str
    labels_prefix: str  # "<prefix>/labels/" or "labels/"
    billing_project: str


def _emit_label_sync_warning(
    message: str, *, warn_once_keys: set[str] | None = None, key: str = "sync"
) -> None:
    if warn_once_keys is not None:
        if key in warn_once_keys:
            return
        warn_once_keys.add(key)
    if output_mode() is OutputMode.EVENTS:
        logger.warning("%s", message)
    else:
        click.echo(f"Warning: {message}", err=True)


def _human_label_object_name(agent: str, file_stem: str) -> str:
    hub_records.check_name(agent, "agent")
    if not _SAFE_LABEL_STEM_RE.fullmatch(file_stem):
        raise CommandError("invalid_path", f"Invalid human label stem '{file_stem}'.")
    return (
        f"evals/{agent}/{_paths.LABELS_SUBDIR}/"
        f"{_paths.HUMAN_LABELS_SUBDIR}/{file_stem}.jsonl"
    )


def _is_non_empty_inline_str(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and _CONTROL_CHARS_INLINE.search(value) is None
    )


def validate_label_row(
    raw: Any, *, expected_producer_type: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one `Label` row against `contracts/proposed-cli/run-bundle/annotation.schema.json`.

    Returns `(validated_dict, None)` on success or `(None, reason)` on schema violation.
    """
    if not isinstance(raw, Mapping):
        return None, "row must be a JSON object"
    annotation_id = raw.get("annotation_id")
    if not _is_non_empty_inline_str(annotation_id):
        return None, "missing or invalid annotation_id"
    trajectory_id = raw.get("trajectory_id")
    if not _is_non_empty_inline_str(trajectory_id):
        return None, "missing or invalid trajectory_id"
    key = raw.get("key")
    if not _is_non_empty_inline_str(key):
        return None, "missing or invalid key"

    producer = raw.get("producer")
    if not isinstance(producer, Mapping):
        return None, "missing or invalid producer object"
    raw_ptype = producer.get("type")
    if not isinstance(raw_ptype, str) or raw_ptype not in _LABEL_PRODUCERS:
        return None, f"producer.type {raw_ptype!r} is not a Label producer"
    if expected_producer_type is not None and raw_ptype != expected_producer_type:
        return (
            None,
            f"producer.type {raw_ptype!r} does not match expected {expected_producer_type!r}",
        )
    raw_pid = producer.get("identifier")
    if not _is_non_empty_inline_str(raw_pid):
        return None, "missing or invalid producer.identifier"

    if "trajectory_version" in raw and not isinstance(raw["trajectory_version"], str):
        return None, "trajectory_version must be a string"

    if "score" in raw:
        score = raw["score"]
        if (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not math.isfinite(score)
        ):
            return None, "score must be a finite number"

    if "verdict" in raw:
        verdict = raw["verdict"]
        if not isinstance(verdict, str) or verdict not in _VALID_VERDICTS:
            return None, f"invalid verdict {verdict!r}"

    if "comment" in raw and not isinstance(raw["comment"], str):
        return None, "comment must be a string"

    if "metrics" in raw and not isinstance(raw["metrics"], Mapping):
        return None, "metrics must be an object"

    if "data" in raw:
        data = raw["data"]
        if not isinstance(data, Mapping):
            return None, "data must be an object"
        if "role" in data and (
            not isinstance(data["role"], str) or data["role"] not in _VALID_ROLES
        ):
            return None, f"invalid data.role {data['role']!r}"
        if "judge_visible" in data and not isinstance(data["judge_visible"], bool):
            return None, "data.judge_visible must be a boolean"
        if "turn_index" in data and (
            isinstance(data["turn_index"], bool)
            or not isinstance(data["turn_index"], int)
        ):
            return None, "data.turn_index must be an integer"
        if "child_trajectory_id" in data and not isinstance(
            data["child_trajectory_id"], str
        ):
            return None, "data.child_trajectory_id must be a string"

    if "step_number" in raw:
        step = raw["step_number"]
        if isinstance(step, bool) or not isinstance(step, int) or step < 1:
            return None, "step_number must be a positive integer"
    if "step_number_end" in raw:
        step_end = raw["step_number_end"]
        if isinstance(step_end, bool) or not isinstance(step_end, int) or step_end < 1:
            return None, "step_number_end must be a positive integer"
        if "step_number" in raw and step_end < raw["step_number"]:
            return None, "step_number_end must be >= step_number"

    if "action_id" in raw and not isinstance(raw["action_id"], str):
        return None, "action_id must be a string"

    if "tags" in raw:
        tags = raw["tags"]
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            return None, "tags must be an array of strings"

    if "references" in raw:
        refs = raw["references"]
        if not isinstance(refs, Mapping):
            return None, "references must be an object"
        for ref_field in ("run_id", "case_id", "supersedes"):
            if ref_field in refs and not isinstance(refs[ref_field], str):
                return None, f"references.{ref_field} must be a string"

    if "create_time" in raw and not isinstance(raw["create_time"], str):
        return None, "create_time must be a string"

    if _has_non_finite_float(raw):
        return None, "non-finite float values (NaN/Infinity) are not allowed"

    return dict(raw), None


def _has_non_finite_float(value: Any) -> bool:
    """Return True if `value` contains any `NaN`, `Infinity`, or `-Infinity` float."""
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, Mapping):
        return any(_has_non_finite_float(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_non_finite_float(item) for item in value)
    return False


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _parse_jsonl_label_bytes(
    data: bytes,
    *,
    source_label: str,
    expected_producer_type: str | None,
    notes: list[str],
) -> list[dict[str, Any]]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        notes.append(f"Skipped {source_label}: invalid UTF-8 ({exc}).")
        return []
    rows: list[dict[str, Any]] = []
    bad_count = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped, parse_constant=_reject_non_finite_constant)
        except ValueError:
            bad_count += 1
            continue
        validated, _err = validate_label_row(
            parsed, expected_producer_type=expected_producer_type
        )
        if validated is None:
            bad_count += 1
            continue
        rows.append(validated)
    if bad_count:
        notes.append(f"Skipped {bad_count} invalid label row(s) in {source_label}.")
    return rows


def _json_values_equal(left: Any, right: Any) -> bool:
    """Compare two JSON-compatible values strictly (`True != 1`, `1 == 1.0`)."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if left.keys() != right.keys():
            return False
        return all(_json_values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_values_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return type(left) is type(right) and left == right


def _merge_jsonl_rows_preserving_order(
    remote_rows: Sequence[Mapping[str, Any]],
    local_rows: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Union `remote_rows` and `local_rows` by `annotation_id`, preserving remote order.

    Identical copies deduplicate silently; conflicting payloads under the same
    `annotation_id` keep the existing remote/first row and record the colliding ID.

    Returns `(merged_rows, added_from_local, conflicting_ids)`.
    """
    merged: list[dict[str, Any]] = []
    seen_rows: dict[str, dict[str, Any]] = {}
    conflicts: list[str] = []
    seen_conflicts: set[str] = set()
    for row in remote_rows:
        aid = str(row["annotation_id"])
        existing = seen_rows.get(aid)
        if existing is None:
            copy = dict(row)
            seen_rows[aid] = copy
            merged.append(copy)
        elif not _json_values_equal(existing, row) and aid not in seen_conflicts:
            seen_conflicts.add(aid)
            conflicts.append(aid)
    added = 0
    for row in local_rows:
        aid = str(row["annotation_id"])
        existing = seen_rows.get(aid)
        if existing is None:
            copy = dict(row)
            seen_rows[aid] = copy
            merged.append(copy)
            added += 1
        elif not _json_values_equal(existing, row) and aid not in seen_conflicts:
            seen_conflicts.add(aid)
            conflicts.append(aid)
    return merged, added, conflicts


def _read_local_regular_bytes(path: Path, *, max_bytes: int) -> bytes:
    """Read a regular non-symlink local file up to `max_bytes` using `O_NOFOLLOW`."""
    if path.is_symlink():
        raise CommandError("invalid_path", f"Refusing to read symlink label file: {path}")
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), open_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CommandError(
                "invalid_path", f"Refusing to read symlink label file: {path}"
            ) from exc
        raise CommandError("failed", f"Could not open {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise CommandError("invalid_path", f"Expected regular file at {path}.")
            if st.st_size > max_bytes:
                raise CommandError(
                    "bad_param",
                    f"{path.name} exceeds maximum supported size ({max_bytes} bytes).",
                )
            data = fh.read(max_bytes + 1)
    except CommandError:
        raise
    except OSError as exc:
        raise CommandError("failed", f"Could not read {path}: {exc}") from exc
    if len(data) > max_bytes:
        raise CommandError(
            "bad_param",
            f"{path.name} exceeds maximum supported size ({max_bytes} bytes).",
        )
    return data


def _serialize_jsonl(rows: Sequence[Mapping[str, Any]]) -> bytes:
    return "".join(
        json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows
    ).encode("utf-8")


def _resolve_repo_config(repo_root: Path, config: ProjectConfig | None) -> ProjectConfig:
    if config is not None:
        return config
    if has_manifest(repo_root):
        return read_project_config(str(repo_root))
    return ProjectConfig()


def _format_sync_error(exc: Exception) -> str:
    cause = exc.message if isinstance(exc, click.ClickException) else str(exc)
    return " ".join(cause.split()) or type(exc).__name__


def sync_human_label_file_to_catalog(
    *,
    repo_root: Path,
    file_path: Path,
    agent_name: str | None = None,
    config: ProjectConfig | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
    force_publish: bool = False,
    store: hub_records.CatalogStore | None = None,
    warn_on_failure: bool = True,
    warn_once_keys: set[str] | None = None,
    ensured_buckets: dict[str, str] | None = None,
) -> LabelSyncResult:
    """Mirror one local `artifacts/labels/human/<stem>.jsonl` file to the home catalog bucket.

    Uses generation-checked CAS merges (`ifGenerationMatch`) so lines appended
    by the same reviewer from another machine are preserved rather than overwritten.
    """
    if is_team_host() or (
        not force_publish and not publish_enabled(no_publish=no_publish)
    ):
        return LabelSyncResult(status="skipped")

    eff_config = _resolve_repo_config(repo_root, config)
    home: str | None = None
    file_stem = file_path.name.removesuffix(".jsonl")
    try:
        home = resolve_eval_home(catalog_project=catalog_project, config=eff_config)
        if home is None:
            return LabelSyncResult(status="skipped")
        eff_agent = (agent_name or eff_config.project_name or repo_root.name).strip()
        object_name = _human_label_object_name(eff_agent, file_stem)
        local_bytes = _read_local_regular_bytes(
            file_path, max_bytes=MAX_REMOTE_LABEL_BYTES
        )
        local_parse_notes: list[str] = []
        local_rows = _parse_jsonl_label_bytes(
            local_bytes,
            source_label=file_path.name,
            expected_producer_type="HUMAN",
            notes=local_parse_notes,
        )
        local_notes_tuple = tuple(local_parse_notes)
        if not local_rows:
            if local_notes_tuple:
                raise CommandError("bad_param", "; ".join(local_notes_tuple))
            return LabelSyncResult(status="already_synced")

        active_store = store if store is not None else hub_records.open_store()
        if ensured_buckets is not None and home in ensured_buckets:
            bucket = ensured_buckets[home]
        else:
            bucket = active_store.ensure_bucket(
                home, location=hub_records.DEFAULT_BUCKET_LOCATION
            )
            if ensured_buckets is not None:
                ensured_buckets[home] = bucket
        uri = f"gs://{bucket}/{object_name}"

        def _warn_local_parse_notes() -> None:
            if not local_notes_tuple or not warn_on_failure:
                return
            _emit_label_sync_warning(
                "; ".join(local_notes_tuple),
                warn_once_keys=warn_once_keys,
                key=f"parse:{home or ''}:{file_stem}",
            )

        def _warn_conflicts(conflicts_tuple: tuple[str, ...]) -> None:
            if not conflicts_tuple or not warn_on_failure:
                return
            preview = ", ".join(conflicts_tuple[:5])
            extra = (
                f" (+{len(conflicts_tuple) - 5} more)" if len(conflicts_tuple) > 5 else ""
            )
            _emit_label_sync_warning(
                f"Conflicting payload for annotation_id(s) {preview}{extra} "
                f"while merging '{file_path.name}' with {uri}; kept existing row(s).",
                warn_once_keys=warn_once_keys,
                key=f"conflict:{home or ''}:{file_stem}",
            )

        for attempt in range(_MAX_CAS_ATTEMPTS):
            try:
                remote_bytes, generation = active_store.read_bytes_with_generation(
                    home, object_name, max_bytes=MAX_REMOTE_LABEL_BYTES
                )
                remote_parse_notes: list[str] = []
                remote_rows = (
                    _parse_jsonl_label_bytes(
                        remote_bytes,
                        source_label=uri,
                        expected_producer_type="HUMAN",
                        notes=remote_parse_notes,
                    )
                    if remote_bytes is not None
                    else []
                )
                if remote_parse_notes:
                    raise CommandError(
                        "failed",
                        f"Refusing to overwrite {uri}: {'; '.join(remote_parse_notes)}",
                    )
                merged, added, conflicts = _merge_jsonl_rows_preserving_order(
                    remote_rows, local_rows
                )
                conflicts_tuple = tuple(conflicts)
                if added == 0 and remote_bytes is not None:
                    _warn_local_parse_notes()
                    _warn_conflicts(conflicts_tuple)
                    return LabelSyncResult(
                        status="already_synced",
                        uri=uri,
                        added_count=0,
                        conflicts=conflicts_tuple,
                        parse_notes=local_notes_tuple,
                    )

                payload = _serialize_jsonl(merged)
                if len(payload) > MAX_REMOTE_LABEL_BYTES:
                    raise CommandError(
                        "bad_param",
                        f"Merged label file {uri} exceeds maximum supported size "
                        f"({MAX_REMOTE_LABEL_BYTES} bytes).",
                    )
                active_store.upload_bytes(
                    home,
                    object_name,
                    payload,
                    content_type="application/x-ndjson",
                    if_generation_match=generation,
                )
                _warn_local_parse_notes()
                _warn_conflicts(conflicts_tuple)
                return LabelSyncResult(
                    status="synced",
                    uri=uri,
                    added_count=added,
                    conflicts=conflicts_tuple,
                    parse_notes=local_notes_tuple,
                )
            except hub_records.RecordConflictError:
                if attempt + 1 >= _MAX_CAS_ATTEMPTS:
                    raise
        return LabelSyncResult(status="failed", error="CAS retry limit exceeded")
    except Exception as exc:
        cause = _format_sync_error(exc)
        if warn_on_failure:
            bucket_ref = (
                f"gs://{catalog_bucket_name(home)}"
                if home and hub_records.PROJECT_ID.fullmatch(home)
                else "the catalog bucket"
            )
            _emit_label_sync_warning(
                f"Could not sync human labels '{file_path.name}' to {bucket_ref} "
                f"({cause}). The local file was kept; run "
                "'agents-cli eval export --pending' to sync later.",
                warn_once_keys=warn_once_keys,
                key=f"sync:{home or ''}:{file_stem}",
            )
        return LabelSyncResult(status="failed", error=cause)


def _walk_no_symlink_dir(root: Path, parts: Sequence[str]) -> Path | None:
    """Return `root / parts...` if it is a regular non-symlink dir strictly inside `root`."""
    root_resolved = root.resolve()
    cur = root
    for part in parts:
        if part in ("", ".", "..") or "/" in part or "\\" in part:
            return None
        cur = cur / part
        if cur.is_symlink():
            raise CommandError(
                "invalid_path", f"Refusing to traverse symlink directory: {cur}"
            )
        if not cur.exists():
            return None
        if not cur.is_dir():
            raise CommandError("invalid_path", f"Expected directory at {cur}.")
        if not cur.resolve().is_relative_to(root_resolved):
            raise CommandError(
                "invalid_path", f"Path {cur} escapes repository root {root}."
            )
    return cur


def sync_pending_human_label_files(
    *,
    repo_root: Path,
    agent_name: str | None = None,
    config: ProjectConfig | None = None,
    catalog_project: str | None = None,
    store: hub_records.CatalogStore | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Mirror local `artifacts/labels/human/*.jsonl` files with unmirrored rows to GCS.

    Used by `eval export --pending`. Returns `(labels_synced, labels_failed, notes)`.
    """
    synced: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    notes: list[str] = []

    if is_team_host():
        return synced, failed, notes

    try:
        human_dir = _walk_no_symlink_dir(
            repo_root,
            (_paths.ARTIFACTS_DIR, _paths.LABELS_SUBDIR, _paths.HUMAN_LABELS_SUBDIR),
        )
    except CommandError as exc:
        notes.append(f"Skipped local human labels: {exc.message}")
        return synced, failed, notes

    if human_dir is None:
        return synced, failed, notes

    human_resolved = human_dir.resolve()
    eff_config = _resolve_repo_config(repo_root, config)
    eff_agent = (agent_name or eff_config.project_name or repo_root.name).strip()

    candidates: list[Path] = []
    for entry in sorted(human_dir.iterdir(), key=lambda p: p.name):
        if not entry.name.endswith(".jsonl"):
            continue
        if entry.is_symlink():
            notes.append(f"Skipped symlink label file: {entry.name}.")
            continue
        if not entry.is_file():
            continue
        if entry.resolve().parent != human_resolved:
            notes.append(f"Skipped label file escaping labels directory: {entry.name}.")
            continue
        stem = entry.name.removesuffix(".jsonl")
        if not _SAFE_LABEL_STEM_RE.fullmatch(stem):
            notes.append(f"Skipped label file with invalid stem: {entry.name}.")
            continue
        candidates.append(entry)

    if len(candidates) > MAX_LABEL_FILES:
        notes.append(
            f"Found {len(candidates)} local human label files; syncing the first "
            f"{MAX_LABEL_FILES}."
        )
        candidates = candidates[:MAX_LABEL_FILES]

    if not candidates:
        return synced, failed, notes

    active_store = store if store is not None else hub_records.open_store()
    ensured_buckets: dict[str, str] = {}
    for path in candidates:
        rel_file = path.relative_to(repo_root).as_posix()
        res = sync_human_label_file_to_catalog(
            repo_root=repo_root,
            file_path=path,
            agent_name=eff_agent,
            config=eff_config,
            catalog_project=catalog_project,
            no_publish=False,
            force_publish=True,
            store=active_store,
            warn_on_failure=False,
            ensured_buckets=ensured_buckets,
        )
        if res.parse_notes:
            notes.extend(res.parse_notes)
        if res.conflicts:
            preview = ", ".join(res.conflicts[:5])
            extra = f" (+{len(res.conflicts) - 5} more)" if len(res.conflicts) > 5 else ""
            target_desc = res.uri or rel_file
            notes.append(
                f"Conflicting payload for annotation_id(s) {preview}{extra} while "
                f"merging {rel_file} with {target_desc}; kept existing row(s)."
            )
        if res.status == "synced" and res.uri is not None:
            synced.append(
                {
                    "file": rel_file,
                    "agent": eff_agent,
                    "uri": res.uri,
                    "appended_count": res.added_count,
                }
            )
        elif res.status == "failed":
            failed.append(
                {
                    "file": rel_file,
                    "error": res.error or "Sync failed.",
                }
            )
    return synced, failed, notes


# ---------------------------------------------------------------------------
# Multi-source label readers (local + home catalog + remote eval_sources)
# ---------------------------------------------------------------------------


def _parse_gcs_eval_source_labels_uri(raw_uri: str) -> tuple[str, str, str] | None:
    cleaned = raw_uri.strip()
    if not cleaned.startswith("gs://") or any(
        ch.isspace() or ord(ch) < 32 for ch in cleaned
    ):
        return None
    rest = cleaned[len("gs://") :].strip("/")
    if not rest:
        return None
    segments = rest.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return None
    bucket = segments[0]
    prefix = "/".join(segments[1:])
    labels_prefix = (
        f"{prefix}/{_paths.LABELS_SUBDIR}/" if prefix else f"{_paths.LABELS_SUBDIR}/"
    )
    normalized = f"gs://{bucket}/{prefix}" if prefix else f"gs://{bucket}"
    return normalized, bucket, labels_prefix


def _default_gcs_billing_project(
    *,
    catalog_project: str | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> str | None:
    from google.agents.cli._local_repos import read_hub_config
    from google.agents.cli.extension._paths import user_config_root

    config_dir = user_config_dir or user_config_root()
    hub_cfg = read_hub_config(config_dir, notes)
    homes = configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        hub_config=hub_cfg,
    )
    return (
        (homes[0] if homes else None)
        or hub_cfg.billing_project
        or (
            None
            if is_team_host()
            else (os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip() or None)
        )
    )


def _resolve_label_homes(
    *,
    agent: str | None,
    project: str | None = None,
    catalog_project: str | None = None,
    user_config_dir: Path | None = None,
    notes: list[str],
) -> list[str]:
    if not agent:
        return []
    candidates = configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        target_project=project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if not candidates:
        return []
    try:
        hub_records.check_name(agent, "agent")
    except click.ClickException as exc:
        notes.append(f"Skipped catalog trajectory labels: {exc.message}")
        return []
    valid_homes: list[str] = []
    for home in candidates:
        try:
            valid_homes.append(hub_records.check_project(home))
        except click.ClickException as exc:
            notes.append(f"Skipped catalog home project {home!r}: {exc.message}")
    return valid_homes


def _discover_remote_label_locations(
    *,
    repo_root: Path | None,
    agent_name: str | None,
    project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    client: GcpClient | None,
    seen_prefixes: set[tuple[str, str]],
    notes: list[str],
) -> list[_GcsLabelLocation]:
    """Discover remote GCS `<eval_source_prefix>/labels/` locations for an agent."""
    locations: list[_GcsLabelLocation] = []

    def _add(raw_uri: str, billing_project: str | None) -> None:
        parsed = _parse_gcs_eval_source_labels_uri(raw_uri)
        if parsed is None:
            notes.append(f"Ignored invalid remote eval source URI '{raw_uri}'.")
            return
        normalized_uri, bucket, labels_prefix = parsed
        if not billing_project:
            notes.append(
                f"Skipped trajectory labels at {normalized_uri}: pass --project "
                "or configure a catalog project for viewer quota billing."
            )
            return
        key = (bucket, labels_prefix)
        if key not in seen_prefixes:
            seen_prefixes.add(key)
            locations.append(
                _GcsLabelLocation(
                    uri=normalized_uri,
                    bucket=bucket,
                    labels_prefix=labels_prefix,
                    billing_project=billing_project,
                )
            )

    if repo_root is not None:
        from google.agents.cli.eval._served_evals import repo_eval_results_location

        cfg_project, cfg_results = repo_eval_results_location(repo_root, notes)
        if cfg_results and cfg_results.strip().startswith("gs://"):
            billing = (
                project
                or cfg_project
                or _default_gcs_billing_project(
                    catalog_project=catalog_project,
                    user_config_dir=user_config_dir,
                    notes=notes,
                )
            )
            _add(cfg_results, billing)

    if agent_name and hub_records.is_name(agent_name):
        from google.agents.cli.eval._served_evals import resolve_agent_eval_sources

        sources, billing = resolve_agent_eval_sources(
            agent_name,
            project=project,
            catalog_project=catalog_project,
            client=client,
            user_config_dir=user_config_dir,
            notes=notes,
        )
        eff_billing = billing or _default_gcs_billing_project(
            catalog_project=catalog_project,
            user_config_dir=user_config_dir,
            notes=notes,
        )
        for _extension, uri in sorted(sources.items()):
            _add(uri, eff_billing)

    return locations


def _note_gcs_label_error(
    exc: Exception, *, prefix_uri: str, project: str, notes: list[str]
) -> None:
    if isinstance(exc, GcpHttpError):
        if exc.status_code == 404:
            return
        if exc.status_code == 403:
            notes.append(
                f"Cannot read trajectory labels in {prefix_uri} "
                f"(grant roles/storage.objectViewer in project {project})."
            )
            return
        notes.append(f"Could not read trajectory labels in {prefix_uri}: {exc.message}")
        return
    if isinstance(exc, click.ClickException):
        notes.append(f"Could not read trajectory labels in {prefix_uri}: {exc.message}")
        return
    notes.append(f"Could not read trajectory labels in {prefix_uri}: {exc}")


def _read_local_label_subdir(
    repo_root: Path,
    *,
    subdir: str,
    expected_producer_type: str,
    sources: list[str],
    notes: list[str],
) -> list[tuple[str, dict[str, Any]]]:
    try:
        label_dir = _walk_no_symlink_dir(
            repo_root, (_paths.ARTIFACTS_DIR, _paths.LABELS_SUBDIR, subdir)
        )
    except CommandError as exc:
        notes.append(f"Skipped local {subdir} labels: {exc.message}")
        return []
    if label_dir is None:
        return []
    resolved_dir = label_dir.resolve()
    files: list[Path] = []
    for entry in sorted(label_dir.iterdir(), key=lambda p: p.name):
        if not entry.name.endswith(".jsonl"):
            continue
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.resolve().parent != resolved_dir:
            continue
        files.append(entry)
    if len(files) > MAX_LABEL_FILES:
        notes.append(
            f"Found {len(files)} local {subdir} label files; reading the first "
            f"{MAX_LABEL_FILES}."
        )
        files = files[:MAX_LABEL_FILES]

    rows: list[tuple[str, dict[str, Any]]] = []
    for path in files:
        rel_file = path.relative_to(repo_root).as_posix()
        try:
            data = _read_local_regular_bytes(path, max_bytes=MAX_REMOTE_LABEL_BYTES)
        except CommandError as exc:
            notes.append(f"Skipped {rel_file}: {exc.message}")
            continue
        file_rows = _parse_jsonl_label_bytes(
            data,
            source_label=rel_file,
            expected_producer_type=expected_producer_type,
            notes=notes,
        )
        if file_rows:
            source_ref = f"local:{rel_file}"
            sources.append(source_ref)
            rows.extend((source_ref, row) for row in file_rows)
    return rows


def _read_gcs_label_subdir(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    subdir_prefix: str,
    expected_producer_type: str,
    sources: list[str],
    notes: list[str],
) -> list[tuple[str, dict[str, Any]]]:
    prefix_uri = f"gs://{bucket}/{subdir_prefix}"
    try:
        items, _ = _bundles._gcs_list_level(
            client,
            billing_project=billing_project,
            bucket=bucket,
            prefix=subdir_prefix,
        )
    except (GcpHttpError, click.ClickException, OSError) as exc:
        _note_gcs_label_error(
            exc, prefix_uri=prefix_uri, project=billing_project, notes=notes
        )
        return []

    candidates: list[GcsObject] = []
    for obj in sorted(items, key=lambda o: o.name):
        if not obj.name.startswith(subdir_prefix) or not obj.name.endswith(".jsonl"):
            continue
        leaf = obj.name[len(subdir_prefix) :]
        if not leaf or "/" in leaf:
            continue
        stem = leaf.removesuffix(".jsonl")
        if not _SAFE_LABEL_STEM_RE.fullmatch(stem):
            notes.append(
                f"Skipped gs://{bucket}/{obj.name}: invalid label filename '{leaf}'."
            )
            continue
        candidates.append(obj)

    if len(candidates) > MAX_LABEL_FILES:
        notes.append(
            f"Found {len(candidates)} label files in {prefix_uri}; reading the first "
            f"{MAX_LABEL_FILES}."
        )
        candidates = candidates[:MAX_LABEL_FILES]

    to_fetch: list[GcsObject] = []
    for obj in candidates:
        if obj.size > MAX_REMOTE_LABEL_BYTES:
            notes.append(
                f"Skipped gs://{bucket}/{obj.name}: file exceeds "
                f"{MAX_REMOTE_LABEL_BYTES} bytes."
            )
            continue
        to_fetch.append(obj)
    if not to_fetch:
        return []

    def _fetch_one(obj: GcsObject) -> tuple[str, bytes | None, str | None]:
        try:
            data = _bundles._gcs_get_bytes(
                client,
                billing_project=billing_project,
                bucket=bucket,
                object_name=obj.name,
                max_bytes=MAX_REMOTE_LABEL_BYTES,
            )
            return obj.name, data, None
        except GcpHttpError as exc:
            if exc.status_code == 404:
                return obj.name, None, None
            return (
                obj.name,
                None,
                f"Could not read gs://{bucket}/{obj.name}: {exc.message}",
            )
        except click.ClickException as exc:
            return obj.name, None, f"Skipped gs://{bucket}/{obj.name}: {exc.message}"
        except OSError as exc:
            return obj.name, None, f"Could not read gs://{bucket}/{obj.name}: {exc}"

    rows: list[tuple[str, dict[str, Any]]] = []
    max_workers = max(1, min(HTTP_POOL_SIZE, len(to_fetch)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(contextvars.copy_context().run, _fetch_one, obj)
            for obj in to_fetch
        ]
        for fut in futures:
            obj_name, data, err = cast(
                "tuple[str, bytes | None, str | None]", fut.result()
            )
            if err is not None:
                notes.append(err)
                continue
            if data is None:
                continue
            obj_uri = f"gs://{bucket}/{obj_name}"
            parsed = _parse_jsonl_label_bytes(
                data,
                source_label=obj_uri,
                expected_producer_type=expected_producer_type,
                notes=notes,
            )
            if parsed:
                sources.append(obj_uri)
                rows.extend((obj_uri, row) for row in parsed)
    return rows


def _parse_eval_trajectory_id(
    trajectory_id: str,
) -> tuple[str, str, int] | None:
    """Parse `eval:<run_id>:<case_id>:<trial_index>` allowing colons in `<case_id>`."""
    if not trajectory_id.startswith("eval:"):
        return None
    rest = trajectory_id[len("eval:") :]
    first_colon = rest.find(":")
    last_colon = rest.rfind(":")
    if first_colon <= 0 or last_colon <= first_colon:
        return None
    run_id = rest[:first_colon]
    case_id = rest[first_colon + 1 : last_colon]
    trial_str = rest[last_colon + 1 :]
    if not case_id or not (trial_str.isascii() and trial_str.isdigit()):
        return None
    return run_id, case_id, int(trial_str)


def _label_matches_run(
    row: Mapping[str, Any],
    run_id: str,
    run_trajectory_ids: Collection[str] | None,
) -> bool:
    refs = row.get("references")
    if isinstance(refs, Mapping) and refs.get("run_id") == run_id:
        return True
    traj_id = str(row.get("trajectory_id", ""))
    if run_trajectory_ids and traj_id in run_trajectory_ids:
        return True
    parsed = _parse_eval_trajectory_id(traj_id)
    return parsed is not None and parsed[0] == run_id


def _label_matches_case_and_trial(
    row: Mapping[str, Any],
    *,
    case_id: str | None,
    trial_index: int | None,
) -> bool:
    traj_id = str(row.get("trajectory_id", ""))
    parsed = _parse_eval_trajectory_id(traj_id)
    refs = row.get("references")
    ref_case = refs.get("case_id") if isinstance(refs, Mapping) else None

    if case_id is not None:
        matched_case = (ref_case == case_id) or (
            parsed is not None and parsed[1] == case_id
        )
        if not matched_case:
            return False
    if trial_index is not None:
        if parsed is None or parsed[2] != trial_index:
            return False
    return True


def _label_child_trajectory(row: Mapping[str, Any]) -> str | None:
    data = row.get("data")
    if isinstance(data, Mapping):
        raw = data.get("child_trajectory_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _resolve_superseded_ids(labels: Sequence[Mapping[str, Any]]) -> set[str]:
    """Return `annotation_id`s superseded by another label on the same trajectory target."""
    by_id: dict[str, Mapping[str, Any]] = {
        str(row["annotation_id"]): row for row in labels
    }
    superseded: set[str] = set()
    for row in labels:
        refs = row.get("references")
        if not isinstance(refs, Mapping):
            continue
        target_id = refs.get("supersedes")
        if not isinstance(target_id, str) or not target_id.strip():
            continue
        clean_target = target_id.strip()
        if clean_target == str(row["annotation_id"]):
            continue
        prior = by_id.get(clean_target)
        if prior is None:
            continue
        if prior.get("trajectory_id") == row.get(
            "trajectory_id"
        ) and _label_child_trajectory(prior) == _label_child_trajectory(row):
            superseded.add(clean_target)
    return superseded


def _load_merged_labels(
    *,
    repo_root: Path | None,
    agent_name: str | None,
    config: ProjectConfig | None,
    project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    client: GcpClient | None,
    subdirs: Sequence[tuple[str, str]],
    include_local: bool = True,
) -> tuple[
    list[dict[str, Any]],
    list[str],
    list[str],
    dict[str, list[str]],
    list[tuple[dict[str, Any], dict[str, Any], str]],
]:
    """Load, validate, and deduplicate labels across local, home-catalog, and remote sources.

    Returns `(ordered_rows, sources, notes, sources_by_id, collision_records)`.
    """
    sources: list[str] = []
    notes: list[str] = []
    merged_by_id: dict[str, dict[str, Any]] = {}
    first_source_by_id: dict[str, str] = {}
    sources_by_id: dict[str, list[str]] = {}
    noted_collisions: set[tuple[str, str]] = set()
    collision_records: list[tuple[dict[str, Any], dict[str, Any], str]] = []

    def _ingest(sourced_rows: Sequence[tuple[str, dict[str, Any]]]) -> None:
        for source_ref, row in sourced_rows:
            aid = str(row["annotation_id"])
            existing = merged_by_id.get(aid)
            if existing is None:
                merged_by_id[aid] = row
                first_source_by_id[aid] = source_ref
                sources_by_id[aid] = [source_ref]
                continue
            if _json_values_equal(existing, row):
                if source_ref not in sources_by_id[aid]:
                    sources_by_id[aid].append(source_ref)
                continue
            collision_key = (aid, source_ref)
            if collision_key not in noted_collisions:
                noted_collisions.add(collision_key)
                kept_source = first_source_by_id[aid]
                if source_ref == kept_source:
                    msg = (
                        f"Conflicting duplicate annotation_id '{aid}' in {source_ref} "
                        "(kept first occurrence)."
                    )
                else:
                    msg = (
                        f"Conflicting payload for annotation_id '{aid}' in {source_ref} "
                        f"(kept row from {kept_source})."
                    )
                collision_records.append((existing, row, msg))

    eff_config = (
        _resolve_repo_config(repo_root, config)
        if repo_root is not None
        else (config or ProjectConfig())
    )
    eff_agent = (
        agent_name
        or eff_config.project_name
        or (repo_root.name if repo_root is not None else None)
    )

    if include_local and repo_root is not None:
        for subdir, ptype in subdirs:
            _ingest(
                _read_local_label_subdir(
                    repo_root,
                    subdir=subdir,
                    expected_producer_type=ptype,
                    sources=sources,
                    notes=notes,
                )
            )

    homes = _resolve_label_homes(
        agent=eff_agent,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    seen_prefixes: set[tuple[str, str]] = set()
    active_client: GcpClient | None = client

    def _get_client() -> GcpClient:
        nonlocal active_client
        if active_client is None:
            active_client = GcpClient()
        return active_client

    def _run_label_tasks(
        tasks: list[tuple[str, str, str, str]],
    ) -> None:
        if not tasks:
            return
        gcs_client = _get_client()

        def _fetch_label_task(
            billing_project: str,
            bucket: str,
            subdir_prefix: str,
            expected_producer_type: str,
        ) -> tuple[list[tuple[str, dict[str, Any]]], list[str], list[str]]:
            local_sources: list[str] = []
            local_notes: list[str] = []
            local_rows = _read_gcs_label_subdir(
                gcs_client,
                billing_project=billing_project,
                bucket=bucket,
                subdir_prefix=subdir_prefix,
                expected_producer_type=expected_producer_type,
                sources=local_sources,
                notes=local_notes,
            )
            return local_rows, local_sources, local_notes

        if len(tasks) > 1:
            with ThreadPoolExecutor(
                max_workers=max(1, min(HTTP_POOL_SIZE, len(tasks)))
            ) as pool:
                futures = [
                    pool.submit(
                        lambda ctx, bp, b, sp, pt: ctx.run(
                            _fetch_label_task, bp, b, sp, pt
                        ),
                        contextvars.copy_context(),
                        billing_project,
                        bucket,
                        subdir_prefix,
                        ptype,
                    )
                    for billing_project, bucket, subdir_prefix, ptype in tasks
                ]
                results = [fut.result() for fut in futures]
        else:
            results = [_fetch_label_task(*tasks[0])]

        for local_rows, local_sources, local_notes in results:
            sources.extend(local_sources)
            notes.extend(local_notes)
            _ingest(local_rows)

    if homes and eff_agent:
        home_tasks: list[tuple[str, str, str, str]] = []
        for home in homes:
            bucket = catalog_bucket_name(home)
            labels_prefix = f"evals/{eff_agent}/{_paths.LABELS_SUBDIR}/"
            seen_prefixes.add((bucket, labels_prefix))
            for subdir, ptype in subdirs:
                home_tasks.append((home, bucket, f"{labels_prefix}{subdir}/", ptype))
        _run_label_tasks(home_tasks)

    remote_locations = _discover_remote_label_locations(
        repo_root=repo_root,
        agent_name=eff_agent,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        client=active_client,
        seen_prefixes=seen_prefixes,
        notes=notes,
    )
    if remote_locations:
        remote_tasks = [
            (loc.billing_project, loc.bucket, f"{loc.labels_prefix}{subdir}/", ptype)
            for loc in remote_locations
            for subdir, ptype in subdirs
        ]
        _run_label_tasks(remote_tasks)

    ordered = sorted(
        merged_by_id.values(),
        key=lambda r: (str(r.get("create_time", "")), str(r["annotation_id"])),
    )
    return ordered, sources, list(dict.fromkeys(notes)), sources_by_id, collision_records


def find_remote_human_label(
    annotation_id: str,
    *,
    repo_root: Path | None,
    agent_name: str | None,
    config: ProjectConfig | None = None,
    project: str | None = None,
    catalog_project: str | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
    notes: list[str] | None = None,
) -> dict[str, Any] | None:
    """Best-effort lookup of an existing `HUMAN` label across remote GCS sources."""
    try:
        rows, _, load_notes, _, _ = _load_merged_labels(
            repo_root=repo_root,
            agent_name=agent_name,
            config=config,
            project=project,
            catalog_project=catalog_project,
            user_config_dir=user_config_dir,
            client=client,
            subdirs=((_paths.HUMAN_LABELS_SUBDIR, "HUMAN"),),
            include_local=False,
        )
    except (GcpHttpError, click.ClickException, OSError) as exc:
        if notes is not None:
            notes.append(f"Remote label lookup failed: {_format_sync_error(exc)}")
        return None
    if notes is not None:
        notes.extend(load_notes)
    for row in rows:
        if row.get("annotation_id") == annotation_id:
            return row
    return None


def list_run_labels(
    run_id: str,
    *,
    repo_root: Path | None = None,
    agent_name: str | None = None,
    config: ProjectConfig | None = None,
    case_id: str | None = None,
    trial_index: int | None = None,
    include_superseded: bool = False,
    producer_types: Collection[str] | None = None,
    project: str | None = None,
    catalog_project: str | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
    run_trajectory_ids: Collection[str] | None = None,
    initial_notes: Sequence[str] = (),
) -> dict[str, Any]:
    """Read, validate, merge, and resolve supersedes chains for a run's `Label` rows.

    Reads `<repo>/artifacts/labels/{human,external}/*.jsonl` locally plus
    configured home-catalog and remote `eval_sources` GCS label prefixes without
    ever touching `scores.jsonl` or automated metric rollups.
    """
    clean_run_id = run_id.strip()
    if not clean_run_id or _CONTROL_CHARS_INLINE.search(clean_run_id):
        raise CommandError("bad_param", "RUN must be a non-empty run ID.")
    if case_id is not None:
        case_id = case_id.strip()
        if not case_id or _CONTROL_CHARS_INLINE.search(case_id):
            raise CommandError("bad_param", "--case must not be empty.")
    if trial_index is not None and trial_index < 0:
        raise CommandError("bad_param", "--trial must be a non-negative integer.")

    wanted_producers: set[str] | None = None
    if producer_types is not None:
        wanted_producers = {p.strip().upper() for p in producer_types if p.strip()}
        invalid = wanted_producers - _LABEL_PRODUCERS
        if invalid:
            raise CommandError(
                "bad_param",
                f"Invalid producer type(s): {', '.join(sorted(invalid))}. "
                "Expected HUMAN or EXTERNAL.",
            )

    subdirs: list[tuple[str, str]] = []
    if wanted_producers is None or "HUMAN" in wanted_producers:
        subdirs.append((_paths.HUMAN_LABELS_SUBDIR, "HUMAN"))
    if wanted_producers is None or "EXTERNAL" in wanted_producers:
        subdirs.append((_paths.EXTERNAL_LABELS_SUBDIR, "EXTERNAL"))

    all_rows, sources, load_notes, sources_by_id, collision_records = _load_merged_labels(
        repo_root=repo_root,
        agent_name=agent_name,
        config=config,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        client=client,
        subdirs=subdirs,
    )
    notes: list[str] = [*initial_notes, *load_notes]
    if repo_root is None and not (
        (agent_name and agent_name.strip())
        or (config is not None and config.project_name and config.project_name.strip())
    ):
        notes.append(
            "No local agent repository or --agent was specified; "
            "pass -C/--directory or --agent to read trajectory labels."
        )

    for kept_row, conflicting_row, msg in collision_records:
        if _label_matches_run(
            kept_row, clean_run_id, run_trajectory_ids
        ) or _label_matches_run(conflicting_row, clean_run_id, run_trajectory_ids):
            notes.append(msg)

    run_rows = [
        row
        for row in all_rows
        if _label_matches_run(row, clean_run_id, run_trajectory_ids)
    ]
    superseded_all = _resolve_superseded_ids(run_rows)

    filtered_rows = [
        row
        for row in run_rows
        if _label_matches_case_and_trial(row, case_id=case_id, trial_index=trial_index)
    ]
    matched_ids = {str(r["annotation_id"]) for r in filtered_rows}
    superseded_ids = sorted(superseded_all & matched_ids)
    active_rows = [
        row for row in filtered_rows if str(row["annotation_id"]) not in superseded_all
    ]
    out_labels = filtered_rows if include_superseded else active_rows
    label_sources = {
        str(row["annotation_id"]): list(sources_by_id.get(str(row["annotation_id"]), ()))
        for row in out_labels
    }

    return {
        "schema": EVAL_LABELS_LIST_SCHEMA,
        "run_id": clean_run_id,
        "labels": out_labels,
        "label_sources": label_sources,
        "superseded_ids": superseded_ids,
        "total_count": len(filtered_rows),
        "active_count": len(active_rows),
        "sources": sources,
        "notes": list(dict.fromkeys(notes)),
    }
