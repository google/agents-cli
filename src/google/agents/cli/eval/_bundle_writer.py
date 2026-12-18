# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""HTTP multi-turn `/run_sse` replay and RFC-1226 Run Bundle writer.

Runs each `(case, trial_index)` in a fresh ADK session over HTTP `/run_sse`,
converts streamed runtime-contract events to ATIF via
`google.agent_eval.events.events_to_atif`, and writes a self-contained
RFC-1226 Run Bundle under `artifacts/runs/<run_id>/`.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import enum
import fnmatch
import hashlib
import importlib.metadata
import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlparse

import click
import requests

from google.agents.cli import _internal_loader
from google.agents.cli._adk_client import (
    _RUN_SSE_TIMEOUT,
    create_session,
    fetch_app_info,
    fetch_list_apps,
    format_session_create_error,
    run_sse,
)
from google.agents.cli._click import is_set_on_command_line
from google.agents.cli._local_repos import discover_adk_agents
from google.agents.cli._project import has_manifest
from google.agents.cli._remote import build_remote_headers, resolve_agent_endpoints
from google.agents.cli._runner import popen_resolved_detached, run_resolved
from google.agents.cli._server_process import terminate_tree, wait_until_serving
from google.agents.cli._tools import ToolNotFoundError
from google.agents.cli.eval._dataset_catalog import DatasetCatalog
from google.agents.cli.eval._evalset_loader import LoadedDataset, load_dataset
from google.agents.cli.eval._run_model import (
    build_agent_config_from_agents,
    candidate_fingerprint,
)
from google.agents.cli.eval.eval_utils import load_eval_dotenv

DEFAULT_APP_NAME = "app"
DEFAULT_EVAL_USER_ID = "eval-cli-user"
DEFAULT_TURN_TIMEOUT: float = float(_RUN_SSE_TIMEOUT)
_DEFAULT_TIMEOUT_RETRIES = 1
_TIMEOUT_RETRY_BACKOFF_SECONDS = 1.0
EVAL_TELEMETRY_PATH_ENV = "AGENTS_CLI_EVAL_TELEMETRY_PATH"
_FALLBACK_ROOT_AGENT_NAME = "root_agent"
_BARE_SERVER_STARTUP_TIMEOUT = 90.0
CODE_PATCH_FILE = "code.patch"
CODE_PATCH_MAX_BYTES = 256 * 1024

_SOURCE_EXTENSIONS = frozenset(
    {
        # Agent and tool implementation files
        ".py",
        ".go",
        ".ts",
        ".tsx",
        ".js",
        ".mjs",
        ".cjs",
        ".java",
        ".kt",
        ".kts",
        # Prompt, instruction, schema, and config files loaded by the agent
        ".txt",
        ".md",
        ".yaml",
        ".yml",
        ".json",
        ".toml",
        ".jinja",
        ".jinja2",
        ".j2",
        ".prompt",
        ".sql",
    }
)
_SOURCE_SKIP_DIRS = frozenset(
    {
        "__pycache__",
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".eggs",
        "node_modules",
        "dist",
        "build",
        "target",
        ".gradle",
        ".kotlin",
        ".idea",
        ".vscode",
        ".google-agents-cli",
        "artifacts",
        "tests",
        "test",
        "__tests__",
    }
)
_SOURCE_SKIP_FILENAMES = frozenset(
    {
        "conftest.py",
        "package-lock.json",
        "test_config.json",
    }
)
_SOURCE_SKIP_GLOBS = (
    "credentials*.json",
    "service-account*.json",
    "service_account*.json",
    "client_secret*.json",
    "*-key.json",
    "*-key-*.json",
    "*_key.json",
    "*_key_*.json",
    "key.json",
    "*apikey*.json",
    "*api_key*.json",
    "*api-key*.json",
    "token*.json",
    "*.token",
    "secrets.json",
    "secrets.y*ml",
    "*.pem",
    "*.key",
    "*.p12",
    "*.evalset.json",
    "*.test.json",
)
_MAX_SOURCE_FILE_BYTES = 1 * 1024 * 1024
_MAX_SOURCE_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_SOURCE_FILES = 2000

# In-progress local run heartbeat cadence and staleness cutoff (6 missed beats).
RUNNING_HEARTBEAT_SECONDS = 10.0
LOCAL_RUNNING_STALE_SECONDS = 60.0
_HEARTBEAT_WRITE_LOCK = threading.Lock()


def _build_initial_running_record(
    *,
    run_id: str,
    started: datetime.datetime,
    dataset: LoadedDataset,
    trials: int,
    resolved_agent_name: str,
    framework: str | None,
    language: str | None,
    endpoint: str | None,
    definition_version: str | None,
    definition_scope: dict[str, Any] | None,
    agent_config: dict[str, Any] | None = None,
    code: Any | None,
    batch_id: str | None,
    labels: Mapping[str, str] | None,
    raw_format: str | None,
    trajectory_format: TrajectoryFormat,
    replay: ReplayMode,
    configured_model: str | None,
    user_simulator: dict[str, Any] | None = None,
    records: Any,
) -> Any:
    """Build the initial `state="RUNNING"` RunRecord written before trials execute."""
    total_trials = len(dataset.cases) * trials
    fingerprint, _ = candidate_fingerprint(
        {},
        {
            "name": resolved_agent_name,
            "model_name": configured_model,
            "kwargs": {"definition_version": definition_version}
            if definition_version
            else {},
        },
    )
    started_iso = records.format_time(started)
    return records.RunRecord(
        run_id=run_id,
        revision=1,
        kind="inference",
        raw_format=raw_format,
        trajectory_format=trajectory_format,
        batch_id=batch_id,
        display_name=dataset.display_name,
        candidate={
            "name": resolved_agent_name,
            "fingerprint": fingerprint,
        },
        state="RUNNING",
        create_time=started_iso,
        start_time=started_iso,
        updated_at=started_iso,
        engine=records.Engine(name="agents-cli", version=_cli_version()),
        agent=records.AgentRef(
            name=resolved_agent_name,
            framework=framework,
            language=language,
            endpoint=endpoint,
            definition_version=definition_version,
            definition_scope=definition_scope,
            config=agent_config,
        ),
        code=code,
        dataset=records.DatasetRef(
            id=dataset.dataset_id,
            name=dataset.display_name,
            version=dataset.dataset_version,
            uri=str(dataset.path),
            case_count=len(dataset.cases),
        ),
        selection=(
            records.Selection(case_ids=list(dataset.selected_case_ids))
            if dataset.selected_case_ids is not None
            else None
        ),
        inference=records.InferenceInfo(
            configured_model=configured_model,
            trials_per_case=trials,
            replay=replay,
            user_simulator=user_simulator,
        ),
        labels=dict(labels) if labels else None,
        counts=records.Counts(
            scheduled=total_trials,
            trajectories=0,
            agent_errors=0,
            infra_excluded=0,
            graded=0,
            judge_errors=0,
        ),
    )


class _RunningRunTracker:
    """Maintains an in-progress `run.json` with trial counts and a periodic heartbeat."""

    def __init__(
        self,
        run_dir: Path,
        initial_record: Any,
        *,
        bundle_io: Any,
        records: Any,
        heartbeat_interval: float = RUNNING_HEARTBEAT_SECONDS,
    ) -> None:
        self._writer = bundle_io.BundleWriter(run_dir)
        self._records = records
        self._record = initial_record
        self._interval = heartbeat_interval
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._closed = False

    def start(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._writer.write_run(self._record)
            self._started = True
        if self._interval > 0:
            self._thread = threading.Thread(
                target=self._heartbeat_loop,
                name="eval-run-heartbeat",
                daemon=True,
            )
            self._thread.start()

    def record_outcome(self, *, ok: bool) -> None:
        now_iso = self._records.format_time(datetime.datetime.now(datetime.UTC))
        with self._lock:
            if self._closed or not self._started:
                return
            counts = self._record.counts or self._records.Counts()
            next_counts = counts.model_copy(
                update={
                    "trajectories": (counts.trajectories or 0) + (1 if ok else 0),
                    "agent_errors": (counts.agent_errors or 0) + (0 if ok else 1),
                }
            )
            self._record = self._record.model_copy(
                update={"counts": next_counts, "updated_at": now_iso}
            )
            self._write_locked()

    def mark_stopped(self, *, error: str | None = None) -> None:
        self._stop.set()
        now_iso = self._records.format_time(datetime.datetime.now(datetime.UTC))
        with self._lock:
            self._closed = True
            if not self._started:
                return
            updates: dict[str, Any] = {
                "state": "STOPPED",
                "updated_at": now_iso,
                "end_time": now_iso,
            }
            if error:
                updates["error"] = error
            self._record = self._record.model_copy(update=updates)
            self._write_locked()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._closed = True
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self._interval):
            now_iso = self._records.format_time(datetime.datetime.now(datetime.UTC))
            with self._lock:
                if self._closed or not self._started:
                    return
                self._record = self._record.model_copy(update={"updated_at": now_iso})
                self._write_locked()

    def _write_locked(self) -> None:
        try:
            self._writer.write_run(self._record)
        except OSError:
            logging.debug("Could not update running run.json", exc_info=True)


