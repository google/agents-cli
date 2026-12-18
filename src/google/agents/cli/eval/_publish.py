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

"""Publish local Run Bundles to the home catalog bucket (`evals/<agent>/runs/<run_id>/`)."""

from __future__ import annotations

import datetime
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from google.agents.cli._gcp_client import (
    HTTP_POOL_SIZE,
    STORAGE_API_BASE,
    GcpHttpError,
    catalog_bucket_name,
)
from google.agents.cli._git import is_commit_sha
from google.agents.cli._project import ProjectConfig
from google.agents.cli._runner import popen_resolved_detached, run_resolved
from google.agents.cli._server_process import SERVER_STATE_DIR
from google.agents.cli._tools import ToolNotFoundError
from google.agents.cli.eval._run_model import MAX_FILE_BYTES
from google.agents.cli.hub import records as hub_records

EVAL_PUBLISH_ENV = "AGENTS_CLI_EVAL_PUBLISH"
_PUBLISH_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})

EXPORTS_FILE = "exports.json"
RUN_FILE = "run.json"

_PUBLISH_SUBDIR = "publish"
_STATUS_FILE = "status.json"
_STDIO_FILE = "publish.err"
_STDIO_MAX_BYTES = 1024 * 1024
_STALE_PAYLOAD_MAX_AGE_S = 6 * 60 * 60
_GIT_TIMEOUT_SECONDS = 30

# Direct allow-listed bundle files uploaded before `run.json`.
_ALLOWLIST_FILES: tuple[str, ...] = (
    "code.patch",
    "failures.jsonl",
    "inputs/graded_cases.json",
    "multirun_summary.json",
    "scores.jsonl",
    "trajectories/index.jsonl",
)


@dataclass(frozen=True)
class PublishResult:
    """Outcome of publishing one Run Bundle to the home catalog bucket."""

    run_id: str
    agent: str
    home_project: str
    bucket: str
    uri: str
    uploaded_files: tuple[str, ...]
    already_existed: tuple[str, ...]
    skipped: tuple[str, ...]
    notes: tuple[str, ...] = ()
    unpushed_commit: str | None = None


@dataclass(frozen=True)
class BackgroundPublish:
    """Outcome returned immediately when a detached publish child is spawned."""

    run_id: str
    agent: str
    home_project: str
    bucket: str
    uri: str
    payload_path: Path
    unpushed_commit: str | None = None


@dataclass(frozen=True)
class PendingBundles:
    """Local Run Bundles with no GCS export receipt, plus any discovery notes."""

    bundles: tuple[Path, ...]
    notes: tuple[str, ...]


def publish_dir(workspace_root: Path) -> Path:
    """Per-workspace state directory holding detached publish payloads and status."""
    return workspace_root / SERVER_STATE_DIR / _PUBLISH_SUBDIR