def _atomic_write_json(path: Path, doc: Mapping[str, Any]) -> None:
    """Write `doc` to `path` via a unique sibling temp file and atomic replace."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(
                (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            )
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def mark_run_stopped(
    run_dir: Path,
    *,
    error: str | None = None,
    now: datetime.datetime | None = None,
) -> None:
    """Transition an on-disk `state="RUNNING"` run.json to `state="STOPPED"` atomically."""
    run_file = run_dir / "run.json"
    with _HEARTBEAT_WRITE_LOCK:
        try:
            doc = json.loads(run_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(doc, dict) or str(doc.get("state") or "").upper() != "RUNNING":
            return
        stamp = (now or datetime.datetime.now(datetime.UTC)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        doc["state"] = "STOPPED"
        doc["updated_at"] = stamp
        doc["end_time"] = stamp
        if error:
            doc["error"] = error
        try:
            _atomic_write_json(run_file, doc)
        except OSError:
            pass


def touch_running_heartbeat(
    run_dir: Path,
    *,
    now: datetime.datetime | None = None,
) -> bool:
    """Refresh `updated_at` if `run.json` is still `RUNNING`."""
    run_file = run_dir / "run.json"
    with _HEARTBEAT_WRITE_LOCK:
        try:
            doc = json.loads(run_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(doc, dict) or str(doc.get("state") or "").upper() != "RUNNING":
            return False
        stamp = (now or datetime.datetime.now(datetime.UTC)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        doc["updated_at"] = stamp
        try:
            _atomic_write_json(run_file, doc)
            return True
        except OSError:
            return False


@dataclass(frozen=True)
class _AgentSourceSnapshot:
    agent_directory: str
    file_hashes: tuple[tuple[str, str], ...]
    truncated: bool = False


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _is_excluded_source_dir(name: str) -> bool:
    if name in _SOURCE_SKIP_DIRS or name.startswith(".") or name.endswith(".egg-info"):
        return True
    internal = _internal_loader.load_internal()
    return internal is not None and name in internal.extra_source_skip_dirs()


def _is_included_source_file(name: str) -> bool:
    lower = name.lower()
    if lower.startswith(".") or lower in _SOURCE_SKIP_FILENAMES:
        return False
    if any(fnmatch.fnmatchcase(lower, pattern) for pattern in _SOURCE_SKIP_GLOBS):
        return False
    if (lower.startswith("test_") and lower.endswith(".py")) or lower.endswith(
        (
            "_test.py",
            "_test.go",
            ".test.ts",
            ".spec.ts",
            ".test.tsx",
            ".spec.tsx",
            ".test.js",
            ".spec.js",
        )
    ):
        return False
    return Path(lower).suffix in _SOURCE_EXTENSIONS


def _read_source_file_bytes(
    path: Path, max_file_bytes: int, max_remaining_bytes: int
) -> tuple[bytes | None, str | None]:
    """Read regular non-binary file bytes within per-file and remaining total caps.

    Returns `(data, skip_reason)` where `skip_reason` is `"too_large"`,
    `"budget_exceeded"`, or `None`. Checks `st_size` before reading so oversized
    files and exhausted budgets do not read file bytes.
    """
    if path.is_symlink():
        return None, None

    def opener(p: str, flags: int) -> int:
        return os.open(
            p, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
        )

    try:
        with open(path, "rb", opener=opener) as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None, None
            if st.st_size > max_file_bytes:
                return None, "too_large"
            if st.st_size > max_remaining_bytes:
                return None, "budget_exceeded"
            read_limit = min(max_file_bytes, max_remaining_bytes)
            data = fh.read(read_limit + 1)
    except OSError:
        return None, None

    if len(data) > max_file_bytes:
        return None, "too_large"
    if len(data) > max_remaining_bytes:
        return None, "budget_exceeded"
    if b"\x00" in data[:8192]:
        return None, None
    return data, None


def _snapshot_agent_source_dir(
    agent_source_dir: Path,
    *,
    label: str | None = None,
    max_file_bytes: int = _MAX_SOURCE_FILE_BYTES,
    max_total_bytes: int = _MAX_SOURCE_TOTAL_BYTES,
    max_files: int = _MAX_SOURCE_FILES,
) -> _AgentSourceSnapshot | None:
    """Deterministically hash code and prompt files under `agent_source_dir`.

    Hashes exact file bytes (so whitespace/formatting changes in code, YAML, or
    prompt templates are reflected) in sorted POSIX relative-path order. Stops
    the walk immediately when the file-count or total-byte cap is reached.
    """
    if not agent_source_dir.is_dir():
        return None
    root = agent_source_dir.resolve()
    entries: list[tuple[str, str]] = []
    total_bytes = 0
    truncated = False
    budget_exhausted = False

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not _is_excluded_source_dir(d))
        base = Path(dirpath)
        for filename in sorted(filenames):
            if not _is_included_source_file(filename):
                continue
            if len(entries) >= max_files or total_bytes >= max_total_bytes:
                truncated = True
                budget_exhausted = True
                break
            file_path = base / filename
            remaining_bytes = max_total_bytes - total_bytes
            data, reason = _read_source_file_bytes(
                file_path, max_file_bytes, remaining_bytes
            )
            if reason == "too_large":
                truncated = True
                continue
            if reason == "budget_exceeded":
                truncated = True
                budget_exhausted = True
                break
            if data is None:
                continue
            rel = file_path.relative_to(root).as_posix()
            entries.append((rel, hashlib.sha256(data).hexdigest()))
            total_bytes += len(data)
        if budget_exhausted:
            dirnames[:] = []
            break

    entries.sort(key=lambda item: item[0])
    return _AgentSourceSnapshot(
        agent_directory=label or root.name,
        file_hashes=tuple(entries),
        truncated=truncated,
    )


def resolve_agent_source_dir(
    *,
    project_root: Path | None,
    agent_directory: str | None,
    workspace_root: Path | None,
    url: str | None,
    app_name: str | None = None,
) -> tuple[Path | None, str | None]:
    """Resolve `(agent_source_dir, relative_label)` for local agent runs.

    Returns `(None, None)` for non-loopback `--url` targets so local disk edits
    are never attributed to a remote deployment.
    """
    if url and not _is_loopback_url(url):
        return None, None

    if project_root is not None and agent_directory:
        resolved_root = project_root.resolve()
        candidate = (resolved_root / agent_directory).resolve()
        if candidate.is_dir():
            if (
                url
                and app_name
                and app_name != agent_directory
                and app_name != candidate.name
            ):
                alt = (resolved_root / app_name).resolve()
                if alt.is_dir() and alt.is_relative_to(resolved_root):
                    return alt, alt.relative_to(resolved_root).as_posix()
                return None, None
            label = (
                candidate.relative_to(resolved_root).as_posix()
                if candidate.is_relative_to(resolved_root)
                else candidate.name
            )
            return candidate, label

    if workspace_root is not None:
        bare = resolve_bare_adk_agent(workspace_root)
        if bare is not None:
            agents_parent, bare_app_name = bare
            if url and app_name and app_name != bare_app_name:
                return None, None
            candidate = (agents_parent / bare_app_name).resolve()
            if candidate.is_dir():
                return candidate, bare_app_name

    return None, None


def _compute_definition_version(
    static_agents: list[dict[str, Any]] | None,
    source_snapshot: _AgentSourceSnapshot | None,
    ids_lib: Any,
) -> tuple[str | None, dict[str, Any] | None]:
    has_static = bool(static_agents)
    has_source = source_snapshot is not None and bool(source_snapshot.file_hashes)

    if not has_static and not has_source:
        return None, None

    if has_static and not has_source:
        return (
            ids_lib.definition_version(static_agents),
            {"sources": ["app_info"]},
        )

    assert source_snapshot is not None
    source_entries = [
        [rel_path, digest] for rel_path, digest in source_snapshot.file_hashes
    ]
    if has_static:
        payload: Any = {
            "app_info": static_agents,
            "agent_dir": source_entries,
        }
        sources = ["app_info", "agent_dir"]
    else:
        payload = {"agent_dir": source_entries}
        sources = ["agent_dir"]

    scope: dict[str, Any] = {
        "sources": sources,
        "agent_directory": source_snapshot.agent_directory,
        "file_count": len(source_snapshot.file_hashes),
    }
    if source_snapshot.truncated:
        scope["truncated"] = True

    return ids_lib.definition_version(payload), scope


_GIT_TIMEOUT_SECONDS = 30


def _run_git(
    cwd: Path, *args: str, text: bool = True, timeout: int = _GIT_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[Any] | None:
    try:
        return run_resolved(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            timeout=timeout,
        )
    except (ToolNotFoundError, OSError, subprocess.SubprocessError):
        return None


def _is_included_source_relpath(repo_rel_path: str, rel_dir: str) -> bool:
    """Whether a repo-relative POSIX path is covered by `_snapshot_agent_source_dir`."""
    p = PurePosixPath(repo_rel_path)
    if rel_dir != ".":
        try:
            p = p.relative_to(rel_dir)
        except ValueError:
            return False
    parts = p.parts
    if not parts:
        return False
    if any(_is_excluded_source_dir(part) for part in parts[:-1]):
        return False
    return _is_included_source_file(parts[-1])


def _build_code_patch(git_cwd: Path, rel_dir: str) -> bytes | None:
    """Capture tracked diff vs HEAD (capped) plus untracked file names for source files only."""
    parts: list[bytes] = []

    names_proc = _run_git(
        git_cwd,
        "-c",
        "core.quotepath=off",
        "diff",
        "--name-only",
        "-z",
        "HEAD",
        "--",
        rel_dir,
        text=True,
    )
    included_changed: list[str] = []
    if names_proc is not None and names_proc.returncode == 0 and names_proc.stdout:
        included_changed = sorted(
            path
            for path in names_proc.stdout.split("\0")
            if path and _is_included_source_relpath(path, rel_dir)
        )

    if included_changed:
        diff_proc = _run_git(
            git_cwd,
            "-c",
            "diff.noprefix=false",
            "-c",
            "core.quotepath=off",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "HEAD",
            "--",
            *included_changed,
            text=False,
        )
        if diff_proc is not None and diff_proc.returncode == 0 and diff_proc.stdout:
            raw_diff: bytes = diff_proc.stdout
            if len(raw_diff) > CODE_PATCH_MAX_BYTES:
                # Trim safely on UTF-8 boundaries before appending the truncation marker.
                clipped = (
                    raw_diff[:CODE_PATCH_MAX_BYTES]
                    .decode("utf-8", errors="ignore")
                    .encode("utf-8")
                )
                if clipped and not clipped.endswith(b"\n"):
                    clipped += b"\n"
                marker = (
                    f"# ... diff truncated at {CODE_PATCH_MAX_BYTES} bytes "
                    f"(original {len(raw_diff)} bytes)\n"
                ).encode()
                parts.append(clipped + marker)
            else:
                if not raw_diff.endswith(b"\n"):
                    raw_diff += b"\n"
                parts.append(raw_diff)

    untracked_proc = _run_git(
        git_cwd,
        "-c",
        "core.quotepath=off",
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
        "--",
        rel_dir,
        text=True,
    )
    if untracked_proc is not None and untracked_proc.returncode == 0:
        untracked = sorted(
            path
            for path in untracked_proc.stdout.split("\0")
            if path and _is_included_source_relpath(path, rel_dir)
        )
        if untracked:
            lines = ["# Untracked files (names only):"] + [
                f"# {name}" for name in untracked
            ]
            parts.append(("\n".join(lines) + "\n").encode("utf-8"))

    if not parts:
        return None
    return b"".join(parts)


@dataclass(frozen=True)
class CodeSnapshot:
    """Git provenance and dirty patch captured before inference starts."""

    code: Any | None
    patch: bytes | None


def prepare_code_snapshot(
    agent_source_dir: Path | None,
    *,
    url: str | None = None,
) -> CodeSnapshot:
    """Capture `RunRecord.code` and `code.patch` before inference starts.

    Snapshotting at run start prevents mid-run edits to the agent from being
    attributed to a run that scored earlier code.
    """
    from google.agent_eval import records

    code_ref, code_patch = _collect_code_provenance(
        agent_source_dir, url=url, records_lib=records
    )
    return CodeSnapshot(code=code_ref, patch=code_patch)


def _collect_code_provenance(
    agent_source_dir: Path | None,
    *,
    url: str | None,
    records_lib: Any,
) -> tuple[Any | None, bytes | None]:
    """Collect `RunRecord.code` and dirty `code.patch` for a local agent source dir."""
    if agent_source_dir is None or not agent_source_dir.is_dir():
        return None, None
    if url and not _is_loopback_url(url):
        return None, None

    agent_dir = agent_source_dir.resolve()
    top_proc = _run_git(agent_dir, "rev-parse", "--show-toplevel", text=True)
    if top_proc is None or top_proc.returncode != 0 or not top_proc.stdout.strip():
        return None, None

    from google.agents.cli.hub.records import git_repo_and_ref

    repository, commit = git_repo_and_ref(agent_dir)
    if not commit:
        return None, None

    branch_proc = _run_git(agent_dir, "rev-parse", "--abbrev-ref", "HEAD", text=True)
    branch: str | None = None
    if branch_proc is not None and branch_proc.returncode == 0:
        raw_branch = branch_proc.stdout.strip()
        if raw_branch and raw_branch != "HEAD":
            branch = raw_branch

    repo_root = Path(top_proc.stdout.strip()).resolve()
    try:
        rel_posix = agent_dir.relative_to(repo_root).as_posix()
        git_cwd = repo_root
        rel_dir = rel_posix if rel_posix and rel_posix != "." else "."
    except ValueError:
        git_cwd = agent_dir
        rel_dir = "."

    status_proc = _run_git(git_cwd, "status", "--porcelain", "--", rel_dir, text=True)
    dirty = bool(
        status_proc is not None
        and status_proc.returncode == 0
        and status_proc.stdout.strip()
    )

    code_ref = records_lib.CodeRef(
        repository=repository,
        commit=commit,
        branch=branch,
        dirty=dirty,
    )
    code_patch = _build_code_patch(git_cwd, rel_dir) if dirty else None
    return code_ref, code_patch


class _Unset(enum.Enum):
    TOKEN = 0


_UNSET = _Unset.TOKEN


ReplayMode = Literal["turns", "history"]
TrajectoryFormat = Literal["atif", "agentdata"]


@dataclass(frozen=True)
class GeneratedRunBundle:
    """Outcome of HTTP Run Bundle inference (`kind="inference"`)."""

    run_id: str
    run_dir: Path
    dataset: LoadedDataset
    total_trials: int
    ok_trials: int
    agent_errors: int
    root_agent_name: str
    trajectory_format: TrajectoryFormat = "atif"
    replay: ReplayMode = "turns"


@dataclass(frozen=True)
class RetryInferenceSlot:
    """One missing or `AGENT_ERROR` trial slot scheduled for in-place retry."""

    case: Any
    trial_index: int
    prior_attempts: int
    trajectory_id: str


@dataclass(frozen=True)
class RetryInferencePlan:
    """Resolved slot plan for in-place inference retry (`latest OK wins`)."""

    run_id: str
    run_dir: Path
    preserved_entries: tuple[Any, ...]
    slots_to_retry: tuple[RetryInferenceSlot, ...]
    unresolvable_case_ids: tuple[str, ...]
    trials_per_case: int
    test_case_file: Any
    loaded_from_fallback_uri: bool = False

    @property
    def has_work(self) -> bool:
        return bool(self.slots_to_retry) or bool(self.unresolvable_case_ids)


@dataclass(frozen=True)
class RetriedRunBundle:
    """Outcome of retrying failed/missing inference slots in place."""

    run_id: str
    run_dir: Path
    retried_slots: int
    recovered_trials: int
    remaining_agent_errors: int
    ok_trials: int
    total_trials: int
    retried_trajectory_ids: tuple[str, ...]
    root_agent_name: str


@dataclass(frozen=True)
class _TrialOutcome:
    case_id: str
    case_version: str | None
    trial_index: int
    status: str
    error: str | None = None
    session_id: str | None = None
    trajectory: Any | None = None
    raw_events: tuple[dict[str, Any], ...] = ()
    losses: tuple[str, ...] = ()
    duration_seconds: float | None = None
    retry_seconds: float | None = None
    usage: dict[str, Any] | None = None
    model_name: str | None = None
    n_attempts: int = 1


def _cli_version() -> str:
    try:
        return importlib.metadata.version("google-agents-cli")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


class _StaticAgentList(list[dict[str, Any]]):
    """`list[dict]` of `/app-info` agents carrying the root agent's declared type, if any."""

    def __init__(
        self, items: list[dict[str, Any]], *, root_agent_type: str | None = None
    ) -> None:
        super().__init__(items)
        self.root_agent_type = root_agent_type


def _raw_root_agent_type(raw_agents: Mapping[str, Any], root_name: str) -> str | None:
    """Return the root agent's declared type/kind from `/app-info`, if present."""
    info = raw_agents.get(root_name)
    if not isinstance(info, Mapping):
        info = next((v for v in raw_agents.values() if isinstance(v, Mapping)), None)
    if not isinstance(info, Mapping):
        return None
    for key in ("type", "kind", "agent_type", "className", "class_name"):
        val = info.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _static_agents_root_type(
    static_agents: list[dict[str, Any]] | None,
) -> str | None:
    if not static_agents:
        return None
    root_type = getattr(static_agents, "root_agent_type", None)
    if isinstance(root_type, str) and root_type.strip():
        return root_type.strip()
    first = static_agents[0]
    if isinstance(first, Mapping):
        for key in ("type", "kind", "agent_type", "className", "class_name"):
            val = first.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _fetch_static_agents(
    *, base_url: str, app_name: str, headers: dict[str, str]
) -> tuple[str, list[dict[str, Any]] | None]:
    """Fetch `/app-info` and shape it into `events_to_atif`'s `agents` list."""
    try:
        root_name, raw_agents = fetch_app_info(
            base_url=base_url, app_name=app_name, headers=headers
        )
    except Exception as exc:
        logging.warning(
            "Could not fetch /app-info (%s: %s); trajectories will record "
            "agent_definitions loss.",
            type(exc).__name__,
            exc,
        )
        return _FALLBACK_ROOT_AGENT_NAME, None

    resolved_root = root_name or _FALLBACK_ROOT_AGENT_NAME
    if not isinstance(raw_agents, Mapping) or not raw_agents:
        return resolved_root, None

    root_agent_type = _raw_root_agent_type(raw_agents, resolved_root)
    static_agents: list[dict[str, Any]] = []
    # Keep root agent first when present so ATIF picks it as the root name.
    ordered_names = [
        name for name in [resolved_root, *sorted(raw_agents)] if name in raw_agents
    ]
    seen: set[str] = set()
    for name in ordered_names:
        if name in seen:
            continue
        seen.add(name)
        info = raw_agents[name]
        if not isinstance(info, Mapping):
            continue
        entry: dict[str, Any] = {"name": name}
        if info.get("instruction") is not None:
            entry["instruction"] = info["instruction"]
        if info.get("description") is not None:
            entry["description"] = info["description"]
        raw_model = _extract_model_str(info.get("model"))
        if raw_model:
            entry["model"] = raw_model
        tools = info.get("tools") or info.get("tool_declarations")
        if tools is not None:
            entry["tool_declarations"] = tools
        static_agents.append(entry)
    return resolved_root, (
        _StaticAgentList(static_agents, root_agent_type=root_agent_type)
        if static_agents
        else None
    )


def _extract_model_str(raw: Any) -> str | None:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, Mapping):
        nested = raw.get("model")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return None


def _configured_model_from_static_agents(
    static_agents: list[dict[str, Any]] | None,
) -> str | None:
    """Return the configured model from `/app-info` static agents, if present."""
    if not static_agents:
        return None
    for entry in static_agents:
        model = _extract_model_str(entry.get("model"))
        if model:
            return model
    return None


def _configured_model_from_source(agent_source_dir: Path | None) -> str | None:
    """Best-effort static model detection from local agent source or manifest."""
    if agent_source_dir is None:
        return None
    from google.agents.cli.hub.governance import detect_local_repo_model

    model = detect_local_repo_model(agent_source_dir)
    if model:
        return model
    parent = agent_source_dir.parent
    if parent != agent_source_dir and has_manifest(parent):
        return detect_local_repo_model(parent)
    return None


def _resolve_configured_model(
    *,
    static_agents: list[dict[str, Any]] | None,
    base_url: str | None = None,
    app_name: str | None = None,
    headers: dict[str, str] | None = None,
    agent_source_dir: Path | None = None,
) -> str | None:
    """Resolve the agent's configured model from `/app-info`, optional runtime probe, or local source."""
    if model := _configured_model_from_static_agents(static_agents):
        return model
    if base_url and app_name:
        internal = _internal_loader.load_internal()
        if internal is not None:
            if model := internal.probe_runtime_configured_model(
                base_url=base_url,
                app_name=app_name,
                headers=headers or {},
                root_agent_type=_static_agents_root_type(static_agents),
            ):
                return model
    # Local source reflects the working tree, never a deployed remote target.
    if base_url and not _is_loopback_url(base_url):
        return None
    return _configured_model_from_source(agent_source_dir)


def _resolve_runtime_agent_metadata(
    *,
    static_agents: list[dict[str, Any]] | None,
    base_url: str | None = None,
    app_name: str | None = None,
    headers: dict[str, str] | None = None,
    agent_source_dir: Path | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve `(configured_model, runtime_config)` using `/app-info`, runtime probe, and local source."""
    model = _configured_model_from_static_agents(static_agents)
    runtime_config: dict[str, Any] | None = None
    if base_url and app_name:
        internal = _internal_loader.load_internal()
        if internal is not None:
            probe_model, runtime_config = internal.probe_runtime_agent_config(
                base_url=base_url,
                app_name=app_name,
                headers=headers or {},
                root_agent_type=_static_agents_root_type(static_agents),
            )
            if not model and probe_model:
                model = probe_model
    if not model and (not base_url or _is_loopback_url(base_url)):
        model = _configured_model_from_source(agent_source_dir)
    return model, runtime_config


def resolve_bare_adk_agent(path: Path) -> tuple[Path, str] | None:
    """Resolve a standalone or single-nested Python ADK dir to `(agents_parent, app_name)`.

    Supports direct ADK folders (`agent.py`, `root_agent.yaml`, or `__init__.py`
    exporting `root_agent`) as well as wrapper directories holding one nested
    Python ADK package (for example `<dir>/<pkg>/agent.py`). Returns `None` when
    no single Python ADK agent is found.
    """
    if not path.is_dir():
        return None
    resolved = path.resolve()
    if (resolved / "agent.py").is_file() or (resolved / "root_agent.yaml").is_file():
        return resolved.parent, resolved.name
    discovered = [
        item
        for item in discover_adk_agents(resolved, allow_parent=False)
        if item.language == "python"
    ]
    if len(discovered) != 1:
        return None
    agent_path = discovered[0].agent_path
    return agent_path.parent, agent_path.name


def is_bare_adk_agent_dir(path: Path) -> bool:
    """True when `path` resolves to a standalone or single-nested Python ADK agent."""
    return resolve_bare_adk_agent(path) is not None


def explicit_cli_app_name(app_name: str) -> str | None:
    """Return ``app_name`` only when explicitly provided on the CLI or non-default."""
    if is_set_on_command_line("app_name") or app_name != DEFAULT_APP_NAME:
        return app_name
    return None


def fetch_remote_apps(
    base_url: str,
    *,
    custom_headers: tuple[str, ...] = (),
) -> list[str] | None:
    """Best-effort query of ``GET /list-apps`` on a running ADK server.

    Returns a non-empty list of hosted app names, or ``None`` when the server
    does not expose ``/list-apps``, is unreachable, or returns an empty/invalid
    response.
    """
    http_base = resolve_agent_endpoints(base_url).http_base
    headers = build_remote_headers(custom_headers, base_url)
    try:
        apps = fetch_list_apps(base_url=http_base, headers=headers)
    except (requests.RequestException, ValueError) as exc:
        # Servers without /list-apps (custom proxies, mocks, older runtimes)
        # fall back to local hints or DEFAULT_APP_NAME.
        logging.debug(
            "Could not fetch /list-apps from %s (%s: %s).",
            http_base,
            type(exc).__name__,
            exc,
        )
        return None
    return apps or None


def resolve_remote_app_name(
    *,
    base_url: str,
    explicit_app_name: str | None = None,
    dataset: LoadedDataset | None = None,
    test_cases: Sequence[Any] | None = None,
    eval_cases: Sequence[Mapping[str, Any]] | None = None,
    agent_directory: str | None = None,
    workspace_root: Path | None = None,
    custom_headers: tuple[str, ...] = (),
    server_apps: Sequence[str] | _Unset | None = _UNSET,
) -> str:
    """Resolve the ADK ``app_name`` for a ``--url`` target.

    When ``explicit_app_name`` is set (passed on the command line), returns it
    directly without probing the server. Otherwise combines local hints
    (1. ``session_input.app_name`` from the dataset/eval cases, 2. local project
    ``agent_directory`` or bare ADK directory name) with the server's
    ``GET /list-apps`` response:

    * If ``/list-apps`` returns hosted apps, picks the first local hint hosted
      by the server, else the sole hosted app when the server serves one app,
      else ``"app"`` if hosted, else warns and falls back to the first local
      hint (or ``"app"``).
    * If ``/list-apps`` is unavailable or empty, picks the first local hint,
      falling back to ``"app"``.
    """
    if explicit_app_name is not None and explicit_app_name.strip():
        return explicit_app_name.strip()

    hints = _local_app_name_hints(
        dataset=dataset,
        test_cases=test_cases,
        eval_cases=eval_cases,
        agent_directory=agent_directory,
        workspace_root=workspace_root,
    )

    if isinstance(server_apps, _Unset):
        hosted = fetch_remote_apps(base_url, custom_headers=custom_headers)
    else:
        hosted = [app for app in server_apps if app] if server_apps else None

    if hosted:
        hosted_set = set(hosted)
        for candidate in hints:
            if candidate in hosted_set:
                return candidate
        if len(hosted) == 1:
            sole = hosted[0]
            if hints:
                logging.info(
                    "Using app_name=%r from %s/list-apps (local hints %s not hosted).",
                    sole,
                    resolve_agent_endpoints(base_url).http_base,
                    hints,
                )
            return sole
        if DEFAULT_APP_NAME in hosted_set:
            return DEFAULT_APP_NAME
        fallback = hints[0] if hints else DEFAULT_APP_NAME
        logging.warning(
            "Server at %s hosts multiple apps (%s) and none matched %r; "
            "pass --app-name <name> to select one.",
            resolve_agent_endpoints(base_url).http_base,
            ", ".join(hosted),
            fallback,
        )
        return fallback

    if hints:
        return hints[0]
    return DEFAULT_APP_NAME


def _local_app_name_hints(
    *,
    dataset: LoadedDataset | None,
    test_cases: Sequence[Any] | None = None,
    eval_cases: Sequence[Mapping[str, Any]] | None,
    agent_directory: str | None,
    workspace_root: Path | None,
) -> list[str]:
    hints: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned and cleaned not in hints:
                hints.append(cleaned)

    if dataset is not None:
        for case in dataset.cases:
            session = getattr(case, "session", None)
            _add(getattr(session, "app_name", None))
    if test_cases is not None:
        for case in test_cases:
            session = getattr(case, "session", None)
            _add(getattr(session, "app_name", None))
    if eval_cases is not None:
        for raw_case in eval_cases:
            if not isinstance(raw_case, Mapping):
                continue
            for key in ("session_input", "sessionInput", "session"):
                raw_session = raw_case.get(key)
                if isinstance(raw_session, Mapping):
                    _add(raw_session.get("app_name") or raw_session.get("appName"))

    if agent_directory:
        _add(agent_directory)
    elif workspace_root is not None:
        bare = resolve_bare_adk_agent(workspace_root)
        if bare is not None:
            _add(bare[1])

    return hints


def _find_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _resolve_adk_server_command(agents_parent: Path, port: int) -> list[str]:
    adk_bin = shutil.which("adk")
    if not adk_bin:
        sibling_adk = Path(sys.executable).parent / (
            "adk.exe" if os.name == "nt" else "adk"
        )
        if sibling_adk.is_file():
            adk_bin = str(sibling_adk)
    if adk_bin:
        return [
            adk_bin,
            "api_server",
            str(agents_parent),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-reload",
        ]
    uvx_bin = shutil.which("uvx")
    if not uvx_bin:
        candidate = Path.home() / ".local" / "bin" / "uvx"
        if candidate.is_file():
            uvx_bin = str(candidate)
    if uvx_bin:
        return [
            uvx_bin,
            "--from",
            "google-adk",
            "adk",
            "api_server",
            str(agents_parent),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-reload",
        ]
    raise click.ClickException(
        "Could not find 'adk' or 'uvx' to boot `adk api_server` for this bare ADK "
        "agent directory. Install `google-adk`, install `uv`, or pass `--url` to "
        "target an already-running server."
    )


@contextlib.contextmanager
def temporary_adk_api_server(agent_dir: Path) -> Iterator[tuple[str, str]]:
    """Boot a temporary `adk api_server` for a standalone ADK agent directory.

    Yields `(base_url, app_name)` and terminates the server process tree on exit.
    Logs go to a temporary directory so the agent folder is never modified.
    """
    resolved = agent_dir.resolve()
    bare = resolve_bare_adk_agent(resolved)
    if bare is not None:
        agents_parent, app_name = bare
    else:
        agents_parent = resolved.parent
        app_name = resolved.name
    port = _find_free_loopback_port()
    cmd = _resolve_adk_server_command(agents_parent, port)

    load_eval_dotenv(agents_parent / app_name)
    load_eval_dotenv(resolved)
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")

    with tempfile.TemporaryDirectory(prefix="agents-cli-adk-server-") as tmp_dir:
        log_path = Path(tmp_dir) / "adk_api_server.log"
        click.secho(
            f"Starting temporary `adk api_server` for {app_name} on port {port} "
            "(stops automatically when done).",
            dim=True,
        )
        with open(log_path, "w", encoding="utf-8") as log_file:
            proc = popen_resolved_detached(
                cmd,
                resolve_executable=False,
                cwd=str(agents_parent),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=env,
            )
        try:
            wait_until_serving(
                port,
                pid=proc.pid,
                name="adk api_server",
                log_path=log_path,
                log_hint=str(log_path),
                timeout=_BARE_SERVER_STARTUP_TIMEOUT,
            )
            yield f"http://127.0.0.1:{port}", app_name
        finally:
            terminate_tree(proc.pid)


def _sse_event_error(turn_events: list[dict[str, Any]]) -> str | None:
    """Return an error summary when any streamed SSE frame reports an agent error."""
    for event in turn_events:
        message = (
            event.get("errorMessage") or event.get("error_message") or event.get("error")
        )
        code = event.get("errorCode") or event.get("error_code")
        if message or code:
            detail = str(message) if message else "unknown error"
            if code and str(code) not in detail:
                return f"{code}: {detail}"
            return detail
    return None


def _invocation_id_of(turn_events: list[dict[str, Any]], *, fallback: str) -> str:
    for event in turn_events:
        inv_id = event.get("invocationId") or event.get("invocation_id")
        if isinstance(inv_id, str) and inv_id:
            return inv_id
    return fallback


def _usage_from_trajectory(trajectory: Any) -> dict[str, Any] | None:
    fm = getattr(trajectory, "final_metrics", None)
    if fm is None:
        return None
    usage: dict[str, Any] = {}
    if fm.total_input_tokens is not None:
        usage["prompt_tokens"] = fm.total_input_tokens
    if fm.total_output_tokens is not None:
        usage["completion_tokens"] = fm.total_output_tokens
    if fm.total_cache_read_tokens is not None:
        usage["cached_tokens"] = fm.total_cache_read_tokens
    total_reasoning = getattr(fm, "total_reasoning_tokens", None)
    if (
        isinstance(total_reasoning, int)
        and not isinstance(total_reasoning, bool)
        and total_reasoning > 0
    ):
        usage["reasoning_tokens"] = total_reasoning
    return usage or None


_RETRY_USAGE_KEYS = (
    ("prompt_tokens", "retry_prompt_tokens"),
    ("completion_tokens", "retry_completion_tokens"),
    ("cached_tokens", "retry_cached_tokens"),
    ("reasoning_tokens", "retry_reasoning_tokens"),
)


def _sum_event_usage(events: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Sum token counts reported in ADK `usageMetadata` across raw SSE events.

    Matches `google.agent_eval.events.events_to_atif` by adding `thoughtsTokenCount`
    into `completion_tokens` and recording it separately as `reasoning_tokens`.
    """
    totals: dict[str, int] = {}
    key_map = (
        ("prompt_tokens", (("promptTokenCount", "prompt_token_count"),)),
        (
            "completion_tokens",
            (
                ("candidatesTokenCount", "candidates_token_count"),
                ("thoughtsTokenCount", "thoughts_token_count"),
            ),
        ),
        (
            "cached_tokens",
            (("cachedContentTokenCount", "cached_content_token_count"),),
        ),
        (
            "reasoning_tokens",
            (("thoughtsTokenCount", "thoughts_token_count"),),
        ),
    )
    for ev in events:
        meta = ev.get("usageMetadata") or ev.get("usage_metadata")
        if not isinstance(meta, Mapping):
            continue
        for out_key, field_groups in key_map:
            for candidates in field_groups:
                for cand in candidates:
                    raw = meta.get(cand)
                    if isinstance(raw, int) and not isinstance(raw, bool):
                        totals[out_key] = totals.get(out_key, 0) + raw
                        break
    if totals.get("reasoning_tokens", 0) <= 0:
        totals.pop("reasoning_tokens", None)
    return totals


def _merge_usage(*usages: Mapping[str, Any] | None) -> dict[str, int] | None:
    """Combine token usage dicts across attempts so retries do not drop abandoned spend."""
    merged: dict[str, int] = {}
    for usage in usages:
        if not usage:
            continue
        for key, value in usage.items():
            if isinstance(value, int) and not isinstance(value, bool):
                merged[key] = merged.get(key, 0) + value
    return merged or None


def _compose_trial_usage(
    final_usage: Mapping[str, Any] | None,
    abandoned_usage: Mapping[str, Any] | None,
) -> dict[str, int] | None:
    """Combine final-attempt and abandoned-retry tokens while recording the retry subset.

    Totals (`prompt_tokens`, `completion_tokens`, `cached_tokens`) cover every attempt
    so run spend and pricing are complete. When abandoned retries consumed tokens,
    `retry_prompt_tokens`, `retry_completion_tokens`, and `retry_cached_tokens` record
    that abandoned subset so `total = trajectory.final_metrics + retry_*`.
    """
    combined = _merge_usage(abandoned_usage, final_usage) or {}
    if abandoned_usage:
        for base_key, retry_key in _RETRY_USAGE_KEYS:
            val = abandoned_usage.get(base_key)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                combined[retry_key] = val
    return combined or None


def _build_history_replay_inputs(
    case: Any,
    *,
    root_agent_name: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Split a test case into `(prior_adk_events, trailing_user_message)` for `--replay history`.

    Supports:
    - Legacy N+1 datasets whose `agent_data.turns[].events` hold prior turns and end
      with a trailing user message (rewriting `author="model"` to `root_agent_name`
      and preserving `state_delta` under `actions.stateDelta`).
    - Multi-turn ADK evalsets where `agent_data.turns` holds user messages and
      `reference.turns` optionally holds prior expected model responses.
    - Single-turn `prompt` cases (empty prior history, sending the single prompt).
    """
    if case.agent_data is not None and case.agent_data.turns:
        sorted_turns = sorted(case.agent_data.turns, key=lambda t: t.turn_index)
        raw_events: list[dict[str, Any]] = []
        has_non_user_event = any(
            str(ev.author or "").lower() not in ("", "user")
            for turn in sorted_turns
            for ev in (turn.events or ())
        )
        ref_turns = (
            case.reference.turns
            if case.reference is not None and case.reference.turns
            else None
        )
        for idx, turn in enumerate(sorted_turns):
            for ev in turn.events or ():
                dumped = ev.to_json()
                author = str(dumped.get("author") or "user")
                if author == "model":
                    author = root_agent_name
                payload: dict[str, Any] = {"author": author}
                if dumped.get("content") is not None:
                    payload["content"] = dict(dumped["content"])
                state_delta = dumped.get("state_delta") or dumped.get("stateDelta")
                if isinstance(state_delta, Mapping) and state_delta:
                    payload["actions"] = {"stateDelta": dict(state_delta)}
                if dumped.get("invocation_id") or dumped.get("invocationId"):
                    payload["invocationId"] = str(
                        dumped.get("invocationId") or dumped.get("invocation_id")
                    )
                raw_events.append(payload)
            # For ADK evalset multi-turn cases (user-only events in agent_data),
            # seed reference responses for prior turns before the final user turn.
            if (
                not has_non_user_event
                and idx < len(sorted_turns) - 1
                and ref_turns is not None
                and idx < len(ref_turns)
                and ref_turns[idx].response is not None
            ):
                raw_events.append(
                    {
                        "author": root_agent_name,
                        "content": dict(ref_turns[idx].response),
                    }
                )

        if not raw_events:
            raise ValueError("Eval case has no user turns to send.")
        last = raw_events.pop()
        if str(last.get("author") or "").lower() != "user":
            raise ValueError(
                "Case cannot run with --replay history: trailing event in "
                "agent_data.turns must be authored by 'user'."
            )
        last_content = last.get("content")
        if not isinstance(last_content, Mapping):
            raise ValueError(
                "Case cannot run with --replay history: trailing user event has no content."
            )
        if last.get("actions"):
            raw_events.append({"author": "user", "actions": last["actions"]})
        return raw_events, dict(last_content)

    if case.prompt is not None:
        return [], dict(case.prompt)
    raise ValueError("Eval case has no user turns to send.")


def _events_to_agentdata(
    raw_events: Sequence[Mapping[str, Any]],
    *,
    static_agents: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Group runtime ADK events into an RFC-1226 / Vertex `AgentData` dict."""
    turns_by_inv: dict[str, list[dict[str, Any]]] = {}
    turn_order: list[str] = []
    for ev in raw_events:
        inv_id = str(ev.get("invocationId") or ev.get("invocation_id") or "turn_0")
        if inv_id not in turns_by_inv:
            turns_by_inv[inv_id] = []
            turn_order.append(inv_id)
        turns_by_inv[inv_id].append(dict(ev))

    doc: dict[str, Any] = {
        "turns": [
            {
                "turn_index": idx,
                "turn_id": inv_id,
                "events": turns_by_inv[inv_id],
            }
            for idx, inv_id in enumerate(turn_order)
        ]
    }
    if static_agents:
        agents_map: dict[str, dict[str, Any]] = {}
        for item in static_agents:
            name = item.get("name")
            if not isinstance(name, str) or not name:
                continue
            entry: dict[str, Any] = {"agent_id": name, "agent_type": "LlmAgent"}
            if item.get("description") is not None:
                entry["description"] = item["description"]
            if item.get("instruction") is not None:
                entry["instruction"] = item["instruction"]
            tools = item.get("tool_declarations") or item.get("tools")
            if tools is not None:
                entry["tools"] = tools
            agents_map[name] = entry
        if agents_map:
            doc["agents"] = agents_map
    return doc


def _collect_sse_turn(
    *,
    base_url: str,
    app_name: str,
    session_id: str,
    user_msg: Mapping[str, Any],
    headers: dict[str, str],
    user_id: str,
    turn_timeout: float,
) -> list[dict[str, Any]]:
    """Run one `/run_sse` turn and collect event dicts."""
    turn_events: list[dict[str, Any]] = []
    for event in run_sse(
        base_url,
        app_name,
        session_id,
        user_message=dict(user_msg),
        headers=headers,
        user_id=user_id,
        timeout=turn_timeout,
    ):
        if isinstance(event, dict):
            turn_events.append(event)
    return turn_events


def _record_sse_turn_events(
    *,
    all_events: list[dict[str, Any]],
    turn_events: list[dict[str, Any]],
    user_msg: Mapping[str, Any],
    case_id: str,
    trial_index: int,
    turn_idx: int,
    turn_start_epoch: float,
    turn_elapsed: float,
    request_seconds: dict[str, float],
    turn_timing: dict[str, dict[str, float]],
) -> str | None:
    """Append one turn's events to `all_events` and return any SSE error text."""
    inv_id = _invocation_id_of(
        turn_events, fallback=f"{case_id}-t{trial_index}-turn{turn_idx}"
    )
    has_user_event = any(
        str(ev.get("author") or "").lower() == "user" for ev in turn_events
    )
    if not has_user_event:
        all_events.append(
            {
                "author": "user",
                "invocationId": inv_id,
                "content": dict(user_msg),
                "timestamp": turn_start_epoch,
            }
        )
    for ev in turn_events:
        if not (ev.get("invocationId") or ev.get("invocation_id")):
            ev = {**ev, "invocationId": inv_id}
        all_events.append(ev)

    sse_error = _sse_event_error(turn_events)
    if sse_error is not None:
        return sse_error

    request_seconds[inv_id] = turn_elapsed
    turn_timing[inv_id] = {"total_seconds": turn_elapsed}
    return None


async def _run_simulated_http_turns(
    *,
    case: Any,
    case_id: str,
    case_version: str | None,
    trial_index: int,
    session_id: str,
    base_url: str,
    app_name: str,
    headers: dict[str, str],
    user_id: str,
    turn_timeout: float,
    attempt: int,
    max_attempts: int,
    attempt_start: float,
    retry_secs: float | None,
    abandoned_usage: dict[str, int],
    all_events: list[dict[str, Any]],
    request_seconds: dict[str, float],
    turn_timing: dict[str, dict[str, float]],
    records_lib: Any,
    user_simulator_config: Any,
    simulator_client: Any | None,
) -> tuple[_TrialOutcome | None, bool, dict[str, int]]:
    """Drive a `conversation_scenario` trial over HTTP `/run_sse`.

    Returns `(early_outcome, timed_out_retry, retry_usage)` where `early_outcome`
    is non-None on terminal error and `timed_out_retry` signals the caller to
    start a fresh retry attempt.
    """
    from google.agent_eval import simulation as simulation_lib
    from google.agent_eval.judges import genai_client

    async with contextlib.AsyncExitStack() as stack:
        if simulator_client is None:
            active_client = await stack.enter_async_context(
                genai_client.GenaiJudgeClient()
            )
        else:
            active_client = simulator_client

        sim = simulation_lib.LlmBackedUserSimulator(
            scenario=case.user_scenario,
            config=user_simulator_config,
            client=active_client,
        )
        turn_idx = 0
        while True:
            try:
                next_msg = await sim.get_next_user_message(all_events)
            except Exception as exc:
                return (
                    _TrialOutcome(
                        case_id=case_id,
                        case_version=case_version,
                        trial_index=trial_index,
                        status=records_lib.INDEX_AGENT_ERROR,
                        session_id=session_id,
                        raw_events=tuple(all_events) if all_events else (),
                        duration_seconds=round(time.perf_counter() - attempt_start, 6),
                        retry_seconds=retry_secs,
                        usage=_compose_trial_usage(
                            _sum_event_usage(all_events), abandoned_usage
                        ),
                        n_attempts=attempt,
                        error=(
                            f"User simulator failed on turn {turn_idx}: "
                            f"{type(exc).__name__}: {exc}"
                        ),
                    ),
                    False,
                    {},
                )

            if next_msg.status in (
                simulation_lib.SimulationStatus.STOP_SIGNAL_DETECTED,
                simulation_lib.SimulationStatus.TURN_LIMIT_REACHED,
            ):
                if turn_idx == 0:
                    return (
                        _TrialOutcome(
                            case_id=case_id,
                            case_version=case_version,
                            trial_index=trial_index,
                            status=records_lib.INDEX_AGENT_ERROR,
                            session_id=session_id,
                            duration_seconds=round(
                                time.perf_counter() - attempt_start, 6
                            ),
                            retry_seconds=retry_secs,
                            usage=_compose_trial_usage(None, abandoned_usage),
                            n_attempts=attempt,
                            error=(
                                "User simulator stopped before sending any turn "
                                f"({next_msg.status.value})."
                            ),
                        ),
                        False,
                        {},
                    )
                return None, False, {}

            user_msg: dict[str, Any] = {
                "role": "user",
                "parts": [{"text": next_msg.text or ""}],
            }
            turn_start_epoch = time.time()
            turn_start = time.perf_counter()
            try:
                turn_events = await asyncio.to_thread(
                    _collect_sse_turn,
                    base_url=base_url,
                    app_name=app_name,
                    session_id=session_id,
                    user_msg=user_msg,
                    headers=headers,
                    user_id=user_id,
                    turn_timeout=turn_timeout,
                )
            except requests.exceptions.ReadTimeout:
                attempt_usage = _sum_event_usage(all_events)
                if attempt < max_attempts:
                    logging.warning(
                        "[generate] %s[trial=%d] /run_sse read timed out on "
                        "simulated turn %d after %gs (attempt %d/%d); retrying in "
                        "a fresh session.",
                        case_id,
                        trial_index,
                        turn_idx,
                        turn_timeout,
                        attempt,
                        max_attempts,
                    )
                    return None, True, attempt_usage
                if max_attempts == 1:
                    timeout_err = (
                        f"/run_sse read timed out on turn {turn_idx} after "
                        f"{turn_timeout:g}s. Retry with a higher --timeout, "
                        "lower --concurrency, or --retries N."
                    )
                else:
                    timeout_err = (
                        f"/run_sse read timed out on turn {turn_idx} after "
                        f"{turn_timeout:g}s (attempt {attempt}/{max_attempts}). "
                        "Retry with a higher --timeout or lower --concurrency."
                    )
                return (
                    _TrialOutcome(
                        case_id=case_id,
                        case_version=case_version,
                        trial_index=trial_index,
                        status=records_lib.INDEX_AGENT_ERROR,
                        session_id=session_id,
                        duration_seconds=round(time.perf_counter() - attempt_start, 6),
                        retry_seconds=retry_secs,
                        usage=_compose_trial_usage(attempt_usage, abandoned_usage),
                        n_attempts=attempt,
                        error=timeout_err,
                    ),
                    False,
                    {},
                )
            except Exception as exc:
                total_usage = _compose_trial_usage(
                    _sum_event_usage(all_events), abandoned_usage
                )
                return (
                    _TrialOutcome(
                        case_id=case_id,
                        case_version=case_version,
                        trial_index=trial_index,
                        status=records_lib.INDEX_AGENT_ERROR,
                        session_id=session_id,
                        raw_events=tuple(all_events) if all_events else (),
                        duration_seconds=round(time.perf_counter() - attempt_start, 6),
                        retry_seconds=retry_secs,
                        usage=total_usage,
                        n_attempts=attempt,
                        error=f"/run_sse failed on turn {turn_idx}: {type(exc).__name__}: {exc}",
                    ),
                    False,
                    {},
                )

            turn_elapsed = round(time.perf_counter() - turn_start, 6)
            if not turn_events:
                return (
                    _TrialOutcome(
                        case_id=case_id,
                        case_version=case_version,
                        trial_index=trial_index,
                        status=records_lib.INDEX_AGENT_ERROR,
                        session_id=session_id,
                        raw_events=tuple(all_events) if all_events else (),
                        duration_seconds=round(time.perf_counter() - attempt_start, 6),
                        retry_seconds=retry_secs,
                        usage=_compose_trial_usage(
                            _sum_event_usage(all_events), abandoned_usage
                        ),
                        n_attempts=attempt,
                        error=f"Inference returned no agent events on turn {turn_idx}.",
                    ),
                    False,
                    {},
                )

            sse_error = _record_sse_turn_events(
                all_events=all_events,
                turn_events=turn_events,
                user_msg=user_msg,
                case_id=case_id,
                trial_index=trial_index,
                turn_idx=turn_idx,
                turn_start_epoch=turn_start_epoch,
                turn_elapsed=turn_elapsed,
                request_seconds=request_seconds,
                turn_timing=turn_timing,
            )
            if sse_error is not None:
                return (
                    _TrialOutcome(
                        case_id=case_id,
                        case_version=case_version,
                        trial_index=trial_index,
                        status=records_lib.INDEX_AGENT_ERROR,
                        session_id=session_id,
                        raw_events=tuple(all_events),
                        duration_seconds=round(time.perf_counter() - attempt_start, 6),
                        retry_seconds=retry_secs,
                        usage=_compose_trial_usage(
                            _sum_event_usage(all_events), abandoned_usage
                        ),
                        n_attempts=attempt,
                        error=f"Agent error on turn {turn_idx}: {sse_error}",
                    ),
                    False,
                    {},
                )
            turn_idx += 1


def _resolve_trial_user_id(
    *,
    pinned_user_id: str | None,
    requested_session_id: str | None,
    run_id: str,
    case_id: str,
    trial_index: int,
    attempt: int,
    retry_nonce: str | None = None,
) -> str:
    """Resolve the ADK user_id for a single trial attempt.

    When `requested_session_id` is set without a pinned `user_id`, derives an
    isolated user_id per (run, case, trial, retry, attempt) so parallel cases
    and trials, re-runs, and retries never collide with HTTP 409 or delete
    existing sessions on the server.
    """
    if pinned_user_id:
        return pinned_user_id
    if not requested_session_id:
        return DEFAULT_EVAL_USER_ID
    case_tag = hashlib.sha256(case_id.encode("utf-8")).hexdigest()[:8]
    parts = [DEFAULT_EVAL_USER_ID, run_id, case_tag, f"t{trial_index}"]
    if retry_nonce:
        parts.append(f"r{retry_nonce}")
    if attempt > 1:
        parts.append(f"a{attempt}")
    return "-".join(parts)


def _run_single_trial(
    *,
    case: Any,
    trial_index: int,
    run_id: str,
    base_url: str,
    app_name: str,
    headers: dict[str, str],
    root_agent_name: str,
    static_agents: list[dict[str, Any]] | None,
    events_lib: Any,
    ids_lib: Any,
    records_lib: Any,
    agent_version: str | None = None,
    turn_timeout: float = DEFAULT_TURN_TIMEOUT,
    timeout_retries: int = _DEFAULT_TIMEOUT_RETRIES,
    trajectory_id: str | None = None,
    replay: ReplayMode = "turns",
    user_simulator_config: Any = None,
    simulator_client: Any | None = None,
    retry_nonce: str | None = None,
) -> _TrialOutcome:
    case_id = str(case.eval_case_id)
    case_version = case.case_version
    is_simulated = getattr(case, "user_scenario", None) is not None
    prior_events: list[dict[str, Any]] = []
    user_messages: list[dict[str, Any]] = []
    if is_simulated:
        if replay == "history":
            return _TrialOutcome(
                case_id=case_id,
                case_version=case_version,
                trial_index=trial_index,
                status=records_lib.INDEX_AGENT_ERROR,
                error=(
                    "Case with 'conversation_scenario' cannot run with "
                    "--replay history; use default --replay turns."
                ),
            )
    elif replay == "history":
        try:
            prior_events, final_user_msg = _build_history_replay_inputs(
                case, root_agent_name=root_agent_name
            )
        except ValueError as exc:
            return _TrialOutcome(
                case_id=case_id,
                case_version=case_version,
                trial_index=trial_index,
                status=records_lib.INDEX_AGENT_ERROR,
                error=str(exc),
            )
        user_messages = [final_user_msg]
    else:
        user_messages = case.user_messages()
        if not user_messages:
            return _TrialOutcome(
                case_id=case_id,
                case_version=case_version,
                trial_index=trial_index,
                status=records_lib.INDEX_AGENT_ERROR,
                error="Eval case has no user turns to send.",
            )

    session_cfg = case.session
    pinned_user_id = (
        session_cfg.user_id if session_cfg is not None and session_cfg.user_id else None
    )
    requested_session_id = (
        session_cfg.session_id
        if session_cfg is not None and session_cfg.session_id
        else None
    )
    initial_state = (
        dict(session_cfg.state)
        if session_cfg is not None and session_cfg.state is not None
        else None
    )

    abandoned_usage: dict[str, int] = {}
    abandoned_seconds = 0.0
    max_attempts = 1 + max(0, timeout_retries)
    for attempt in range(1, max_attempts + 1):
        attempt_start = time.perf_counter()
        retry_secs = round(abandoned_seconds, 6) if abandoned_seconds > 0 else None
        user_id = _resolve_trial_user_id(
            pinned_user_id=pinned_user_id,
            requested_session_id=requested_session_id,
            run_id=run_id,
            case_id=case_id,
            trial_index=trial_index,
            attempt=attempt,
            retry_nonce=retry_nonce,
        )
        try:
            session_kwargs: dict[str, Any] = {
                "headers": headers,
                "state": initial_state,
            }
            if prior_events:
                session_kwargs["prior_events"] = prior_events
            if requested_session_id is not None:
                session_kwargs["session_id"] = requested_session_id
            session_resp = create_session(
                base_url,
                app_name,
                user_id,
                **session_kwargs,
            )
            session_id = (
                session_resp.get("id") or requested_session_id
                if requested_session_id is not None
                else session_resp["id"]
            )
        except Exception as exc:
            return _TrialOutcome(
                case_id=case_id,
                case_version=case_version,
                trial_index=trial_index,
                status=records_lib.INDEX_AGENT_ERROR,
                error=format_session_create_error(
                    exc,
                    base_url=base_url,
                    user_id=user_id,
                    session_id=requested_session_id,
                ),
                duration_seconds=round(time.perf_counter() - attempt_start, 6),
                retry_seconds=retry_secs,
                usage=_compose_trial_usage(None, abandoned_usage),
                n_attempts=attempt,
            )

        all_events: list[dict[str, Any]] = []
        if prior_events:
            hist_turn = 0
            for prior_ev in prior_events:
                ev_copy = dict(prior_ev)
                if not (ev_copy.get("invocationId") or ev_copy.get("invocation_id")):
                    if str(ev_copy.get("author") or "").lower() == "user" and ev_copy.get(
                        "content"
                    ):
                        hist_turn += 1
                    ev_copy["invocationId"] = (
                        f"{case_id}-t{trial_index}-hist{max(0, hist_turn - 1)}"
                    )
                all_events.append(ev_copy)
        request_seconds: dict[str, float] = {}
        turn_timing: dict[str, dict[str, float]] = {}
        timed_out_retry = False

        if is_simulated:
            early_outcome, timed_out_retry, retry_usage = asyncio.run(
                _run_simulated_http_turns(
                    case=case,
                    case_id=case_id,
                    case_version=case_version,
                    trial_index=trial_index,
                    session_id=session_id,
                    base_url=base_url,
                    app_name=app_name,
                    headers=headers,
                    user_id=user_id,
                    turn_timeout=turn_timeout,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    attempt_start=attempt_start,
                    retry_secs=retry_secs,
                    abandoned_usage=abandoned_usage,
                    all_events=all_events,
                    request_seconds=request_seconds,
                    turn_timing=turn_timing,
                    records_lib=records_lib,
                    user_simulator_config=user_simulator_config,
                    simulator_client=simulator_client,
                )
            )
            if early_outcome is not None:
                return early_outcome
            if timed_out_retry:
                merged_abandoned = _merge_usage(abandoned_usage, retry_usage)
                if merged_abandoned is not None:
                    abandoned_usage = merged_abandoned
                if _TIMEOUT_RETRY_BACKOFF_SECONDS > 0:
                    time.sleep(_TIMEOUT_RETRY_BACKOFF_SECONDS)
                abandoned_seconds += time.perf_counter() - attempt_start
                continue
        else:
            for turn_idx, user_msg in enumerate(user_messages):
                turn_start_epoch = time.time()
                turn_start = time.perf_counter()
                turn_events: list[dict[str, Any]] = []
                try:
                    for event in run_sse(
                        base_url,
                        app_name,
                        session_id,
                        user_message=dict(user_msg),
                        headers=headers,
                        user_id=user_id,
                        timeout=turn_timeout,
                    ):
                        if isinstance(event, dict):
                            turn_events.append(event)
                except requests.exceptions.ReadTimeout:
                    attempt_usage = _sum_event_usage([*all_events, *turn_events])
                    if attempt < max_attempts:
                        merged_abandoned = _merge_usage(abandoned_usage, attempt_usage)
                        if merged_abandoned is not None:
                            abandoned_usage = merged_abandoned
                        logging.warning(
                            "[generate] %s[trial=%d] /run_sse read timed out on turn %d "
                            "after %gs (attempt %d/%d); retrying in a fresh session.",
                            case_id,
                            trial_index,
                            turn_idx,
                            turn_timeout,
                            attempt,
                            max_attempts,
                        )
                        if _TIMEOUT_RETRY_BACKOFF_SECONDS > 0:
                            time.sleep(_TIMEOUT_RETRY_BACKOFF_SECONDS)
                        abandoned_seconds += time.perf_counter() - attempt_start
                        timed_out_retry = True
                        break
                    if max_attempts == 1:
                        timeout_err = (
                            f"/run_sse read timed out on turn {turn_idx} after "
                            f"{turn_timeout:g}s. Retry with a higher --timeout, "
                            "lower --concurrency, or --retries N."
                        )
                    else:
                        timeout_err = (
                            f"/run_sse read timed out on turn {turn_idx} after "
                            f"{turn_timeout:g}s (attempt {attempt}/{max_attempts}). "
                            "Retry with a higher --timeout or lower --concurrency."
                        )
                    return _TrialOutcome(
                        case_id=case_id,
                        case_version=case_version,
                        trial_index=trial_index,
                        status=records_lib.INDEX_AGENT_ERROR,
                        session_id=session_id,
                        duration_seconds=round(time.perf_counter() - attempt_start, 6),
                        retry_seconds=retry_secs,
                        usage=_compose_trial_usage(attempt_usage, abandoned_usage),
                        n_attempts=attempt,
                        error=timeout_err,
                    )
                except Exception as exc:
                    total_usage = _compose_trial_usage(
                        _sum_event_usage([*all_events, *turn_events]), abandoned_usage
                    )
                    return _TrialOutcome(
                        case_id=case_id,
                        case_version=case_version,
                        trial_index=trial_index,
                        status=records_lib.INDEX_AGENT_ERROR,
                        session_id=session_id,
                        duration_seconds=round(time.perf_counter() - attempt_start, 6),
                        retry_seconds=retry_secs,
                        usage=total_usage,
                        n_attempts=attempt,
                        error=f"/run_sse failed on turn {turn_idx}: {type(exc).__name__}: {exc}",
                    )
                turn_elapsed = round(time.perf_counter() - turn_start, 6)
                if not turn_events:
                    return _TrialOutcome(
                        case_id=case_id,
                        case_version=case_version,
                        trial_index=trial_index,
                        status=records_lib.INDEX_AGENT_ERROR,
                        session_id=session_id,
                        duration_seconds=round(time.perf_counter() - attempt_start, 6),
                        retry_seconds=retry_secs,
                        usage=_compose_trial_usage(
                            _sum_event_usage(all_events), abandoned_usage
                        ),
                        n_attempts=attempt,
                        error=f"Inference returned no agent events on turn {turn_idx}.",
                    )

                sse_error = _record_sse_turn_events(
                    all_events=all_events,
                    turn_events=turn_events,
                    user_msg=user_msg,
                    case_id=case_id,
                    trial_index=trial_index,
                    turn_idx=turn_idx,
                    turn_start_epoch=turn_start_epoch,
                    turn_elapsed=turn_elapsed,
                    request_seconds=request_seconds,
                    turn_timing=turn_timing,
                )
                if sse_error is not None:
                    return _TrialOutcome(
                        case_id=case_id,
                        case_version=case_version,
                        trial_index=trial_index,
                        status=records_lib.INDEX_AGENT_ERROR,
                        session_id=session_id,
                        raw_events=tuple(all_events),
                        duration_seconds=round(time.perf_counter() - attempt_start, 6),
                        retry_seconds=retry_secs,
                        usage=_compose_trial_usage(
                            _sum_event_usage(all_events), abandoned_usage
                        ),
                        n_attempts=attempt,
                        error=f"Agent error on turn {turn_idx}: {sse_error}",
                    )

        if timed_out_retry:
            continue

        attempt_duration = round(time.perf_counter() - attempt_start, 6)
        resolved_trajectory_id = trajectory_id or ids_lib.trajectory_id(
            run_id, case_id, trial_index
        )
        final_state = events_lib.apply_state_deltas(initial_state, all_events)
        try:
            conversion = events_lib.events_to_atif(
                all_events,
                agent_name=root_agent_name,
                agent_version=agent_version,
                session_id=session_id,
                trajectory_id=resolved_trajectory_id,
                agents=static_agents,
                turn_timing=turn_timing,
                request_seconds=request_seconds,
                final_state=final_state or None,
            )
        except Exception as exc:
            return _TrialOutcome(
                case_id=case_id,
                case_version=case_version,
                trial_index=trial_index,
                status=records_lib.INDEX_AGENT_ERROR,
                session_id=session_id,
                duration_seconds=attempt_duration,
                retry_seconds=retry_secs,
                usage=_compose_trial_usage(_sum_event_usage(all_events), abandoned_usage),
                n_attempts=attempt,
                error=f"ATIF conversion failed: {type(exc).__name__}: {exc}",
            )

        return _TrialOutcome(
            case_id=case_id,
            case_version=case_version,
            trial_index=trial_index,
            status=records_lib.INDEX_OK,
            session_id=session_id,
            trajectory=conversion.trajectory,
            raw_events=tuple(all_events),
            losses=tuple(conversion.losses),
            duration_seconds=attempt_duration,
            retry_seconds=retry_secs,
            usage=_compose_trial_usage(
                _usage_from_trajectory(conversion.trajectory), abandoned_usage
            ),
            model_name=(
                conversion.trajectory.agent.model.name
                if conversion.trajectory.agent.model
                else None
            ),
            n_attempts=attempt,
        )

    raise AssertionError("Unreachable: max_attempts >= 1")


def run_bundle_inference(
    *,
    dataset: LoadedDataset,
    runs_root: Path,
    base_url: str,
    app_name: str,
    trials: int = 1,
    concurrency: int = 4,
    turn_timeout: float | None = None,
    timeout_retries: int = _DEFAULT_TIMEOUT_RETRIES,
    replay: ReplayMode = "turns",
    trajectory_format: TrajectoryFormat = "atif",
    custom_headers: tuple[str, ...] = (),
    agent_name: str | None = None,
    framework: str | None = "adk",
    language: str | None = "python",
    agent_source_dir: Path | None = None,
    agent_source_label: str | None = None,
    code_snapshot: CodeSnapshot | None = None,
    batch_id: str | None = None,
    labels: Mapping[str, str] | None = None,
    run_id: str | None = None,
    now: datetime.datetime | None = None,
    keep_running: bool = False,
    heartbeat_interval: float = RUNNING_HEARTBEAT_SECONDS,
    user_simulator_config: Mapping[str, Any] | None = None,
    simulator_client: Any | None = None,
) -> GeneratedRunBundle:
    """Execute HTTP multi-turn replay over `dataset` and write an RFC-1226 Run Bundle."""
    # Lazy import keeps CLI cold startup fast when eval is not invoked.
    from google.agent_eval import bundle_io, events, ids, records

    has_scenario_cases = any(
        getattr(case, "user_scenario", None) is not None for case in dataset.cases
    )
    resolved_sim_config: Any = None
    user_simulator_record: dict[str, Any] | None = None
    if has_scenario_cases:
        if replay == "history":
            raise click.UsageError(
                "--replay history cannot be used with 'conversation_scenario' "
                "(user simulator) cases; use default --replay turns."
            )
        from google.agent_eval import simulation as simulation_lib

        try:
            resolved_sim_config = (
                simulation_lib.UserSimulatorConfig.model_validate(
                    dict(user_simulator_config)
                )
                if user_simulator_config is not None
                else simulation_lib.UserSimulatorConfig()
            )
            for case in dataset.cases:
                scenario = getattr(case, "user_scenario", None)
                if scenario is None:
                    continue
                persona = simulation_lib.resolve_persona(scenario.user_persona)
                if (
                    resolved_sim_config.custom_instructions is not None
                    and persona is not None
                ):
                    simulation_lib.validate_custom_instructions(
                        resolved_sim_config.custom_instructions,
                        require_persona=True,
                    )
        except Exception as exc:
            raise click.UsageError(
                f"Invalid user simulator configuration or scenario: {exc}"
            ) from exc
        user_simulator_record = resolved_sim_config.to_run_record_dict()

    started = now or datetime.datetime.now(datetime.UTC)
    target_run_id = run_id or ids.new_run_id(
        started, f"{dataset.dataset_id}|{dataset.dataset_version}|{trials}"
    )
    run_dir = runs_root / target_run_id
    http_base = resolve_agent_endpoints(base_url).http_base
    headers = build_remote_headers(custom_headers, base_url)
    effective_timeout = (
        DEFAULT_TURN_TIMEOUT if turn_timeout is None else float(turn_timeout)
    )

    if code_snapshot is not None:
        code_ref, code_patch = code_snapshot.code, code_snapshot.patch
    else:
        code_ref, code_patch = _collect_code_provenance(
            agent_source_dir, url=http_base, records_lib=records
        )

    root_agent_name, static_agents = _fetch_static_agents(
        base_url=http_base, app_name=app_name, headers=headers
    )
    resolved_agent_name = agent_name or root_agent_name
    source_snapshot = (
        _snapshot_agent_source_dir(agent_source_dir, label=agent_source_label)
        if agent_source_dir is not None
        else None
    )
    definition_version, definition_scope = _compute_definition_version(
        static_agents, source_snapshot, ids
    )

    configured_model, runtime_config = _resolve_runtime_agent_metadata(
        static_agents=static_agents,
        base_url=http_base,
        app_name=app_name,
        headers=headers,
        agent_source_dir=agent_source_dir,
    )
    resolved_configured_model = configured_model or _configured_model_from_static_agents(
        static_agents
    )
    agent_config = build_agent_config_from_agents(static_agents, runtime_config)
    tracker = _RunningRunTracker(
        run_dir,
        _build_initial_running_record(
            run_id=target_run_id,
            started=started,
            dataset=dataset,
            trials=trials,
            resolved_agent_name=resolved_agent_name,
            framework=framework,
            language=language,
            endpoint=http_base,
            definition_version=definition_version,
            definition_scope=definition_scope,
            agent_config=agent_config,
            code=code_ref,
            batch_id=batch_id,
            labels=labels,
            raw_format="adk_events",
            trajectory_format=trajectory_format,
            replay=replay,
            configured_model=resolved_configured_model,
            user_simulator=user_simulator_record,
            records=records,
        ),
        bundle_io=bundle_io,
        records=records,
        heartbeat_interval=heartbeat_interval,
    )

    jobs = [(case, trial_idx) for case in dataset.cases for trial_idx in range(trials)]
    outcomes: list[_TrialOutcome] = []
    tracker.start()
    try:
        pool = ThreadPoolExecutor(max_workers=max(1, concurrency))
        interrupted = False
        try:
            future_map = {
                pool.submit(
                    _run_single_trial,
                    case=case,
                    trial_index=trial_idx,
                    run_id=target_run_id,
                    base_url=http_base,
                    app_name=app_name,
                    headers=headers,
                    root_agent_name=root_agent_name,
                    static_agents=static_agents,
                    events_lib=events,
                    ids_lib=ids,
                    records_lib=records,
                    agent_version=definition_version,
                    turn_timeout=effective_timeout,
                    timeout_retries=timeout_retries,
                    replay=replay,
                    user_simulator_config=resolved_sim_config,
                    simulator_client=simulator_client,
                ): (case.eval_case_id, trial_idx)
                for case, trial_idx in jobs
            }
            for future in as_completed(future_map):
                case_id, trial_idx = future_map[future]
                try:
                    outcome = future.result()
                except Exception as exc:
                    outcome = _TrialOutcome(
                        case_id=case_id,
                        case_version=None,
                        trial_index=trial_idx,
                        status=records.INDEX_AGENT_ERROR,
                        error=f"Worker crashed: {type(exc).__name__}: {exc}",
                    )
                outcomes.append(outcome)
                tracker.record_outcome(ok=outcome.status == records.INDEX_OK)
                if outcome.status == records.INDEX_OK:
                    print(
                        f"[generate] {outcome.case_id}[trial={outcome.trial_index}] done",
                        flush=True,
                    )
                else:
                    print(
                        f"[generate] {outcome.case_id}[trial={outcome.trial_index}] "
                        f"FAILED: {outcome.error}",
                        file=sys.stderr,
                        flush=True,
                    )
        except BaseException:
            interrupted = True
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            if not interrupted:
                pool.shutdown(wait=True)
        tracker.stop()
        return _write_run_bundle_outcomes(
            outcomes=outcomes,
            dataset=dataset,
            run_id=target_run_id,
            run_dir=run_dir,
            started=started,
            now=now,
            trials=trials,
            resolved_agent_name=resolved_agent_name,
            root_agent_name=root_agent_name,
            framework=framework,
            language=language,
            endpoint=http_base,
            definition_version=definition_version,
            definition_scope=definition_scope,
            agent_config=agent_config,
            code=code_ref,
            code_patch=code_patch,
            batch_id=batch_id,
            labels=labels,
            raw_format="adk_events",
            trajectory_format=trajectory_format,
            replay=replay,
            static_agents=static_agents,
            configured_model=configured_model,
            user_simulator=user_simulator_record,
            keep_running=keep_running,
            bundle_io=bundle_io,
            ids=ids,
            records=records,
        )
    except BaseException as exc:
        tracker.mark_stopped(
            error=None if isinstance(exc, KeyboardInterrupt) else str(exc) or None
        )
        raise
    finally:
        tracker.stop()


def _write_run_bundle_outcomes(
    *,
    outcomes: list[_TrialOutcome],
    dataset: LoadedDataset,
    run_id: str,
    run_dir: Path,
    started: datetime.datetime,
    now: datetime.datetime | None,
    trials: int,
    resolved_agent_name: str,
    root_agent_name: str,
    framework: str | None,
    language: str | None,
    endpoint: str | None,
    definition_version: str | None,
    definition_scope: dict[str, Any] | None = None,
    agent_config: dict[str, Any] | None = None,
    code: Any | None = None,
    code_patch: bytes | None = None,
    batch_id: str | None,
    labels: Mapping[str, str] | None,
    raw_format: str | None,
    trajectory_format: TrajectoryFormat = "atif",
    replay: ReplayMode = "turns",
    static_agents: list[dict[str, Any]] | None = None,
    configured_model: str | None = None,
    user_simulator: dict[str, Any] | None = None,
    keep_running: bool = False,
    bundle_io: Any,
    ids: Any,
    records: Any,
) -> GeneratedRunBundle:
    outcomes.sort(key=lambda item: (item.case_id, item.trial_index))

    writer = bundle_io.BundleWriter(run_dir)
    index_entries: list[Any] = []
    observed_model: str | None = None
    ok_trials = 0
    agent_errors = 0

    for outcome in outcomes:
        trajectory_id = ids.trajectory_id(run_id, outcome.case_id, outcome.trial_index)
        if outcome.status == records.INDEX_OK and outcome.trajectory is not None:
            ok_trials += 1
            if observed_model is None and outcome.model_name:
                observed_model = outcome.model_name
            stem = writer.file_stem(outcome.case_id, outcome.trial_index)
            if trajectory_format == "agentdata":
                agentdata_doc = _events_to_agentdata(
                    outcome.raw_events, static_agents=static_agents
                )
                rel_path, traj_version = writer.write_agentdata_trajectory(
                    stem, agentdata_doc
                )
            else:
                rel_path, traj_version = writer.write_trajectory(stem, outcome.trajectory)
            raw_path = (
                writer.write_raw_events(stem, outcome.raw_events)
                if outcome.raw_events
                else None
            )
            index_entries.append(
                records.IndexEntry(
                    trajectory_id=trajectory_id,
                    run_id=run_id,
                    case_id=outcome.case_id,
                    trial_index=outcome.trial_index,
                    trajectory_version=traj_version,
                    case_version=outcome.case_version,
                    status=records.INDEX_OK,
                    path=rel_path,
                    raw_path=raw_path,
                    n_attempts=outcome.n_attempts,
                    lossy=bool(set(outcome.losses) - {"synthetic_tool_call_ids"}),
                    losses=list(outcome.losses),
                    session_id=outcome.session_id,
                    usage=outcome.usage,
                    duration_seconds=outcome.duration_seconds,
                    retry_seconds=outcome.retry_seconds,
                )
            )
        else:
            agent_errors += 1
            raw_path = None
            if outcome.raw_events:
                stem = writer.file_stem(outcome.case_id, outcome.trial_index)
                raw_path = writer.write_raw_events(stem, outcome.raw_events)
            index_entries.append(
                records.IndexEntry(
                    trajectory_id=trajectory_id,
                    run_id=run_id,
                    case_id=outcome.case_id,
                    trial_index=outcome.trial_index,
                    case_version=outcome.case_version,
                    status=records.INDEX_AGENT_ERROR,
                    error=outcome.error or "Unknown inference error",
                    raw_path=raw_path,
                    n_attempts=outcome.n_attempts,
                    session_id=outcome.session_id,
                    usage=outcome.usage,
                    duration_seconds=outcome.duration_seconds,
                    retry_seconds=outcome.retry_seconds,
                )
            )

    writer.write_index(index_entries)
    writer.write_test_cases(dataset.test_case_file)

    ended = now or datetime.datetime.now(datetime.UTC)
    resolved_configured_model = configured_model or _configured_model_from_static_agents(
        static_agents
    )
    total_trials = len(outcomes)
    error_rate = (agent_errors / total_trials) if total_trials > 0 else None

    fingerprint, _ = candidate_fingerprint(
        {},
        {
            "name": resolved_agent_name,
            "model_name": resolved_configured_model or observed_model,
            "kwargs": {"definition_version": definition_version}
            if definition_version
            else {},
        },
    )

    run_record = records.RunRecord(
        run_id=run_id,
        revision=1,
        kind="inference",
        raw_format=raw_format,
        trajectory_format=trajectory_format,
        batch_id=batch_id,
        display_name=dataset.display_name,
        candidate={
            "name": resolved_agent_name,
            "fingerprint": fingerprint,
        },
        state="RUNNING" if keep_running else ("SUCCEEDED" if ok_trials > 0 else "FAILED"),
        error=(
            f"All {total_trials} trial(s) ended in AGENT_ERROR."
            if not keep_running and ok_trials == 0 and total_trials > 0
            else None
        ),
        create_time=records.format_time(started),
        start_time=records.format_time(started),
        end_time=None if keep_running else records.format_time(ended),
        updated_at=records.format_time(ended) if keep_running else None,
        engine=records.Engine(name="agents-cli", version=_cli_version()),
        agent=records.AgentRef(
            name=resolved_agent_name,
            framework=framework,
            language=language,
            endpoint=endpoint,
            definition_version=definition_version,
            definition_scope=definition_scope,
            config=agent_config,
        ),
        code=code,
        dataset=records.DatasetRef(
            id=dataset.dataset_id,
            name=dataset.display_name,
            version=dataset.dataset_version,
            uri=str(dataset.path),
            case_count=len(dataset.cases),
        ),
        selection=(
            records.Selection(case_ids=list(dataset.selected_case_ids))
            if dataset.selected_case_ids is not None
            else None
        ),
        inference=records.InferenceInfo(
            model=observed_model,
            configured_model=resolved_configured_model,
            trials_per_case=trials,
            replay=replay,
            user_simulator=user_simulator,
        ),
        labels=dict(labels) if labels else None,
        error_rate=error_rate,
        counts=records.Counts(
            scheduled=total_trials,
            trajectories=ok_trials,
            agent_errors=agent_errors,
            infra_excluded=0,
            graded=0,
            judge_errors=0,
        ),
    )
    if code_patch is not None:
        patch_path = run_dir / CODE_PATCH_FILE
        patch_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_patch = patch_path.with_name(patch_path.name + ".tmp")
        tmp_patch.write_bytes(code_patch)
        tmp_patch.replace(patch_path)
    writer.write_run(run_record)
    return GeneratedRunBundle(
        run_id=run_id,
        run_dir=run_dir.resolve(),
        dataset=dataset,
        total_trials=total_trials,
        ok_trials=ok_trials,
        agent_errors=agent_errors,
        root_agent_name=root_agent_name,
        trajectory_format=trajectory_format,
        replay=replay,
    )


def _legacy_dataset_payload_for_override(dataset: LoadedDataset) -> dict[str, Any]:
    """Build a legacy EvaluationDataset input dict for filtered or ADK evalset cases."""
    eval_cases: list[dict[str, Any]] = []
    for case in dataset.cases:
        if getattr(case, "user_scenario", None) is not None:
            raise click.UsageError(
                f"Eval case {case.eval_case_id!r} uses 'conversation_scenario' "
                "(user simulator), which is not supported by extension "
                "eval.generate overrides; run against an HTTP server (--url) "
                "or an ADK agent."
            )
        user_msgs = case.user_messages()
        if len(user_msgs) == 1:
            eval_cases.append(
                {"eval_case_id": case.eval_case_id, "prompt": dict(user_msgs[0])}
            )
        else:
            eval_cases.append(
                {
                    "eval_case_id": case.eval_case_id,
                    "agent_data": {
                        "turns": [
                            {
                                "turn_index": idx,
                                "turn_id": f"turn_{idx}",
                                "events": [
                                    {"author": "user", "content": dict(msg)},
                                ],
                            }
                            for idx, msg in enumerate(user_msgs)
                        ]
                    },
                }
            )
    return {"eval_cases": eval_cases}


def _events_and_timing_from_override_case(
    *,
    case: Any,
    case_id: str,
    trial_index: int,
    trace_case: Mapping[str, Any] | None,
    telemetry_case: Mapping[str, Any] | None,
    fallback_case_seconds: float,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, float]], dict[str, float], float]:
    """Convert one override trace/telemetry case into ADK events and turn timing."""
    all_events: list[dict[str, Any]] = []
    turn_timing: dict[str, dict[str, float]] = {}
    request_seconds: dict[str, float] = {}
    user_messages = case.user_messages()

    raw_turns = (
        telemetry_case.get("turns") if isinstance(telemetry_case, Mapping) else None
    )
    if isinstance(raw_turns, list) and raw_turns:
        total_dur = 0.0
        has_dur = False
        for t_idx, raw_turn in enumerate(raw_turns):
            if not isinstance(raw_turn, Mapping):
                continue
            turn_map: dict[str, Any] = {str(k): v for k, v in raw_turn.items()}
            inv_id = f"{case_id}-t{trial_index}-turn{t_idx}"
            raw_events = turn_map.get("events")
            turn_events = (
                [dict(ev) for ev in raw_events if isinstance(ev, Mapping)]
                if isinstance(raw_events, list)
                else []
            )
            has_user = any(
                str(ev.get("author") or "").lower() == "user" for ev in turn_events
            )
            if not has_user and t_idx < len(user_messages):
                all_events.append(
                    {
                        "author": "user",
                        "invocationId": inv_id,
                        "content": dict(user_messages[t_idx]),
                    }
                )
            for ev in turn_events:
                if not (ev.get("invocationId") or ev.get("invocation_id")):
                    ev["invocationId"] = inv_id
                all_events.append(ev)
            raw_dur = turn_map.get("duration_seconds")
            if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
                dur = round(max(0.0, float(raw_dur)), 6)
                turn_timing[inv_id] = {"total_seconds": dur}
                request_seconds[inv_id] = dur
                total_dur += dur
                has_dur = True
        return (
            all_events,
            turn_timing,
            request_seconds,
            round(total_dur if has_dur else fallback_case_seconds, 6),
        )

    # Fallback when an override wrote only the legacy EvaluationDataset trace JSON.
    agent_data = trace_case.get("agent_data") if isinstance(trace_case, Mapping) else None
    trace_turns = agent_data.get("turns") if isinstance(agent_data, Mapping) else None
    turns_list = (
        [t for t in trace_turns if isinstance(t, dict)]
        if isinstance(trace_turns, list)
        else []
    )
    per_turn_dur = round(fallback_case_seconds / max(1, len(turns_list)), 6)
    for t_idx, turn in enumerate(turns_list):
        inv_id = f"{case_id}-t{trial_index}-turn{t_idx}"
        raw_events = turn.get("events")
        turn_events = (
            [dict(ev) for ev in raw_events if isinstance(ev, Mapping)]
            if isinstance(raw_events, list)
            else []
        )
        has_user = any(
            str(ev.get("author") or "").lower() == "user" for ev in turn_events
        )
        if not has_user and t_idx < len(user_messages):
            all_events.append(
                {
                    "author": "user",
                    "invocationId": inv_id,
                    "content": dict(user_messages[t_idx]),
                }
            )
        for ev in turn_events:
            if not (ev.get("invocationId") or ev.get("invocation_id")):
                ev["invocationId"] = inv_id
            all_events.append(ev)
        turn_timing[inv_id] = {"total_seconds": per_turn_dur}
        request_seconds[inv_id] = per_turn_dur

    return all_events, turn_timing, request_seconds, round(fallback_case_seconds, 6)