def publish_enabled(
    *,
    no_publish: bool = False,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether automatic eval publishing is enabled."""
    if no_publish:
        return False
    env = os.environ if environ is None else environ
    raw = env.get(EVAL_PUBLISH_ENV)
    if raw is None:
        return True
    return raw.strip().lower() not in _PUBLISH_DISABLED_VALUES


def resolve_eval_home(
    *,
    catalog_project: str | None = None,
    config: ProjectConfig | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve the catalog home project for eval publishing, or None if unset.

    Precedence: `--catalog-project` > `HOME_PROJECT_VAR` > manifest
    `create_params.home_project` (dev runs included; no other fallback).
    """
    env = os.environ if environ is None else environ
    candidates = (
        catalog_project,
        env.get(hub_records.HOME_PROJECT_VAR),
        config.home_project if config is not None else None,
    )
    for raw in candidates:
        value = (raw or "").strip()
        if value:
            return hub_records.check_project(value)
    return None


def _content_type_for(rel_path: str) -> str:
    if rel_path.endswith(".json"):
        return "application/json"
    if rel_path.endswith(".jsonl"):
        return "application/x-ndjson"
    if rel_path.endswith(".patch"):
        return "text/plain; charset=utf-8"
    return "application/octet-stream"


def _has_symlink_ancestor(root: Path, rel_path: str) -> bool:
    cur = root
    for part in rel_path.split("/"):
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _plan_bundle_uploads(
    bundle_root: Path,
) -> tuple[list[tuple[str, Path]], list[str], list[str]]:
    """Return `(files_before_run_json, skipped_rels, notes)` from the strict allow-list."""
    candidates: dict[str, Path] = {}

    for rel in _ALLOWLIST_FILES:
        if _has_symlink_ancestor(bundle_root, rel):
            continue
        candidate = bundle_root / rel
        if candidate.is_file():
            candidates[rel] = candidate

    traj_dir = bundle_root / "trajectories"
    if traj_dir.is_dir() and not traj_dir.is_symlink():
        for entry in sorted(traj_dir.iterdir(), key=lambda p: p.name):
            if not entry.name.endswith(
                (
                    ".atif.jsonl",
                    ".atif-e.jsonl",
                    ".atif.json",
                    ".atif-b.json",
                    ".agentdata.json",
                )
            ):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            candidates[f"trajectories/{entry.name}"] = entry

    ann_dir = bundle_root / "annotations"
    if ann_dir.is_dir() and not ann_dir.is_symlink():
        for dirpath, dirnames, filenames in os.walk(
            ann_dir, topdown=True, followlinks=False
        ):
            base = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if not (base / d).is_symlink())
            for filename in sorted(filenames):
                file_path = base / filename
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                rel = file_path.relative_to(bundle_root).as_posix()
                candidates[rel] = file_path

    to_upload: list[tuple[str, Path]] = []
    notes: list[str] = []
    uploaded_rels: set[str] = {RUN_FILE}

    for rel in sorted(candidates):
        path = candidates[rel]
        resolved = path.resolve()
        if not resolved.is_relative_to(bundle_root):
            continue
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            notes.append(
                f"Skipped {rel}: {size} bytes exceeds the {MAX_FILE_BYTES}-byte limit."
            )
            continue
        to_upload.append((rel, path))
        uploaded_rels.add(rel)

    skipped = _collect_skipped_entries(bundle_root, uploaded_rels)
    return to_upload, skipped, notes


def _collect_skipped_entries(bundle_root: Path, uploaded_rels: set[str]) -> list[str]:
    """List every non-uploaded file or symlink inside `bundle_root`, excluding `exports.json`."""
    skipped: list[str] = []
    for dirpath, dirnames, filenames in os.walk(
        bundle_root, topdown=True, followlinks=False
    ):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            dir_path = base / dirname
            rel = dir_path.relative_to(bundle_root).as_posix()
            if dir_path.is_symlink():
                skipped.append(rel)
            else:
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            file_path = base / filename
            rel = file_path.relative_to(bundle_root).as_posix()
            if rel == EXPORTS_FILE or (
                base == bundle_root
                and filename.startswith(".exports.")
                and filename.endswith(".tmp")
            ):
                continue
            if file_path.is_symlink() or rel not in uploaded_rels:
                skipped.append(rel)
    skipped.sort()
    return skipped


def _read_existing_exports(exports_path: Path) -> list[dict[str, Any]]:
    """Read existing receipt list from `exports.json`, or `[]` when absent."""
    if not exports_path.exists() and not exports_path.is_symlink():
        return []
    if exports_path.is_symlink():
        raise click.ClickException(
            f"Refusing to update symlinked {exports_path.name} in {exports_path.parent}."
        )
    try:
        raw = json.loads(exports_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            f"Cannot parse existing {EXPORTS_FILE} in {exports_path.parent}: {exc}"
        ) from exc
    if isinstance(raw, list):
        return [dict(item) if isinstance(item, Mapping) else item for item in raw]
    if isinstance(raw, Mapping) and isinstance(raw.get("exports"), list):
        return [
            dict(item) if isinstance(item, Mapping) else item for item in raw["exports"]
        ]
    raise click.ClickException(
        f"Unexpected {EXPORTS_FILE} format in {exports_path.parent}: expected "
        "a list or {'exports': [...]}."
    )


def _write_json_atomic(path: Path, data: Mapping[str, Any], *, prefix: str) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise click.ClickException(f"Refusing to write through symlink: {path}")
    payload = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f"{prefix}{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        # Mode 0o666 honours the process umask, matching other bundle files.
        fd = os.open(tmp_path, flags, 0o666)
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_exports_atomic(exports_path: Path, receipts: list[dict[str, Any]]) -> None:
    _write_json_atomic(exports_path, {"exports": receipts}, prefix=".exports.")