EVAL_TIMEOUT_ENV = "AGENTS_CLI_EVAL_TIMEOUT"
EVAL_RETRIES_ENV = "AGENTS_CLI_EVAL_RETRIES"


def override_eval_args(
    *,
    turn_timeout: float | None,
    retries: int | None,
) -> list[str]:
    """Optional `--timeout`/`--retries` argv forwarded when the user set them."""
    argv: list[str] = []
    if turn_timeout is not None:
        argv += ["--timeout", f"{turn_timeout:g}"]
    if retries is not None:
        argv += ["--retries", str(retries)]
    return argv


def override_eval_env(
    *,
    turn_timeout: float | None,
    retries: int | None,
) -> dict[str, str]:
    """Env vars carrying optional timeout/retries to `eval.generate` overrides."""
    env: dict[str, str] = {}
    if turn_timeout is not None:
        env[EVAL_TIMEOUT_ENV] = f"{turn_timeout:g}"
    if retries is not None:
        env[EVAL_RETRIES_ENV] = str(retries)
    return env


def run_bundle_inference_via_override(
    *,
    dataset: LoadedDataset,
    runs_root: Path,
    override: Any,
    project_root: Path | None,
    trials: int = 1,
    url: str | None = None,
    app_name: str = DEFAULT_APP_NAME,
    concurrency: int = 4,
    default_concurrency: int = 4,
    turn_timeout: float | None = None,
    retries: int | None = None,
    custom_headers: tuple[str, ...] = (),
    agent_name: str | None = None,
    framework: str | None = None,
    language: str | None = "python",
    agent_source_dir: Path | None = None,
    agent_source_label: str | None = None,
    code_snapshot: CodeSnapshot | None = None,
    batch_id: str | None = None,
    labels: Mapping[str, str] | None = None,
    run_id: str | None = None,
    now: datetime.datetime | None = None,
    keep_running: bool = False,
    heartbeat_interval: float = RUNNING_HEARTBEAT_SECONDS,
) -> GeneratedRunBundle:
    """Run an `eval.generate` extension override and package its output as a Run Bundle."""
    from google.agent_eval import bundle_io, events, ids, records
    from google.agents.cli.extension._overrides import run_override

    started = now or datetime.datetime.now(datetime.UTC)
    target_run_id = run_id or ids.new_run_id(
        started, f"{dataset.dataset_id}|{dataset.dataset_version}|{trials}"
    )
    run_dir = runs_root / target_run_id
    resolved_agent_name = agent_name or _FALLBACK_ROOT_AGENT_NAME
    source_snapshot = (
        _snapshot_agent_source_dir(agent_source_dir, label=agent_source_label)
        if agent_source_dir is not None
        else None
    )
    definition_version, definition_scope = _compute_definition_version(
        None, source_snapshot, ids
    )
    if code_snapshot is not None:
        code_ref, code_patch = code_snapshot.code, code_snapshot.patch
    else:
        code_ref, code_patch = _collect_code_provenance(
            agent_source_dir, url=url, records_lib=records
        )
    override_configured_model = (
        None
        if url and not _is_loopback_url(url)
        else _configured_model_from_source(agent_source_dir or project_root)
    )
    tracker = _RunningRunTracker(
        run_dir,
        _build_initial_running_record(
            run_id=target_run_id,
            started=started,
            dataset=dataset,
            trials=trials,
            resolved_agent_name=resolved_agent_name,
            framework=framework or override.extension_name,
            language=language,
            endpoint=url,
            definition_version=definition_version,
            definition_scope=definition_scope,
            agent_config=None,
            code=code_ref,
            batch_id=batch_id,
            labels=labels,
            raw_format="adk_events",
            trajectory_format="atif",
            replay="turns",
            configured_model=override_configured_model,
            records=records,
        ),
        bundle_io=bundle_io,
        records=records,
        heartbeat_interval=heartbeat_interval,
    )
    outcomes: list[_TrialOutcome] = []
    tracker.start()
    try:
        return _run_override_body(
            dataset=dataset,
            override=override,
            run_override=run_override,
            project_root=project_root,
            trials=trials,
            url=url,
            app_name=app_name,
            concurrency=concurrency,
            default_concurrency=default_concurrency,
            turn_timeout=turn_timeout,
            retries=retries,
            custom_headers=custom_headers,
            resolved_agent_name=resolved_agent_name,
            framework=framework,
            language=language,
            definition_version=definition_version,
            definition_scope=definition_scope,
            code_ref=code_ref,
            code_patch=code_patch,
            batch_id=batch_id,
            labels=labels,
            target_run_id=target_run_id,
            run_dir=run_dir,
            started=started,
            now=now,
            configured_model=override_configured_model,
            keep_running=keep_running,
            tracker=tracker,
            outcomes=outcomes,
            bundle_io=bundle_io,
            events=events,
            ids=ids,
            records=records,
        )
    except BaseException as exc:
        tracker.mark_stopped(
            error=None if isinstance(exc, KeyboardInterrupt) else str(exc) or None
        )
        raise
    finally:
        tracker.stop()


def _run_override_body(
    *,
    dataset: LoadedDataset,
    override: Any,
    run_override: Any,
    project_root: Path | None,
    trials: int,
    url: str | None,
    app_name: str,
    concurrency: int,
    default_concurrency: int,
    turn_timeout: float | None,
    retries: int | None,
    custom_headers: tuple[str, ...],
    resolved_agent_name: str,
    framework: str | None,
    language: str | None,
    definition_version: str | None,
    definition_scope: dict[str, Any] | None,
    code_ref: Any | None,
    code_patch: bytes | None,
    batch_id: str | None,
    labels: Mapping[str, str] | None,
    target_run_id: str,
    run_dir: Path,
    started: datetime.datetime,
    now: datetime.datetime | None,
    configured_model: str | None,
    keep_running: bool,
    tracker: _RunningRunTracker,
    outcomes: list[_TrialOutcome],
    bundle_io: Any,
    events: Any,
    ids: Any,
    records: Any,
) -> GeneratedRunBundle:

    with tempfile.TemporaryDirectory(prefix="agents-cli-eval-override-") as tmp_str:
        tmp_dir = Path(tmp_str)
        if (
            dataset.source_format == "legacy_dataset"
            and dataset.selected_case_ids is None
            and dataset.path.is_file()
        ):
            input_dataset_path = dataset.path.resolve()
        else:
            input_dataset_path = tmp_dir / "input_dataset.json"
            input_dataset_path.write_text(
                json.dumps(_legacy_dataset_payload_for_override(dataset), indent=2),
                encoding="utf-8",
            )

        extra_override_args = override_eval_args(
            turn_timeout=turn_timeout,
            retries=retries,
        )
        extra_override_env = override_eval_env(
            turn_timeout=turn_timeout,
            retries=retries,
        )

        for trial_idx in range(trials):
            traces_file = tmp_dir / f"traces_trial_{trial_idx}.json"
            telemetry_file = tmp_dir / f"telemetry_trial_{trial_idx}.json"
            argv = [
                "--dataset",
                str(input_dataset_path),
                "--output",
                str(traces_file),
            ]
            if url:
                argv += ["--url", url]
            if app_name != DEFAULT_APP_NAME:
                argv += ["--app-name", app_name]
            if concurrency != default_concurrency:
                argv += ["--concurrency", str(concurrency)]
            argv += extra_override_args
            for header in custom_headers:
                argv += ["--header", header]

            trial_start = time.perf_counter()
            run_override(
                override,
                argv,
                display_path="eval generate",
                cwd=project_root,
                extra_env={
                    EVAL_TELEMETRY_PATH_ENV: str(telemetry_file),
                    **extra_override_env,
                },
            )
            trial_elapsed = max(0.0, time.perf_counter() - trial_start)

            trace_cases: list[Mapping[str, Any]] = []
            if traces_file.is_file():
                try:
                    raw_traces = json.loads(traces_file.read_text(encoding="utf-8"))
                    if isinstance(raw_traces, Mapping) and isinstance(
                        raw_traces.get("eval_cases"), list
                    ):
                        trace_cases = [
                            c for c in raw_traces["eval_cases"] if isinstance(c, Mapping)
                        ]
                except ValueError as exc:
                    raise click.ClickException(
                        f"Extension '{override.extension_name}' wrote invalid trace JSON: {exc}"
                    ) from exc

            telemetry_cases: list[Mapping[str, Any]] = []
            if telemetry_file.is_file():
                try:
                    raw_tel = json.loads(telemetry_file.read_text(encoding="utf-8"))
                    if isinstance(raw_tel, Mapping) and isinstance(
                        raw_tel.get("cases"), list
                    ):
                        telemetry_cases = [
                            c for c in raw_tel["cases"] if isinstance(c, Mapping)
                        ]
                except ValueError as exc:
                    logging.warning("Ignoring invalid override telemetry JSON: %s", exc)

            trace_by_id = {
                str(cid): c
                for c in trace_cases
                if (cid := c.get("eval_case_id") or c.get("eval_id") or c.get("id"))
            }
            tel_by_id = {
                str(cid): c
                for c in telemetry_cases
                if (cid := c.get("eval_case_id") or c.get("eval_id") or c.get("id"))
            }
            allow_positional_trace = not trace_by_id and len(trace_cases) == len(
                dataset.cases
            )
            allow_positional_tel = not tel_by_id and len(telemetry_cases) == len(
                dataset.cases
            )
            fallback_case_seconds = trial_elapsed / max(1, len(dataset.cases))

            for idx, case in enumerate(dataset.cases):
                case_id = str(case.eval_case_id)
                trace_case = (
                    trace_by_id.get(case_id)
                    if trace_by_id
                    else (trace_cases[idx] if allow_positional_trace else None)
                )
                tel_case = (
                    tel_by_id.get(case_id)
                    if tel_by_id
                    else (telemetry_cases[idx] if allow_positional_tel else None)
                )
                if trace_case is None and tel_case is None:
                    outcomes.append(
                        _TrialOutcome(
                            case_id=case_id,
                            case_version=case.case_version,
                            trial_index=trial_idx,
                            status=records.INDEX_AGENT_ERROR,
                            error=(
                                f"Extension override did not return output for case "
                                f"{case_id!r}."
                            ),
                        )
                    )
                    tracker.record_outcome(ok=False)
                    continue
                all_events, turn_timing, request_seconds, case_duration = (
                    _events_and_timing_from_override_case(
                        case=case,
                        case_id=case_id,
                        trial_index=trial_idx,
                        trace_case=trace_case,
                        telemetry_case=tel_case,
                        fallback_case_seconds=fallback_case_seconds,
                    )
                )
                if not all_events:
                    outcomes.append(
                        _TrialOutcome(
                            case_id=case_id,
                            case_version=case.case_version,
                            trial_index=trial_idx,
                            status=records.INDEX_AGENT_ERROR,
                            error="Extension override produced no events for this case.",
                        )
                    )
                    tracker.record_outcome(ok=False)
                    continue
                session_id = f"{target_run_id}-{case_id}-t{trial_idx}"
                trajectory_id = ids.trajectory_id(target_run_id, case_id, trial_idx)
                try:
                    conversion = events.events_to_atif(
                        all_events,
                        agent_name=resolved_agent_name,
                        agent_version=definition_version,
                        session_id=session_id,
                        trajectory_id=trajectory_id,
                        turn_timing=turn_timing or None,
                        request_seconds=request_seconds or None,
                    )
                except Exception as exc:
                    outcomes.append(
                        _TrialOutcome(
                            case_id=case_id,
                            case_version=case.case_version,
                            trial_index=trial_idx,
                            status=records.INDEX_AGENT_ERROR,
                            session_id=session_id,
                            error=f"ATIF conversion failed: {type(exc).__name__}: {exc}",
                        )
                    )
                    tracker.record_outcome(ok=False)
                    continue

                outcomes.append(
                    _TrialOutcome(
                        case_id=case_id,
                        case_version=case.case_version,
                        trial_index=trial_idx,
                        status=records.INDEX_OK,
                        session_id=session_id,
                        trajectory=conversion.trajectory,
                        raw_events=tuple(all_events),
                        losses=tuple(conversion.losses),
                        duration_seconds=case_duration,
                        usage=_usage_from_trajectory(conversion.trajectory),
                        model_name=(
                            conversion.trajectory.agent.model.name
                            if conversion.trajectory.agent.model
                            else None
                        ),
                    )
                )
                print(
                    f"[generate] {case_id}[trial={trial_idx}] done",
                    flush=True,
                )
                tracker.record_outcome(ok=True)

    tracker.stop()
    return _write_run_bundle_outcomes(
        outcomes=outcomes,
        dataset=dataset,
        run_id=target_run_id,
        run_dir=run_dir,
        started=started,
        now=now,
        trials=trials,
        resolved_agent_name=resolved_agent_name,
        root_agent_name=resolved_agent_name,
        framework=framework or override.extension_name,
        language=language,
        endpoint=url,
        definition_version=definition_version,
        definition_scope=definition_scope,
        code=code_ref,
        code_patch=code_patch,
        batch_id=batch_id,
        labels=labels,
        raw_format="adk_events",
        configured_model=configured_model,
        keep_running=keep_running,
        bundle_io=bundle_io,
        ids=ids,
        records=records,
    )