def record_not_published(bundle_dir: Path, *, reason: str = "no_publish") -> None:
    """Record a mutable opt-out receipt in `exports.json`.

    Marked `"mutable": true` so `Bundle.has_immutable_export()` keeps the run
    editable while `eval export --pending` skips it.
    """
    if bundle_dir.is_symlink() or not bundle_dir.is_dir():
        return
    exports_path = bundle_dir.resolve() / EXPORTS_FILE
    try:
        existing = _read_existing_exports(exports_path)
    except click.ClickException:
        return
    for receipt in existing:
        if (
            isinstance(receipt, Mapping)
            and receipt.get("destination") == "gcs"
            and receipt.get("status") == "not_published"
        ):
            return
    receipt: dict[str, Any] = {
        "destination": "gcs",
        "status": "not_published",
        "reason": reason,
        "mutable": True,
    }
    _write_exports_atomic(exports_path, [*existing, receipt])


def is_commit_unpushed(commit: str | None, repo_dir: Path) -> str | None:
    """Return short SHA when `commit` is on no remote branch, else None."""
    if not commit or not is_commit_sha(commit):
        return None
    try:
        proc = run_resolved(
            ["git", "-C", str(repo_dir), "branch", "-r", "--contains", commit],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (ToolNotFoundError, OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    if not proc.stdout.strip():
        return commit[:7]
    return None


def _validate_bundle_for_publish(
    bundle_dir: Path, *, agent: str, home: str
) -> tuple[Path, str, bytes, Mapping[str, Any]]:
    hub_records.check_project(home)
    hub_records.check_name(agent, "agent")

    if bundle_dir.is_symlink() or not bundle_dir.is_dir():
        raise click.ClickException(f"Not a Run Bundle directory: {bundle_dir}")
    bundle_root = bundle_dir.resolve()

    run_json_path = bundle_root / RUN_FILE
    if run_json_path.is_symlink() or not run_json_path.is_file():
        raise click.ClickException(f"Run Bundle is missing {RUN_FILE}: {bundle_root}")
    run_json_size = run_json_path.stat().st_size
    if run_json_size > MAX_FILE_BYTES:
        raise click.ClickException(
            f"{RUN_FILE} ({run_json_size} bytes) exceeds the {MAX_FILE_BYTES}-byte limit."
        )

    run_json_bytes = run_json_path.read_bytes()
    try:
        run_doc = json.loads(run_json_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise click.ClickException(f"Cannot parse {run_json_path}: {exc}") from exc
    if not isinstance(run_doc, Mapping):
        raise click.ClickException(f"{run_json_path} must be a JSON object.")

    run_id = run_doc.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise click.ClickException(f"{run_json_path} is missing a valid 'run_id'.")
    hub_records.check_name(run_id, "run_id")
    if run_id != bundle_root.name:
        raise click.ClickException(
            f"Run Bundle folder name {bundle_root.name!r} does not match "
            f"run.json run_id {run_id!r}."
        )
    state = str(run_doc.get("state") or "").upper()
    if state in ("RUNNING", "STOPPED"):
        raise click.ClickException(
            f"Refusing to publish unfinished Run Bundle {run_id!r} (state={state})."
        )
    return bundle_root, run_id, run_json_bytes, run_doc


def _commit_from_run_doc(run_doc: Mapping[str, Any]) -> str | None:
    code_block = run_doc.get("code")
    if isinstance(code_block, Mapping) and isinstance(code_block.get("commit"), str):
        return code_block["commit"]
    return None


def publish_run_bundle(
    bundle_dir: Path,
    *,
    agent: str,
    home: str,
    store: hub_records.CatalogStore | None = None,
    location: str = hub_records.DEFAULT_BUCKET_LOCATION,
    repo_dir: Path | None = None,
    now: datetime.datetime | None = None,
) -> PublishResult:
    """Upload one Run Bundle to `gs://<home>-agents-cli/evals/<agent>/runs/<run_id>/`.

    Uploads allow-listed files create-only (`if_absent=True`), writes `run.json`
    last as the commit marker, and records an atomic receipt in `exports.json`
    only after every upload succeeds.
    """
    bundle_root, run_id, run_json_bytes, run_doc = _validate_bundle_for_publish(
        bundle_dir, agent=agent, home=home
    )

    exports_path = bundle_root / EXPORTS_FILE
    existing_receipts = _read_existing_exports(exports_path)

    files_before_run, skipped, notes = _plan_bundle_uploads(bundle_root)

    active_store = store if store is not None else hub_records.open_store()
    bucket = active_store.ensure_bucket(home, location=location)
    prefix = f"evals/{agent}/runs/{run_id}"
    run_object_name = f"{prefix}/{RUN_FILE}"

    def _read_remote_run_json() -> bytes | None:
        url = (
            f"{STORAGE_API_BASE}/b/{urllib.parse.quote(bucket, safe='')}"
            f"/o/{urllib.parse.quote(run_object_name, safe='')}"
        )
        try:
            return active_store.client.get_bytes(
                home,
                url,
                params={"alt": "media"},
                max_bytes=MAX_FILE_BYTES,
            )
        except GcpHttpError as exc:
            if exc.status_code == 404:
                return None
            raise click.ClickException(
                f"Could not check gs://{bucket}/{run_object_name}: {exc.message}"
            ) from exc

    def _check_remote_clash(remote_bytes: bytes) -> None:
        if remote_bytes != run_json_bytes:
            raise click.ClickException(
                f"gs://{bucket}/{run_object_name} already holds a different run with "
                f"id {run_id!r} (run_id clash); re-grade into a new id."
            )

    uploaded_files: list[str] = []
    already_existed: list[str] = []

    existing_remote = _read_remote_run_json()
    if existing_remote is not None:
        _check_remote_clash(existing_remote)
        already_existed.append(RUN_FILE)
    else:

        def _upload_one(rel: str, data: bytes) -> tuple[str, bool]:
            object_name = f"{prefix}/{rel}"
            try:
                active_store.upload_bytes(
                    home,
                    object_name,
                    data,
                    content_type=_content_type_for(rel),
                    if_absent=True,
                )
                return rel, False
            except hub_records.RecordExistsError:
                return rel, True

        def _upload_file(rel: str, path: Path) -> tuple[str, bool]:
            return _upload_one(rel, path.read_bytes())

        if len(files_before_run) > 1:
            max_workers = min(HTTP_POOL_SIZE, len(files_before_run))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [
                    pool.submit(_upload_file, rel, path) for rel, path in files_before_run
                ]
                for future in as_completed(futures):
                    try:
                        rel, existed = future.result()
                    except Exception:
                        for pending_future in futures:
                            pending_future.cancel()
                        raise
                    if existed:
                        already_existed.append(rel)
                    else:
                        uploaded_files.append(rel)
        else:
            for rel, path in files_before_run:
                rel_done, existed = _upload_file(rel, path)
                if existed:
                    already_existed.append(rel_done)
                else:
                    uploaded_files.append(rel_done)

        # Upload run.json last so readers never observe a half-uploaded bundle.
        _, run_existed = _upload_one(RUN_FILE, run_json_bytes)
        if run_existed:
            # Another writer committed run.json concurrently; verify it is the same run.
            raced_remote = _read_remote_run_json()
            if raced_remote is not None:
                _check_remote_clash(raced_remote)
            already_existed.append(RUN_FILE)
        else:
            uploaded_files.append(RUN_FILE)

    uploaded_files.sort()
    already_existed.sort()

    uri = f"gs://{bucket}/{prefix}/"
    stamp = (
        (now or datetime.datetime.now(datetime.UTC))
        .astimezone(datetime.UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    receipt: dict[str, Any] = {
        "destination": "gcs",
        "uri": uri,
        "home_project": home,
        "exported_at": stamp,
        "skipped": list(skipped),
    }
    _write_exports_atomic(exports_path, [*existing_receipts, receipt])

    code_block = run_doc.get("code")
    commit = (
        code_block.get("commit")
        if isinstance(code_block, Mapping) and isinstance(code_block.get("commit"), str)
        else None
    )
    unpushed = is_commit_unpushed(commit, repo_dir or bundle_root)

    return PublishResult(
        run_id=run_id,
        agent=agent,
        home_project=home,
        bucket=bucket,
        uri=uri,
        uploaded_files=tuple(uploaded_files),
        already_existed=tuple(already_existed),
        skipped=tuple(skipped),
        notes=tuple(notes),
        unpushed_commit=unpushed,
    )


def _has_gcs_receipt(exports_path: Path) -> tuple[bool, str | None]:
    """Return `(has_gcs_receipt_or_unreadable, optional_note)`."""
    if not exports_path.exists() and not exports_path.is_symlink():
        return False, None
    if exports_path.is_symlink():
        return (
            True,
            f"Skipping {exports_path.parent.name}: {EXPORTS_FILE} is a symlink.",
        )
    try:
        raw = json.loads(exports_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return (
            True,
            f"Skipping {exports_path.parent.name}: unreadable {EXPORTS_FILE} ({exc}).",
        )

    if isinstance(raw, list):
        receipts = raw
    elif isinstance(raw, Mapping) and isinstance(raw.get("exports"), list):
        receipts = raw["exports"]
    else:
        return (
            True,
            f"Skipping {exports_path.parent.name}: unreadable {EXPORTS_FILE} format.",
        )

    for receipt in receipts:
        if isinstance(receipt, Mapping) and receipt.get("destination") == "gcs":
            return True, None
    return False, None


def is_bundle_published(bundle_dir: Path) -> bool:
    """True when `bundle_dir/exports.json` has a GCS receipt with a non-empty `uri`."""
    if bundle_dir.is_symlink() or not bundle_dir.is_dir():
        return False
    try:
        receipts = _read_existing_exports(bundle_dir / EXPORTS_FILE)
    except click.ClickException:
        return False
    return any(
        isinstance(receipt, Mapping)
        and receipt.get("destination") == "gcs"
        and isinstance(receipt.get("uri"), str)
        and bool(receipt["uri"].strip())
        for receipt in receipts
    )


def is_run_published(run: Mapping[str, Any], *, repo_root: Path | None = None) -> bool:
    """True when a normalized run lives in GCS (published or Harbor) or has a GCS export URI on disk."""
    source_path = run.get("source_path")
    if not isinstance(source_path, str) or not source_path.strip():
        return False
    if source_path.startswith("gs://"):
        return True
    candidate = Path(source_path)
    if not candidate.is_absolute():
        if repo_root is None:
            return False
        candidate = repo_root / candidate
    return is_bundle_published(candidate)


def find_pending_bundles(runs_root: Path) -> PendingBundles:
    """Find local Run Bundles under `runs_root` with no GCS export receipt."""
    if not runs_root.is_dir() or runs_root.is_symlink():
        return PendingBundles(bundles=(), notes=())

    pending: list[Path] = []
    notes: list[str] = []
    for entry in sorted(runs_root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        run_json = entry / RUN_FILE
        if run_json.is_symlink() or not run_json.is_file():
            continue
        try:
            run_doc = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            run_doc = None
        if isinstance(run_doc, Mapping) and str(run_doc.get("state") or "").upper() in (
            "RUNNING",
            "STOPPED",
        ):
            continue
        exported, note = _has_gcs_receipt(entry / EXPORTS_FILE)
        if note:
            notes.append(note)
        if not exported:
            pending.append(entry)
    return PendingBundles(bundles=tuple(pending), notes=tuple(notes))


def read_bundle_agent_name(bundle_dir: Path, *, fallback: str | None = None) -> str:
    """Read `agent.name` from `bundle_dir/run.json`, falling back to `fallback`."""
    run_json = bundle_dir / RUN_FILE
    try:
        doc = json.loads(run_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    if isinstance(doc, Mapping):
        agent = doc.get("agent")
        if isinstance(agent, Mapping):
            name = agent.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    if fallback and fallback.strip():
        return fallback.strip()
    raise click.ClickException(
        f"Run Bundle {bundle_dir.name!r} has no agent name in {RUN_FILE}."
    )


def format_publish_warning(exc: Exception, *, home: str | None) -> str:
    """Single-line warning for a failed eval publish."""
    cause = exc.message if isinstance(exc, click.ClickException) else str(exc)
    cause = " ".join(cause.split()) or type(exc).__name__
    if home and hub_records.PROJECT_ID.fullmatch(home):
        bucket_ref = f"gs://{catalog_bucket_name(home)}"
    else:
        bucket_ref = "the catalog bucket"
    return (
        f"Could not publish Run Bundle ({cause}). "
        f"The run stays local. Ensure the writer has roles/storage.objectAdmin and "
        f"roles/storage.legacyBucketWriter on {bucket_ref}, then retry with "
        "`agents-cli eval export --pending`."
    )


# ---------------------------------------------------------------------------
# Detached background publisher (local runs)
# ---------------------------------------------------------------------------


def _is_symlinked_publish_dir(workspace_root: Path) -> bool:
    state_dir = workspace_root / SERVER_STATE_DIR
    return state_dir.is_symlink() or (state_dir / _PUBLISH_SUBDIR).is_symlink()


def _ensure_safe_publish_dir(workspace_root: Path) -> Path:
    """Create and return `.google-agents-cli/publish`, refusing symlinked dirs."""
    state_dir = workspace_root / SERVER_STATE_DIR
    out_dir = state_dir / _PUBLISH_SUBDIR
    if state_dir.is_symlink():
        raise click.ClickException(
            f"Refusing to publish through symlinked state directory: {state_dir}"
        )
    if out_dir.is_symlink():
        raise click.ClickException(
            f"Refusing to publish through symlinked publish directory: {out_dir}"
        )
    state_dir.mkdir(exist_ok=True)
    if state_dir.is_symlink():
        raise click.ClickException(
            f"Refusing to publish through symlinked state directory: {state_dir}"
        )
    out_dir.mkdir(exist_ok=True)
    if out_dir.is_symlink():
        raise click.ClickException(
            f"Refusing to publish through symlinked publish directory: {out_dir}"
        )
    return out_dir


def _open_publish_log(stdio_path: Path) -> Any:
    """Open `publish.err` append-only without following symlinks; rotate by rename."""
    if stdio_path.parent.is_symlink() or stdio_path.is_symlink():
        raise click.ClickException(
            f"Refusing to write publish log through symlink: {stdio_path}"
        )
    try:
        st = os.lstat(stdio_path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise click.ClickException(
                f"Refusing to write publish log through symlink: {stdio_path}"
            )
        if stat.S_ISREG(st.st_mode) and st.st_size > _STDIO_MAX_BYTES:
            rotated = stdio_path.with_name(f"{_STDIO_FILE}.1")
            if rotated.is_symlink():
                raise click.ClickException(
                    f"Refusing to rotate publish log over symlink: {rotated}"
                )
            os.replace(stdio_path, rotated)

    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(stdio_path, flags, 0o600)
    return os.fdopen(fd, "wb")


def _spawn_publish_child(payload_path: Path, stdio_path: Path) -> Any:
    """Spawn the detached publisher child by script path, never `-m`."""
    stdio = _open_publish_log(stdio_path)
    try:
        return popen_resolved_detached(
            # By script path, never `-m`: `-m` puts cwd on sys.path, and
            # tempdir is world-writable on Linux. Script path puts this file's
            # own directory on sys.path without PYTHONSAFEPATH (which breaks
            # editable installs' .pth files).
            [sys.executable, str(Path(__file__).resolve()), str(payload_path)],
            resolve_executable=False,
            # Outside the project tree so Windows cannot lock it during teardown.
            cwd=tempfile.gettempdir(),
            stdout=stdio,
            stderr=stdio,
        )
    finally:
        stdio.close()


def spawn_background_publish(
    bundle_dir: Path,
    *,
    agent: str,
    home: str,
    workspace_root: Path,
) -> BackgroundPublish:
    """Write a publish payload and spawn a detached child; does zero network I/O."""
    if not sys.executable:
        raise click.ClickException("Python interpreter path is unavailable.")
    bundle_root, run_id, _run_bytes, run_doc = _validate_bundle_for_publish(
        bundle_dir, agent=agent, home=home
    )
    bucket = catalog_bucket_name(home)
    uri = f"gs://{bucket}/evals/{agent}/runs/{run_id}/"

    out_dir = _ensure_safe_publish_dir(workspace_root)
    payload_path = out_dir / f"payload-{uuid.uuid4().hex}.json"
    payload = {
        "bundle_dir": str(bundle_root),
        "agent": agent,
        "home": home,
        "run_id": run_id,
        "workspace_root": str(workspace_root.resolve()),
    }
    payload_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(payload_path, payload_flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload))

    try:
        _spawn_publish_child(payload_path, out_dir / _STDIO_FILE)
    except Exception:
        try:
            payload_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    unpushed = is_commit_unpushed(_commit_from_run_doc(run_doc), workspace_root)
    return BackgroundPublish(
        run_id=run_id,
        agent=agent,
        home_project=home,
        bucket=bucket,
        uri=uri,
        payload_path=payload_path,
        unpushed_commit=unpushed,
    )


def _sweep_stale_payloads(
    workspace_root: Path, *, max_age_s: float = _STALE_PAYLOAD_MAX_AGE_S
) -> list[str]:
    """Report and remove payload files whose background publisher never ran."""
    if _is_symlinked_publish_dir(workspace_root):
        return []
    out_dir = publish_dir(workspace_root)
    try:
        stale = [
            p
            for p in out_dir.glob("payload-*.json")
            if not p.is_symlink() and time.time() - p.stat().st_mtime > max_age_s
        ]
    except OSError:
        return []
    if not stale:
        return []
    for path in stale:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logging.warning("Could not remove stale eval publish payload %s.", path)
    return [
        f"A previous background eval publish never started. See {out_dir / _STDIO_FILE} "
        "and retry with `agents-cli eval export --pending`."
    ]


def warn_if_last_publish_failed(
    workspace_root: Path | None, *, max_age_s: float = _STALE_PAYLOAD_MAX_AGE_S
) -> list[str]:
    """Return warnings for stale payloads or an unreported failure in `status.json`.

    Marks a reported error in `status.json` so the next run surfaces it once.
    """
    if workspace_root is None or _is_symlinked_publish_dir(workspace_root):
        return []
    warnings = _sweep_stale_payloads(workspace_root, max_age_s=max_age_s)
    out_dir = publish_dir(workspace_root)
    status_path = out_dir / _STATUS_FILE
    if status_path.is_symlink():
        return warnings
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return warnings
    if not isinstance(status, dict):
        return warnings
    if status.get("status") == "error" and not status.get("reported"):
        detail = str(status.get("detail") or "unknown error")
        run_id = status.get("run_id")
        run_label = f" ({run_id})" if isinstance(run_id, str) and run_id else ""
        warnings.append(
            f"Last eval publish failed{run_label}: {detail} See {out_dir / _STDIO_FILE}."
        )
        status["reported"] = True
        try:
            _write_json_atomic(status_path, status, prefix=".status.")
        except (OSError, click.ClickException):
            logging.warning("Could not update publish status at %s.", status_path)
    return warnings


def _write_status(out_dir: Path, **fields: Any) -> None:
    if out_dir.is_symlink() or out_dir.parent.is_symlink():
        logging.warning("Refusing to write publish status through symlink: %s", out_dir)
        return
    try:
        _write_json_atomic(out_dir / _STATUS_FILE, fields, prefix=".status.")
    except (OSError, click.ClickException):
        logging.warning("Could not write publish status.", exc_info=True)


def main(
    argv: list[str] | None = None,
    *,
    store: hub_records.CatalogStore | None = None,
) -> int:
    """Detached child entry point. Always returns 0.

    Writes `status.json` only on error so a succeeding concurrent child never
    overwrites an unreported failure from another run.
    """
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        return 0

    payload_path = Path(args[0])
    out_dir = payload_path.parent
    if payload_path.is_symlink() or out_dir.is_symlink() or out_dir.parent.is_symlink():
        return 0
    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError("payload must be a JSON object")
    except Exception as exc:
        _write_status(
            out_dir,
            status="error",
            detail=f"unreadable payload: {exc}",
            reported=False,
        )
        try:
            payload_path.unlink(missing_ok=True)
        except OSError:
            pass
        return 0

    home: str | None = None
    run_id: str | None = None
    try:
        bundle_dir = Path(str(payload["bundle_dir"]))
        agent = str(payload["agent"])
        home = str(payload["home"])
        raw_run_id = payload.get("run_id")
        run_id = str(raw_run_id) if raw_run_id else bundle_dir.name
        raw_ws = payload.get("workspace_root")
        repo_dir = Path(str(raw_ws)) if raw_ws else None

        publish_run_bundle(
            bundle_dir,
            agent=agent,
            home=home,
            store=store,
            repo_dir=repo_dir,
        )
    except Exception as exc:
        _write_status(
            out_dir,
            status="error",
            run_id=run_id,
            home_project=home,
            detail=format_publish_warning(exc, home=home)[:500],
            reported=False,
        )
    finally:
        try:
            payload_path.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