def plan_bundle_inference_retry(bundle_dir: Path) -> RetryInferencePlan:
    """Inspect a Run Bundle and list missing or `AGENT_ERROR` trial slots to retry.

    Applies `latest OK wins` per `(case_id, case_version, trial_index)` slot so
    existing `OK` trials (and `INFRA_EXCLUDED` entries) are never overwritten.
    """
    from google.agent_eval import bundle_io, ids, records

    resolved_dir = bundle_dir.resolve()
    bundle = bundle_io.Bundle(resolved_dir)
    run_record = bundle.run()
    raw_index = bundle.index(resolve=False)
    test_case_file = bundle.test_cases()
    loaded_from_fallback_uri = False

    if (
        not test_case_file.test_cases
        and run_record.dataset is not None
        and run_record.dataset.uri
    ):
        uri_path = Path(run_record.dataset.uri)
        if uri_path.is_file():
            selection_filters = (
                tuple(run_record.selection.case_ids)
                if run_record.selection is not None and run_record.selection.case_ids
                else ()
            )
            retry_catalog = (
                DatasetCatalog.for_repo(resolved_dir.parent.parent.parent)
                if resolved_dir.parent.name == "runs"
                and resolved_dir.parent.parent.name == "artifacts"
                else None
            )
            loaded = load_dataset(
                uri_path, case_filters=selection_filters, catalog=retry_catalog
            )
            test_case_file = loaded.test_case_file
            loaded_from_fallback_uri = True

    case_by_id: dict[str, Any] = {tc.eval_case_id: tc for tc in test_case_file.test_cases}
    fallback_versions: dict[str, str | None] = {
        cid: (tc.case_version or tc.computed_version()) for cid, tc in case_by_id.items()
    }
    grouped = bundle_io.group_index_slots(
        raw_index, fallback_case_versions=fallback_versions
    )

    def _has_ok_trajectory(row: Any) -> bool:
        return (
            row.status == records.INDEX_OK
            and row.path is not None
            and (bundle.holder_dir(row) / row.path).is_file()
        )

    preserved_entries: list[Any] = []
    slots_to_retry: list[RetryInferenceSlot] = []
    unresolvable_case_ids: list[str] = []
    seen_slots: set[tuple[str, str | None, int]] = set()
    seen_case_trials: set[tuple[str, int]] = set()

    for slot_key, rows in grouped.items():
        seen_slots.add(slot_key)
        seen_case_trials.add((slot_key[0], slot_key[2]))
        winner = bundle_io.resolve_index_slot(rows, is_ok=_has_ok_trajectory)
        if _has_ok_trajectory(winner):
            preserved_entries.append(winner)
            continue

        if winner.status == records.INDEX_INFRA_EXCLUDED:
            preserved_entries.append(winner)
            continue

        prior_attempts = max(max((row.n_attempts or 1) for row in rows), len(rows))
        tc = case_by_id.get(winner.case_id)
        if tc is None:
            if winner.case_id not in unresolvable_case_ids:
                unresolvable_case_ids.append(winner.case_id)
            preserved_entries.append(winner)
            continue
        slots_to_retry.append(
            RetryInferenceSlot(
                case=tc,
                trial_index=winner.trial_index,
                prior_attempts=prior_attempts,
                trajectory_id=winner.trajectory_id,
            )
        )

    recorded_trials = (
        (run_record.inference.trials_per_case or run_record.inference.samples)
        if run_record.inference is not None
        else None
    )
    max_existing_trial = max((e.trial_index for e in raw_index), default=-1)
    trials_per_case = recorded_trials or (
        max_existing_trial + 1 if max_existing_trial >= 0 else 1
    )

    for tc in test_case_file.test_cases:
        tc_ver = tc.case_version or tc.computed_version()
        for trial_idx in range(trials_per_case):
            slot_key = (tc.eval_case_id, tc_ver, trial_idx)
            if slot_key in seen_slots or (
                tc.case_version is None
                and (tc.eval_case_id, trial_idx) in seen_case_trials
            ):
                continue
            seen_slots.add(slot_key)
            seen_case_trials.add((tc.eval_case_id, trial_idx))
            slots_to_retry.append(
                RetryInferenceSlot(
                    case=tc,
                    trial_index=trial_idx,
                    prior_attempts=0,
                    trajectory_id=ids.trajectory_id(
                        run_record.run_id, tc.eval_case_id, trial_idx
                    ),
                )
            )

    slots_to_retry.sort(key=lambda s: (str(s.case.eval_case_id), s.trial_index))
    return RetryInferencePlan(
        run_id=run_record.run_id,
        run_dir=resolved_dir,
        preserved_entries=tuple(preserved_entries),
        slots_to_retry=tuple(slots_to_retry),
        unresolvable_case_ids=tuple(sorted(unresolvable_case_ids)),
        trials_per_case=trials_per_case,
        test_case_file=test_case_file,
        loaded_from_fallback_uri=loaded_from_fallback_uri,
    )


def retry_bundle_inference(
    *,
    bundle_dir: Path,
    plan: RetryInferencePlan,
    base_url: str,
    app_name: str,
    concurrency: int = 4,
    turn_timeout: float | None = None,
    timeout_retries: int = _DEFAULT_TIMEOUT_RETRIES,
    custom_headers: tuple[str, ...] = (),
    target_revision: int | None = None,
    target_n_retries: int | None = None,
    now: datetime.datetime | None = None,
) -> RetriedRunBundle:
    """Retry missing or `AGENT_ERROR` trial slots of a Run Bundle in place."""
    from google.agent_eval import bundle_io, events, ids, records

    resolved_dir = bundle_dir.resolve()
    bundle = bundle_io.Bundle(resolved_dir)
    if bundle.has_immutable_export():
        raise click.UsageError(
            f"Run Bundle {plan.run_id!r} was published (immutable export recorded "
            f"in {bundle_io.EXPORTS_FILE}) and cannot be retried in place; start "
            "a new `eval run`, or pass `--no-publish` on runs you plan to retry."
        )
    if plan.unresolvable_case_ids:
        missing = ", ".join(plan.unresolvable_case_ids)
        raise click.ClickException(
            f"Cannot retry inference for case(s) {missing}: not found in "
            f"{bundle_io.GRADED_CASES_FILE} or dataset.uri."
        )

    source_run = bundle.run()
    source_replay: ReplayMode = (
        "history"
        if source_run.inference is not None and source_run.inference.replay == "history"
        else "turns"
    )
    source_tf: TrajectoryFormat = (
        "agentdata" if source_run.trajectory_format == "agentdata" else "atif"
    )
    http_base = resolve_agent_endpoints(base_url).http_base
    headers = build_remote_headers(custom_headers, base_url)
    effective_timeout = (
        DEFAULT_TURN_TIMEOUT if turn_timeout is None else float(turn_timeout)
    )
    root_agent_name, static_agents = _fetch_static_agents(
        base_url=http_base, app_name=app_name, headers=headers
    )
    definition_version = ids.definition_version(static_agents) if static_agents else None
    resolved_agent_version = (
        source_run.agent.definition_version if source_run.agent is not None else None
    ) or definition_version

    retry_nonce = uuid.uuid4().hex[:8]
    slot_outcomes: list[tuple[RetryInferenceSlot, _TrialOutcome]] = []
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        future_map = {
            pool.submit(
                _run_single_trial,
                case=slot.case,
                trial_index=slot.trial_index,
                run_id=plan.run_id,
                base_url=http_base,
                app_name=app_name,
                headers=headers,
                root_agent_name=root_agent_name,
                static_agents=static_agents,
                events_lib=events,
                ids_lib=ids,
                records_lib=records,
                agent_version=resolved_agent_version,
                turn_timeout=effective_timeout,
                timeout_retries=timeout_retries,
                trajectory_id=slot.trajectory_id,
                replay=source_replay,
                retry_nonce=retry_nonce,
            ): slot
            for slot in plan.slots_to_retry
        }
        for future in as_completed(future_map):
            slot = future_map[future]
            try:
                outcome = future.result()
            except Exception as exc:
                outcome = _TrialOutcome(
                    case_id=str(slot.case.eval_case_id),
                    case_version=slot.case.case_version,
                    trial_index=slot.trial_index,
                    status=records.INDEX_AGENT_ERROR,
                    error=f"Worker crashed: {type(exc).__name__}: {exc}",
                )
            slot_outcomes.append((slot, outcome))
            if outcome.status == records.INDEX_OK:
                print(
                    f"[retry] {outcome.case_id}[trial={outcome.trial_index}] recovered",
                    flush=True,
                )
            else:
                print(
                    f"[retry] {outcome.case_id}[trial={outcome.trial_index}] "
                    f"FAILED: {outcome.error}",
                    file=sys.stderr,
                    flush=True,
                )

    slot_outcomes.sort(key=lambda item: (item[1].case_id, item[1].trial_index))

    writer = bundle_io.BundleWriter(resolved_dir)
    for preserved in plan.preserved_entries:
        writer.reserve_path_stem(preserved.path)
        writer.reserve_path_stem(preserved.raw_path)

    updated_entries: list[Any] = []
    retried_trajectory_ids: list[str] = []
    recovered_trials = 0
    observed_model: str | None = (
        source_run.inference.model if source_run.inference is not None else None
    )

    for slot, outcome in slot_outcomes:
        retried_trajectory_ids.append(slot.trajectory_id)
        attempts = slot.prior_attempts + max(1, outcome.n_attempts)
        if outcome.status == records.INDEX_OK and outcome.trajectory is not None:
            recovered_trials += 1
            if observed_model is None and outcome.model_name:
                observed_model = outcome.model_name
            stem = writer.file_stem(outcome.case_id, outcome.trial_index)
            if source_tf == "agentdata":
                agentdata_doc = _events_to_agentdata(
                    outcome.raw_events, static_agents=static_agents
                )
                rel_path, traj_version = writer.write_agentdata_trajectory(
                    stem, agentdata_doc
                )
            else:
                rel_path, traj_version = writer.write_trajectory(stem, outcome.trajectory)
            raw_path = writer.write_raw_events(stem, outcome.raw_events)
            updated_entries.append(
                records.IndexEntry(
                    trajectory_id=slot.trajectory_id,
                    run_id=plan.run_id,
                    case_id=outcome.case_id,
                    trial_index=outcome.trial_index,
                    trajectory_version=traj_version,
                    case_version=outcome.case_version,
                    status=records.INDEX_OK,
                    path=rel_path,
                    raw_path=raw_path,
                    n_attempts=attempts,
                    lossy=bool(set(outcome.losses) - {"synthetic_tool_call_ids"}),
                    losses=list(outcome.losses),
                    session_id=outcome.session_id,
                    usage=outcome.usage,
                    duration_seconds=outcome.duration_seconds,
                    retry_seconds=outcome.retry_seconds,
                )
            )
        else:
            raw_path: str | None = None
            if outcome.raw_events:
                stem = writer.file_stem(outcome.case_id, outcome.trial_index)
                raw_path = writer.write_raw_events(stem, outcome.raw_events)
            updated_entries.append(
                records.IndexEntry(
                    trajectory_id=slot.trajectory_id,
                    run_id=plan.run_id,
                    case_id=outcome.case_id,
                    trial_index=outcome.trial_index,
                    case_version=outcome.case_version,
                    status=records.INDEX_AGENT_ERROR,
                    error=outcome.error or "Unknown inference error",
                    raw_path=raw_path,
                    n_attempts=attempts,
                    session_id=outcome.session_id,
                    usage=outcome.usage,
                    duration_seconds=outcome.duration_seconds,
                    retry_seconds=outcome.retry_seconds,
                )
            )

    all_entries = sorted(
        [*plan.preserved_entries, *updated_entries],
        key=lambda e: (e.case_id, e.trial_index),
    )
    writer.write_index(all_entries)
    if (
        plan.loaded_from_fallback_uri
        and not (resolved_dir / bundle_io.GRADED_CASES_FILE).is_file()
    ):
        writer.write_test_cases(plan.test_case_file)

    ended = now or datetime.datetime.now(datetime.UTC)
    ended_iso = records.format_time(ended)
    total_trials = len(all_entries)
    ok_trials = sum(
        entry.status == records.INDEX_OK and entry.path is not None
        for entry in all_entries
    )
    agent_errors = sum(entry.status == records.INDEX_AGENT_ERROR for entry in all_entries)
    infra_excluded = sum(
        entry.status == records.INDEX_INFRA_EXCLUDED for entry in all_entries
    )
    denom = total_trials - infra_excluded
    error_rate = (agent_errors / denom) if denom > 0 else None

    existing_counts = source_run.counts
    updated_counts = records.Counts(
        scheduled=total_trials,
        trajectories=ok_trials,
        agent_errors=agent_errors,
        infra_excluded=infra_excluded,
        graded=existing_counts.graded if existing_counts is not None else 0,
        judge_errors=existing_counts.judge_errors if existing_counts is not None else 0,
    )
    from google.agents.cli._project import find_project_root

    configured_model_existing = (
        source_run.inference.configured_model
        if source_run.inference is not None
        else None
    )
    resolved_model, retry_runtime_config = _resolve_runtime_agent_metadata(
        static_agents=static_agents,
        base_url=http_base,
        app_name=app_name,
        headers=headers,
        agent_source_dir=find_project_root(resolved_dir),
    )
    configured_model = configured_model_existing or resolved_model
    updated_inference = (
        source_run.inference.model_copy(
            update={
                "model": source_run.inference.model or observed_model,
                "configured_model": configured_model,
                "trials_per_case": (
                    source_run.inference.trials_per_case or plan.trials_per_case
                ),
            }
        )
        if source_run.inference is not None
        else records.InferenceInfo(
            model=observed_model,
            configured_model=configured_model,
            trials_per_case=plan.trials_per_case,
            replay="turns",
        )
    )
    retry_agent_config = (
        source_run.agent.config if source_run.agent is not None else None
    ) or build_agent_config_from_agents(static_agents, retry_runtime_config)
    updated_agent = (
        source_run.agent.model_copy(
            update={
                "definition_version": (
                    source_run.agent.definition_version or definition_version
                ),
                "config": retry_agent_config,
            }
        )
        if source_run.agent is not None
        else None
    )

    updated_run = source_run.model_copy(
        update={
            "revision": (
                target_revision
                if target_revision is not None
                else (source_run.revision or 1) + 1
            ),
            "n_retries": (
                target_n_retries
                if target_n_retries is not None
                else (source_run.n_retries or 0) + 1
            ),
            "state": "SUCCEEDED" if ok_trials > 0 or total_trials == 0 else "FAILED",
            "error": (
                f"All {total_trials} trial(s) ended in AGENT_ERROR."
                if ok_trials == 0 and total_trials > 0
                else None
            ),
            "end_time": ended_iso,
            "updated_at": ended_iso,
            "inference": updated_inference,
            "agent": updated_agent,
            "counts": updated_counts,
            "error_rate": error_rate,
        }
    )
    writer.write_run(updated_run)
    return RetriedRunBundle(
        run_id=plan.run_id,
        run_dir=resolved_dir,
        retried_slots=len(plan.slots_to_retry),
        recovered_trials=recovered_trials,
        remaining_agent_errors=agent_errors,
        ok_trials=ok_trials,
        total_trials=total_trials,
        retried_trajectory_ids=tuple(retried_trajectory_ids),
        root_agent_name=root_agent_name,
    )
