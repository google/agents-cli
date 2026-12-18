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

"""Append-only human trajectory `Label` writer (`artifacts/labels/human/<reviewer>.jsonl`).

Writes structured `Annotation` rows (`producer.type: "HUMAN"`) outside
immutable Run Bundles without mutating `runs/<run_id>/scores.jsonl` or
`run.json`.
"""

from __future__ import annotations

import datetime
import errno
import getpass
import json
import math
import os
import re
import stat
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import click

from google.agents.cli._json_output import CommandError
from google.agents.cli._project import ProjectConfig, has_manifest, read_project_config
from google.agents.cli._runner import run_resolved
from google.agents.cli._text import CONTROL_CHARS as _CONTROL_CHARS_INLINE
from google.agents.cli._tools import ToolNotExecutableError, ToolNotFoundError
from google.agents.cli.eval import _paths
from google.agents.cli.eval._agentdata_atif import case_to_atif
from google.agents.cli.eval._annotations_gcs import (
    EVAL_LABELS_LIST_SCHEMA,
    LabelSyncResult,
    find_remote_human_label,
    list_run_labels,
    sync_human_label_file_to_catalog,
    sync_pending_human_label_files,
    validate_label_row,
)
from google.agents.cli.eval._datasets import resolve_local_eval_repo
from google.agents.cli.eval._publish import publish_enabled, resolve_eval_home
from google.agents.cli.hub.local_store import is_team_host

if TYPE_CHECKING:
    from google.agents.cli._gcp_client import GcpClient
    from google.agents.cli.hub.records import CatalogStore

EVAL_ANNOTATE_SCHEMA = "eval-annotate/v1"

VALID_VERDICTS: tuple[str, ...] = (
    "POSITIVE",
    "NEGATIVE",
    "INFORMATIONAL",
    "NEEDS_REVIEW",
)
VALID_ROLES: tuple[str, ...] = ("ANNOTATOR", "ADJUDICATOR")
DEFAULT_LABEL_KEY = "label/review"

_SCORING_PRODUCERS: frozenset[str] = frozenset(
    {"EVALUATOR_MODEL", "DETERMINISTIC_RULE", "BENCHMARK_ORACLE"}
)
_KEY_PREFIXES: tuple[str, ...] = ("metric/", "label/", "expected/")
_METRIC_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")
_KEY_SUFFIX_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,127}\Z")
_RUN_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")
# Multiline free-text control characters: mirrors `_text.FREE_TEXT_CONTROL_CHARS`
# (blocking C0, DEL, C1, Unicode line separators, lone surrogates, bidi overrides,
# zero-width non-joiner/joiner-unsafe controls, BOM) while keeping \t, \n, \r.
_CONTROL_CHARS_MULTILINE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff"
    r"\u200b\u2060\u202a-\u202e\u2066-\u2069\ufeff]"
)
_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

MAX_TRAJECTORY_BYTES = 16 * 1024 * 1024
MAX_REASON_LENGTH = 8192
MAX_TAG_LENGTH = 128

_NO_LOCAL_REPO = (
    "Could not locate local agent repository for eval labels. "
    "Run inside an agent project or pass -C."
)


@dataclass(frozen=True)
class TrialEntry:
    """Resolved trial row from `runs/<run_id>/trajectories/index.jsonl`."""

    run_id: str
    case_id: str
    trial_index: int
    trajectory_id: str
    trajectory_version: str | None
    status: str
    atif_rel_path: str | None
    raw_rel_path: str | None
    error: str | None = None


@dataclass(frozen=True)
class RunContext:
    """Validated local Run Bundle context for `eval annotate`."""

    repo_root: Path
    run_dir: Path
    run_id: str
    trials: tuple[TrialEntry, ...]
    scores_by_trajectory: Mapping[str, tuple[dict[str, Any], ...]]
    agent_name: str | None = None
    config: ProjectConfig = field(default_factory=ProjectConfig)


@dataclass(frozen=True)
class TrialPreview:
    """Read-only summary of a trial for interactive terminal review."""

    prompt: str
    response: str
    tool_calls: tuple[str, ...]
    automated_scores: tuple[dict[str, Any], ...]


def generate_ulid(timestamp_ms: int | None = None) -> str:
    """Generate a 26-character Crockford Base32 ULID using only the standard library."""
    ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    if ts < 0 or ts >= (1 << 48):
        raise ValueError("ULID timestamp_ms must fit in 48 unsigned bits.")
    rand_int = int.from_bytes(os.urandom(10), "big")
    value = (ts << 80) | rand_int
    chars = [""] * 26
    for idx in range(25, -1, -1):
        chars[idx] = _ULID_ALPHABET[value & 0x1F]
        value >>= 5
    return "".join(chars)


def _now_iso() -> str:
    return (
        datetime.datetime.now(datetime.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _ensure_no_symlink_chain(
    root: Path, parts: Sequence[str], *, create: bool = False
) -> Path:
    """Walk `root / parts...` refusing symlinks and path escapes at every segment."""
    root_resolved = root.resolve()
    current = root
    for part in parts:
        if part in ("", ".", "..") or "/" in part or "\\" in part:
            raise CommandError("invalid_path", f"Invalid path component: {part!r}")
        current = current / part
        if current.is_symlink():
            raise CommandError(
                "invalid_path", f"Refusing to traverse symlink directory: {current}"
            )
        if not current.exists():
            if create:
                current.mkdir(mode=0o755, exist_ok=True)
            else:
                return current
        if current.is_symlink():
            raise CommandError(
                "invalid_path", f"Refusing to traverse symlink directory: {current}"
            )
        if not current.is_dir():
            raise CommandError("invalid_path", f"Expected directory at {current}.")
        resolved = current.resolve()
        if not resolved.is_relative_to(root_resolved):
            raise CommandError(
                "invalid_path", f"Path {current} escapes repository root {root}."
            )
    return current


def _safe_read_bytes(
    base_dir: Path, rel_path: str, *, max_bytes: int, label: str
) -> bytes:
    """Read a regular non-symlink file strictly contained inside `base_dir`."""
    if not rel_path or Path(rel_path).is_absolute():
        raise CommandError("invalid_path", f"Invalid {label} path: {rel_path!r}")
    parts = Path(rel_path).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise CommandError("invalid_path", f"Path {rel_path!r} escapes {base_dir}.")
    base_resolved = base_dir.resolve()
    cur = base_dir
    for seg in parts[:-1]:
        cur = cur / seg
        if cur.is_symlink():
            raise CommandError(
                "invalid_path", f"Refusing to follow symlink for {label}: {cur}"
            )
    target = cur / parts[-1]
    if target.is_symlink():
        raise CommandError(
            "invalid_path", f"Refusing to read symlink for {label}: {target}"
        )
    if not target.exists():
        raise CommandError("not_found", f"Missing {label} file: {target}")
    resolved = target.resolve()
    if not resolved.is_relative_to(base_resolved):
        raise CommandError(
            "invalid_path", f"Path {target} escapes run directory {base_dir}."
        )
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), open_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CommandError(
                "invalid_path", f"Refusing to read symlink for {label}: {target}"
            ) from exc
        if exc.errno == errno.ENOENT:
            raise CommandError("not_found", f"Missing {label} file: {target}") from exc
        raise CommandError("failed", f"Could not open {label} ({exc}).") from exc
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise CommandError(
                    "not_found", f"Expected regular file for {label}: {target}"
                )
            if st.st_size > max_bytes:
                raise CommandError(
                    "bad_param",
                    f"{label} exceeds maximum supported size ({max_bytes} bytes).",
                )
            data = fh.read(max_bytes + 1)
    except CommandError:
        raise
    except OSError as exc:
        raise CommandError("failed", f"Could not read {label} ({exc}).") from exc
    if len(data) > max_bytes:
        raise CommandError(
            "bad_param", f"{label} exceeds maximum supported size ({max_bytes} bytes)."
        )
    return data


def _resolve_relative_run_dir(base_dir: Path, rel_candidate: Path, raw_ref: str) -> Path:
    """Resolve a relative run bundle path under `base_dir` refusing `..` and symlinks."""
    if any(p == ".." for p in rel_candidate.parts):
        raise CommandError(
            "invalid_path", f"Run bundle path '{raw_ref}' escapes {base_dir}."
        )
    parts = [p for p in rel_candidate.parts if p not in ("", ".")]
    base_resolved = base_dir.resolve()
    cur = base_dir
    for seg in parts:
        cur = cur / seg
        if cur.is_symlink():
            raise CommandError(
                "invalid_path",
                f"Refusing to traverse symlink in run bundle path: {cur}",
            )
        if not cur.exists():
            raise CommandError("not_found", f"Run bundle '{raw_ref}' was not found.")
        if not cur.is_dir():
            raise CommandError("not_found", f"Run bundle '{raw_ref}' was not found.")
    if not cur.is_dir():
        raise CommandError("not_found", f"Run bundle '{raw_ref}' was not found.")
    resolved = cur.resolve()
    if not resolved.is_relative_to(base_resolved):
        raise CommandError(
            "invalid_path", f"Run bundle path '{raw_ref}' escapes {base_dir}."
        )
    return resolved


def _resolve_run_and_repo(
    run_ref: str,
    *,
    repo_path: Path | None = None,
    agent: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Resolve `(repo_root, run_dir)` for a run ID or explicit run bundle path."""
    cleaned = run_ref.strip()
    if not cleaned or _CONTROL_CHARS_INLINE.search(cleaned):
        raise CommandError("bad_param", "RUN must be a non-empty run ID or bundle path.")

    explicit_candidate = Path(cleaned)
    base_for_relative = repo_path if repo_path is not None else (cwd or Path.cwd())
    is_relative_dir_candidate = (
        not explicit_candidate.is_absolute()
        and not any(p == ".." for p in explicit_candidate.parts)
        and (base_for_relative / explicit_candidate).is_dir()
    )
    if (
        explicit_candidate.is_absolute()
        or "/" in cleaned
        or "\\" in cleaned
        or is_relative_dir_candidate
    ):
        if explicit_candidate.is_absolute():
            run_dir = explicit_candidate
            if run_dir.is_symlink():
                raise CommandError(
                    "invalid_path", f"Refusing to access symlink run bundle: {run_dir}"
                )
            if (
                run_dir.parent.name == _paths.RUNS_SUBDIR
                and run_dir.parent.parent.name == _paths.ARTIFACTS_DIR
                and (run_dir.parent.is_symlink() or run_dir.parent.parent.is_symlink())
            ):
                raise CommandError(
                    "invalid_path",
                    f"Refusing to traverse symlink in run bundle path: {run_dir}",
                )
            if not run_dir.is_dir():
                raise CommandError("not_found", f"Run bundle '{cleaned}' was not found.")
            run_dir_resolved = run_dir.resolve()
        else:
            run_dir_resolved = _resolve_relative_run_dir(
                base_for_relative, explicit_candidate, cleaned
            )
        if repo_path is not None or agent is not None:
            notes: list[str] = []
            repo_root, _, _ = resolve_local_eval_repo(
                agent=agent,
                repo_path=repo_path,
                cwd=cwd,
                user_config_dir=user_config_dir,
                notes=notes,
            )
            if repo_root is None:
                raise CommandError("not_found", _NO_LOCAL_REPO)
            if (
                repo_path is not None
                and not explicit_candidate.is_absolute()
                and not run_dir_resolved.is_relative_to(repo_root.resolve())
            ):
                raise CommandError(
                    "invalid_path",
                    f"Run bundle path '{cleaned}' escapes repository root {repo_root}.",
                )
            return repo_root, run_dir_resolved
        if (
            run_dir_resolved.parent.name == _paths.RUNS_SUBDIR
            and run_dir_resolved.parent.parent.name == _paths.ARTIFACTS_DIR
        ):
            return run_dir_resolved.parent.parent.parent, run_dir_resolved
        notes = []
        repo_root, _, _ = resolve_local_eval_repo(
            agent=agent,
            repo_path=repo_path,
            cwd=cwd,
            user_config_dir=user_config_dir,
            notes=notes,
        )
        if repo_root is None:
            raise CommandError("not_found", _NO_LOCAL_REPO)
        return repo_root, run_dir_resolved

    if not _RUN_ID_RE.fullmatch(cleaned):
        raise CommandError(
            "bad_param",
            f"Invalid run ID '{cleaned}'. Pass a valid run ID or run bundle directory.",
        )

    notes = []
    repo_root, _, _ = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if repo_root is None:
        raise CommandError("not_found", _NO_LOCAL_REPO)

    runs_dir = _ensure_no_symlink_chain(
        repo_root, (_paths.ARTIFACTS_DIR, _paths.RUNS_SUBDIR), create=False
    )
    if not runs_dir.is_dir():
        raise CommandError("not_found", f"Run '{cleaned}' was not found in {repo_root}.")
    run_dir = runs_dir / cleaned
    if run_dir.is_symlink():
        raise CommandError(
            "invalid_path", f"Refusing to access symlink run bundle: {run_dir}"
        )
    if not run_dir.is_dir():
        raise CommandError(
            "not_found",
            f"Run '{cleaned}' was not found under {runs_dir}.",
        )
    resolved = run_dir.resolve()
    if resolved.parent != runs_dir.resolve():
        raise CommandError("invalid_path", f"Run path {run_dir} escapes {runs_dir}.")
    return repo_root, resolved


def _trial_index_of(row: Mapping[str, Any]) -> int:
    raw = row.get("trial_index")
    if raw is None:
        raw = row.get("sample_index")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


def _parse_index_jsonl(run_dir: Path, run_id: str) -> tuple[TrialEntry, ...]:
    from google.agent_eval import bundle_io as eval_bundle_io

    raw_bytes = _safe_read_bytes(
        run_dir,
        "trajectories/index.jsonl",
        max_bytes=MAX_TRAJECTORY_BYTES,
        label="trajectories/index.jsonl",
    )
    try:
        index_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CommandError(
            "bad_param",
            f"Invalid UTF-8 in trajectories/index.jsonl: {exc}",
        ) from exc
    raw_rows: list[Mapping[str, Any]] = []
    for lineno, line in enumerate(index_text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except ValueError as exc:
            raise CommandError(
                "bad_param",
                f"Invalid JSON in trajectories/index.jsonl line {lineno}: {exc}",
            ) from exc
        if not isinstance(row, Mapping):
            continue
        raw_case = row.get("case_id") or row.get("eval_case_id")
        if not isinstance(raw_case, str) or not raw_case.strip():
            continue
        raw_rows.append(row)

    entries: list[TrialEntry] = []
    for row in eval_bundle_io.resolve_index_entries(raw_rows):
        raw_case = row.get("case_id") or row.get("eval_case_id")
        assert isinstance(raw_case, str)
        case_id = raw_case.strip()
        trial_index = _trial_index_of(row)
        raw_traj_id = row.get("trajectory_id")
        trajectory_id = (
            raw_traj_id.strip()
            if isinstance(raw_traj_id, str) and raw_traj_id.strip()
            else f"eval:{run_id}:{case_id}:{trial_index}"
        )
        raw_ver = row.get("trajectory_version")
        trajectory_version = (
            raw_ver.strip() if isinstance(raw_ver, str) and raw_ver.strip() else None
        )
        raw_status = row.get("status")
        status = (
            raw_status.strip().upper()
            if isinstance(raw_status, str) and raw_status.strip()
            else "OK"
        )
        raw_path = row.get("path") or row.get("trajectory_path")
        atif_rel_path = (
            raw_path.strip() if isinstance(raw_path, str) and raw_path.strip() else None
        )
        raw_raw_path = row.get("raw_path")
        raw_rel_path = (
            raw_raw_path.strip()
            if isinstance(raw_raw_path, str) and raw_raw_path.strip()
            else None
        )
        raw_err = row.get("error")
        err_text = (
            raw_err.strip() if isinstance(raw_err, str) and raw_err.strip() else None
        )
        entries.append(
            TrialEntry(
                run_id=run_id,
                case_id=case_id,
                trial_index=trial_index,
                trajectory_id=trajectory_id,
                trajectory_version=trajectory_version,
                status=status,
                atif_rel_path=atif_rel_path,
                raw_rel_path=raw_rel_path,
                error=err_text,
            )
        )
    return tuple(entries)


def _read_scores_by_trajectory(run_dir: Path) -> dict[str, tuple[dict[str, Any], ...]]:
    scores_path = run_dir / "scores.jsonl"
    if not os.path.lexists(scores_path):
        return {}
    if scores_path.is_symlink() or not scores_path.is_file():
        return {}
    try:
        raw_bytes = _safe_read_bytes(
            run_dir,
            "scores.jsonl",
            max_bytes=MAX_TRAJECTORY_BYTES,
            label="scores.jsonl",
        )
    except CommandError:
        return {}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(row, Mapping):
            continue
        producer = row.get("producer")
        ptype = (
            str(producer.get("type", "")).upper() if isinstance(producer, Mapping) else ""
        )
        if ptype not in _SCORING_PRODUCERS:
            continue
        traj_id = row.get("trajectory_id")
        if isinstance(traj_id, str) and traj_id.strip():
            grouped.setdefault(traj_id.strip(), []).append(dict(row))
    return {k: tuple(v) for k, v in grouped.items()}


def load_local_run_context(
    run_ref: str,
    *,
    repo_path: Path | None = None,
    agent: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> RunContext:
    """Load and validate a local Run Bundle for annotation."""
    repo_root, run_dir = _resolve_run_and_repo(
        run_ref,
        repo_path=repo_path,
        agent=agent,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    run_bytes = _safe_read_bytes(
        run_dir, "run.json", max_bytes=MAX_TRAJECTORY_BYTES, label="run.json"
    )
    try:
        run_doc = json.loads(run_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CommandError(
            "bad_param", f"Run manifest {run_dir / 'run.json'} is invalid JSON: {exc}"
        ) from exc
    if not isinstance(run_doc, Mapping):
        raise CommandError(
            "bad_param", f"Expected JSON object in {run_dir / 'run.json'}."
        )
    raw_run_id = run_doc.get("run_id")
    run_id = (
        raw_run_id.strip()
        if isinstance(raw_run_id, str) and raw_run_id.strip()
        else run_dir.name
    )
    cfg = (
        read_project_config(str(repo_root))
        if has_manifest(repo_root)
        else ProjectConfig()
    )
    raw_agent = run_doc.get("agent")
    bundle_agent = (
        raw_agent.get("name").strip()
        if isinstance(raw_agent, Mapping)
        and isinstance(raw_agent.get("name"), str)
        and raw_agent.get("name").strip()
        else None
    )
    resolved_agent = (
        (agent.strip() if isinstance(agent, str) and agent.strip() else None)
        or bundle_agent
        or (cfg.project_name.strip() if cfg.project_name else None)
        or repo_root.name
    )
    trials = _parse_index_jsonl(run_dir, run_id)
    if not trials:
        raise CommandError(
            "not_found",
            f"Run '{run_id}' has no trials recorded in trajectories/index.jsonl.",
        )
    scores_by_traj = _read_scores_by_trajectory(run_dir)
    return RunContext(
        repo_root=repo_root,
        run_dir=run_dir,
        run_id=run_id,
        trials=trials,
        scores_by_trajectory=scores_by_traj,
        agent_name=resolved_agent,
        config=cfg,
    )


def resolve_run_for_list(
    run_ref: str,
    *,
    repo_path: Path | None = None,
    agent: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    notes: list[str] | None = None,
) -> tuple[str, Path | None, str | None, ProjectConfig, tuple[str, ...] | None]:
    """Resolve `(run_id, repo_root, agent_name, config, trajectory_ids)` for `eval labels list`.

    Supports both local Run Bundles (including explicit paths and `kind: "grade"`
    bundles with preserved source `trajectory_id`s) and remote-only runs stored
    only in GCS without requiring a local bundle or repo on disk.
    """
    cleaned = run_ref.strip()
    if not cleaned or _CONTROL_CHARS_INLINE.search(cleaned):
        raise CommandError("bad_param", "RUN must be a non-empty run ID or bundle path.")

    explicit_candidate = Path(cleaned)
    looks_like_path = (
        explicit_candidate.is_absolute()
        or "/" in cleaned
        or "\\" in cleaned
        or cleaned in (".", "..")
    )
    if looks_like_path:
        ctx = load_local_run_context(
            cleaned,
            repo_path=repo_path,
            agent=agent,
            cwd=cwd,
            user_config_dir=user_config_dir,
        )
        return (
            ctx.run_id,
            ctx.repo_root,
            ctx.agent_name,
            ctx.config,
            tuple(t.trajectory_id for t in ctx.trials),
        )

    if not _RUN_ID_RE.fullmatch(cleaned):
        raise CommandError(
            "bad_param",
            f"Invalid run ID '{cleaned}'. Pass a valid run ID or run bundle directory.",
        )

    out_notes = notes if notes is not None else []
    repo_root, resolved_agent, cfg = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=out_notes,
    )
    if repo_root is not None:
        try:
            ctx = load_local_run_context(
                cleaned,
                repo_path=repo_root,
                agent=agent,
                cwd=cwd,
                user_config_dir=user_config_dir,
            )
            return (
                ctx.run_id,
                ctx.repo_root,
                ctx.agent_name,
                ctx.config,
                tuple(t.trajectory_id for t in ctx.trials),
            )
        except CommandError as exc:
            if exc.code != "not_found":
                raise
    eff_agent = (
        (agent.strip() if isinstance(agent, str) and agent.strip() else None)
        or resolved_agent
        or (cfg.project_name.strip() if cfg.project_name else None)
        or (repo_root.name if repo_root is not None else None)
    )
    return cleaned, repo_root, eff_agent, cfg, None


def resolve_trial(
    ctx: RunContext, *, case_id: str, trial_index: int | None = None
) -> TrialEntry:
    """Resolve one trial in `ctx` by `case_id` and optional `trial_index`."""
    clean_case = case_id.strip()
    if not clean_case:
        raise CommandError("bad_param", "--case must not be empty.")
    matches = [t for t in ctx.trials if t.case_id == clean_case]
    if not matches:
        raise CommandError(
            "not_found", f"Case '{clean_case}' was not found in run '{ctx.run_id}'."
        )
    if trial_index is None:
        if len(matches) == 1:
            return matches[0]
        indices = ", ".join(str(t.trial_index) for t in matches)
        raise CommandError(
            "bad_param",
            f"Case '{clean_case}' has {len(matches)} trials ({indices}); "
            "pass --trial to select one.",
        )
    if trial_index < 0:
        raise CommandError("bad_param", "--trial must be a non-negative integer.")
    for t in matches:
        if t.trial_index == trial_index:
            return t
    raise CommandError(
        "not_found",
        f"Trial {trial_index} for case '{clean_case}' was not found in run '{ctx.run_id}'.",
    )


def _load_atif_document(ctx: RunContext, trial: TrialEntry) -> dict[str, Any] | None:
    if not trial.atif_rel_path:
        return None
    raw = _safe_read_bytes(
        ctx.run_dir,
        trial.atif_rel_path,
        max_bytes=MAX_TRAJECTORY_BYTES,
        label=trial.atif_rel_path,
    )
    try:
        from google.agents.cli.deployments._atif2_ndjson import parse_trajectory_bytes

        doc, _ = parse_trajectory_bytes(raw, source_label=trial.atif_rel_path)
    except ValueError as exc:
        raise CommandError(
            "bad_param", f"ATIF trajectory '{trial.atif_rel_path}' is invalid JSON: {exc}"
        ) from exc
    if not isinstance(doc, Mapping):
        raise CommandError(
            "bad_param", f"Expected JSON object in '{trial.atif_rel_path}'."
        )
    is_agentdata = trial.atif_rel_path.endswith(".agentdata.json") or (
        "turns" in doc and "schema_version" not in doc
    )
    if is_agentdata:
        return case_to_atif({"agent_data": doc}, session_id=trial.trajectory_id)
    return dict(doc)


def _select_atif_trajectory(
    atif_doc: Mapping[str, Any], child_trajectory_id: str | None
) -> Mapping[str, Any]:
    """Select the root trajectory or named child trajectory from an ATIF 1.x or 2.0 doc."""
    trajectories = atif_doc.get("trajectories")
    if isinstance(trajectories, list):
        traj_maps = [t for t in trajectories if isinstance(t, Mapping)]
        if child_trajectory_id is not None:
            root = next(
                (t for t in traj_maps if t.get("trajectory_depth") == 0),
                traj_maps[0] if traj_maps else None,
            )
            for t in traj_maps:
                if t.get("trajectory_id") == child_trajectory_id:
                    if t is root or t.get("trajectory_depth") == 0:
                        raise CommandError(
                            "bad_param",
                            f"'{child_trajectory_id}' is the root trajectory, "
                            "not a child trajectory.",
                        )
                    return t
            raise CommandError(
                "not_found",
                f"Child trajectory '{child_trajectory_id}' was not found in ATIF bundle.",
            )
        for t in traj_maps:
            if t.get("trajectory_depth") == 0:
                return t
        if traj_maps:
            return traj_maps[0]
        raise CommandError("not_found", "ATIF bundle contains no trajectories.")
    if child_trajectory_id is not None:
        raise CommandError(
            "not_found",
            f"Child trajectory '{child_trajectory_id}' was not found (trajectory is not an ATIF 2.0 bundle).",
        )
    return atif_doc


def _step_ids_and_actions(
    trajectory: Mapping[str, Any],
) -> tuple[dict[int, Mapping[str, Any]], dict[str, int]]:
    """Return `(steps_by_number, action_id -> step_number)` for an ATIF 1.x or 2.0 trajectory."""
    raw_steps = trajectory.get("steps")
    steps_by_num: dict[int, Mapping[str, Any]] = {}
    action_to_step: dict[str, int] = {}
    if not isinstance(raw_steps, list):
        return steps_by_num, action_to_step
    for ordinal, raw_step in enumerate(raw_steps, 1):
        if not isinstance(raw_step, Mapping):
            continue
        step = cast(Mapping[str, Any], raw_step)
        raw_id = step.get("step_id")
        step_num = (
            raw_id
            if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id >= 1
            else ordinal
        )
        steps_by_num[step_num] = step
        # ATIF 1.x: step["tool_calls"][]["tool_call_id" | "id"]
        tool_calls = step.get("tool_calls")
        if isinstance(tool_calls, list):
            for raw_tc in tool_calls:
                if not isinstance(raw_tc, Mapping):
                    continue
                tc = cast(Mapping[str, Any], raw_tc)
                aid = tc.get("tool_call_id") or tc.get("id")
                if isinstance(aid, str) and aid.strip():
                    action_to_step[aid.strip()] = step_num
        # ATIF 2.0: step["actions"][]["action_id"] and content blocks with type == "action"
        actions = step.get("actions")
        if isinstance(actions, list):
            for raw_act in actions:
                if not isinstance(raw_act, Mapping):
                    continue
                act = cast(Mapping[str, Any], raw_act)
                aid = act.get("action_id") or act.get("id")
                if isinstance(aid, str) and aid.strip():
                    action_to_step[aid.strip()] = step_num
        content = step.get("content")
        if isinstance(content, list):
            for raw_block in content:
                if not isinstance(raw_block, Mapping):
                    continue
                block = cast(Mapping[str, Any], raw_block)
                if block.get("type") in ("action", "tool_use", "tool_call"):
                    aid = (
                        block.get("action_id")
                        or block.get("tool_call_id")
                        or block.get("id")
                    )
                    if isinstance(aid, str) and aid.strip():
                        action_to_step.setdefault(aid.strip(), step_num)
    return steps_by_num, action_to_step


def _validate_trajectory_anchors(
    ctx: RunContext,
    trial: TrialEntry,
    *,
    step_number: int | None,
    step_number_end: int | None,
    action_id: str | None,
    child_trajectory_id: str | None,
) -> None:
    if step_number is not None and step_number < 1:
        raise CommandError("bad_param", "--step must be a 1-based positive integer.")
    if step_number_end is not None:
        if step_number is None:
            raise CommandError("bad_param", "--step-end requires --step to be specified.")
        if step_number_end < step_number:
            raise CommandError(
                "bad_param", "--step-end must be greater than or equal to --step."
            )
    if (
        step_number is None
        and step_number_end is None
        and action_id is None
        and child_trajectory_id is None
    ):
        return

    atif_doc = _load_atif_document(ctx, trial)
    if atif_doc is None:
        raise CommandError(
            "not_found",
            f"Trial '{trial.trajectory_id}' has no ATIF trajectory file; "
            "cannot validate --step, --action, or --child-trajectory.",
        )
    trajectory = _select_atif_trajectory(atif_doc, child_trajectory_id)
    steps_by_num, action_to_step = _step_ids_and_actions(trajectory)

    if step_number is not None and step_number not in steps_by_num:
        raise CommandError(
            "not_found",
            f"Step {step_number} was not found in trajectory '{trial.trajectory_id}' "
            f"(available steps: {sorted(steps_by_num)}).",
        )
    if step_number_end is not None and step_number_end not in steps_by_num:
        raise CommandError(
            "not_found",
            f"End step {step_number_end} was not found in trajectory '{trial.trajectory_id}' "
            f"(available steps: {sorted(steps_by_num)}).",
        )
    if action_id is not None:
        clean_action = action_id.strip()
        if not clean_action or _CONTROL_CHARS_INLINE.search(clean_action):
            raise CommandError("bad_param", "--action must be a non-empty identifier.")
        if clean_action not in action_to_step:
            raise CommandError(
                "not_found",
                f"Action '{clean_action}' was not found in trajectory '{trial.trajectory_id}'.",
            )
        if step_number is not None:
            end = step_number_end if step_number_end is not None else step_number
            act_step = action_to_step[clean_action]
            if not (step_number <= act_step <= end):
                raise CommandError(
                    "bad_param",
                    f"Action '{clean_action}' belongs to step {act_step}, outside "
                    f"requested step range {step_number}..{end}.",
                )


def _step_text(step: Mapping[str, Any]) -> str:
    msg = step.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg.strip()
    content = step.get("content")
    if isinstance(content, list):
        parts = [
            b["text"].strip()
            for b in content
            if isinstance(b, Mapping)
            and b.get("type") == "text"
            and isinstance(b.get("text"), str)
            and b["text"].strip()
        ]
        if parts:
            return "\n".join(parts)
    return ""


def _is_synthetic_observation_action(act: Mapping[str, Any]) -> bool:
    if act.get("type") == "internal" and act.get("name") == "observation":
        return True
    exts = act.get("extensions")
    if isinstance(exts, Mapping):
        for ns in ("com.google.agent-eval", "com.harborframework.v1"):
            ext = exts.get(ns)
            if isinstance(ext, Mapping) and ext.get("synthetic_observation") is True:
                return True
    return False


def _step_tool_summaries(step: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    seen_action_ids: set[str] = set()
    tool_calls = step.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if not isinstance(tc, Mapping):
                continue
            fn = tc.get("function_name") or tc.get("name") or "tool"
            aid = tc.get("tool_call_id") or tc.get("id")
            if isinstance(aid, str) and aid:
                seen_action_ids.add(aid)
            suffix = f" ({aid})" if isinstance(aid, str) and aid else ""
            out.append(f"{fn}{suffix}")
    actions = step.get("actions")
    has_actions = isinstance(actions, list)
    if has_actions:
        for act in actions:
            if not isinstance(act, Mapping):
                continue
            aid = act.get("action_id") or act.get("id")
            if isinstance(aid, str) and aid:
                seen_action_ids.add(aid)
            if _is_synthetic_observation_action(act):
                continue
            fn = act.get("name") or act.get("type") or "action"
            suffix = f" ({aid})" if isinstance(aid, str) and aid else ""
            entry = f"{fn}{suffix}"
            if entry not in out:
                out.append(entry)
    content = step.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, Mapping):
                continue
            btype = block.get("type")
            if btype not in ("action", "tool_call"):
                continue
            aid = block.get("action_id") or block.get("tool_call_id") or block.get("id")
            if btype == "action" and (
                has_actions or (isinstance(aid, str) and aid in seen_action_ids)
            ):
                # In ATIF v2.0, `content[{type: "action", action_id}]` is a positional
                # marker referencing `step.actions[]`, not a separate tool call.
                continue
            fn = block.get("name") or block.get("function_name") or btype or "action"
            suffix = f" ({aid})" if isinstance(aid, str) and aid else ""
            entry = f"{fn}{suffix}"
            if entry not in out:
                out.append(entry)
    return out


def extract_trial_preview(ctx: RunContext, trial: TrialEntry) -> TrialPreview:
    """Extract a readable summary of one trial for interactive review."""
    prompt = ""
    response = ""
    tool_calls: list[str] = []
    try:
        atif_doc = _load_atif_document(ctx, trial)
    except CommandError:
        atif_doc = None
    if atif_doc is not None:
        try:
            traj = _select_atif_trajectory(atif_doc, None)
        except CommandError:
            traj = atif_doc
        raw_steps = traj.get("steps")
        if isinstance(raw_steps, list):
            for step in raw_steps:
                if not isinstance(step, Mapping):
                    continue
                source = str(step.get("source", "")).lower()
                text = _step_text(step)
                if source == "user" and not prompt and text:
                    prompt = text
                elif source == "agent":
                    if text:
                        response = text
                    tool_calls.extend(_step_tool_summaries(step))
    if not response and trial.error:
        response = f"[{trial.status}] {trial.error}"
    return TrialPreview(
        prompt=prompt,
        response=response,
        tool_calls=tuple(tool_calls),
        automated_scores=ctx.scores_by_trajectory.get(trial.trajectory_id, ()),
    )


def resolve_label_key(*, metric: str | None, key: str | None) -> str:
    """Validate and normalize the `Annotation.key` field (`metric/`, `label/`, `expected/`)."""
    if metric is not None and key is not None:
        raise CommandError("bad_param", "Pass either --metric or --key, not both.")
    if metric is not None:
        cleaned = metric.strip()
        if cleaned.startswith("metric/"):
            cleaned = cleaned[len("metric/") :]
        if not _METRIC_NAME_RE.fullmatch(cleaned):
            raise CommandError(
                "bad_param",
                f"Invalid --metric name '{metric}'. Use letters, digits, '.', '_', or '-'.",
            )
        return f"metric/{cleaned}"
    if key is not None:
        cleaned = key.strip()
        if not any(cleaned.startswith(prefix) for prefix in _KEY_PREFIXES):
            prefixes = ", ".join(_KEY_PREFIXES)
            raise CommandError(
                "bad_param",
                f"Invalid --key '{key}'. Expected prefix: {prefixes}.",
            )
        prefix, suffix = cleaned.split("/", 1)
        if not _KEY_SUFFIX_RE.fullmatch(suffix) or ".." in suffix.split("/"):
            raise CommandError("bad_param", f"Invalid --key '{key}'.")
        return f"{prefix}/{suffix}"
    return DEFAULT_LABEL_KEY


def resolve_reviewer(
    *, reviewer: str | None = None, repo_root: Path | None = None
) -> tuple[str, str]:
    """Return `(producer_identifier, safe_file_stem)` for a human reviewer.

    `producer_identifier` has the form `user:<email_or_username>`.
    `safe_file_stem` is a sanitized lowercase filename stem for `<stem>.jsonl`.
    """
    if reviewer is not None:
        raw: str | None = reviewer
    else:
        raw = os.environ.get("AGENTS_CLI_REVIEWER", "").strip() or None
        if not raw:
            try:
                proc = run_resolved(
                    ["git", "config", "user.email"],
                    cwd=str(repo_root) if repo_root is not None else None,
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    raw = proc.stdout.strip()
            except (
                OSError,
                subprocess.SubprocessError,
                ToolNotFoundError,
                ToolNotExecutableError,
            ):
                pass
        if not raw:
            try:
                raw = getpass.getuser().strip() or None
            except (OSError, KeyError):
                raw = None
        if not raw:
            raw = "unknown"

    cleaned = raw.strip()
    if cleaned.startswith("user:"):
        cleaned = cleaned[len("user:") :].strip()
    if not cleaned or _CONTROL_CHARS_INLINE.search(cleaned):
        raise CommandError(
            "bad_param",
            "Reviewer identity must not be empty or contain control characters.",
        )

    local_part = cleaned.split("@", 1)[0]
    stem = re.sub(r"[^a-z0-9._-]+", "-", local_part.lower()).strip(".-")
    stem = stem[:64].strip(".-")
    if not stem or stem in (".", ".."):
        stem = "reviewer"
    return f"user:{cleaned}", stem


def validate_reason(reason: str | None) -> str | None:
    """Validate and normalize `--reason` text, returning `None` when unset."""
    if reason is None:
        return None
    if _CONTROL_CHARS_MULTILINE.search(reason):
        raise CommandError("bad_param", "--reason must not contain control characters.")
    stripped_reason = reason.strip()
    if not stripped_reason:
        raise CommandError("bad_param", "--reason must not be empty whitespace.")
    if len(stripped_reason) > MAX_REASON_LENGTH:
        raise CommandError(
            "bad_param",
            f"--reason exceeds maximum length of {MAX_REASON_LENGTH} characters.",
        )
    return stripped_reason


def validate_tags(tags: Sequence[str]) -> list[str]:
    """Validate and deduplicate `--tag` values."""
    norm_tags: list[str] = []
    seen_tags: set[str] = set()
    for raw_tag in tags:
        clean_tag = raw_tag.strip()
        if not clean_tag or _CONTROL_CHARS_INLINE.search(clean_tag):
            raise CommandError(
                "bad_param",
                "Each --tag must be non-empty and contain no control characters.",
            )
        if len(clean_tag) > MAX_TAG_LENGTH:
            raise CommandError(
                "bad_param",
                f"--tag '{clean_tag[:32]}...' exceeds {MAX_TAG_LENGTH} characters.",
            )
        if clean_tag not in seen_tags:
            seen_tags.add(clean_tag)
            norm_tags.append(clean_tag)
    return norm_tags


def _find_existing_human_label(
    repo_root: Path, annotation_id: str
) -> dict[str, Any] | None:
    """Locate an existing `HUMAN` label by `annotation_id` under `artifacts/labels/human/`."""
    human_dir = _ensure_no_symlink_chain(
        repo_root,
        (_paths.ARTIFACTS_DIR, _paths.LABELS_SUBDIR, _paths.HUMAN_LABELS_SUBDIR),
        create=False,
    )
    if not human_dir.is_dir():
        return None
    human_resolved = human_dir.resolve()
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    for path in sorted(human_dir.iterdir(), key=lambda p: p.name):
        if not path.name.endswith(".jsonl") or path.is_symlink() or not path.is_file():
            continue
        if path.resolve().parent != human_resolved:
            continue
        try:
            fd = os.open(str(path), open_flags)
        except OSError:
            continue
        try:
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        row = json.loads(stripped)
                    except ValueError:
                        continue
                    if (
                        isinstance(row, Mapping)
                        and row.get("annotation_id") == annotation_id
                    ):
                        producer = row.get("producer")
                        if (
                            isinstance(producer, Mapping)
                            and str(producer.get("type", "")).upper() == "HUMAN"
                        ):
                            return dict(row)
        except OSError:
            continue
    return None


def _append_jsonl_row(repo_root: Path, file_stem: str, row: Mapping[str, Any]) -> Path:
    """Atomically append one JSONL line to `<repo>/artifacts/labels/human/<file_stem>.jsonl`."""
    human_dir = _ensure_no_symlink_chain(
        repo_root,
        (_paths.ARTIFACTS_DIR, _paths.LABELS_SUBDIR, _paths.HUMAN_LABELS_SUBDIR),
        create=True,
    )
    human_resolved = human_dir.resolve()
    target = human_dir / f"{file_stem}.jsonl"
    if target.is_symlink():
        raise CommandError(
            "invalid_path", f"Refusing to append to symlink label file: {target}"
        )
    if target.exists() and not target.is_file():
        raise CommandError(
            "invalid_path", f"Existing path {target} is not a regular file."
        )
    if target.resolve(strict=False).parent != human_resolved:
        raise CommandError("invalid_path", f"Label path {target} escapes {human_dir}.")

    payload = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), flags, 0o644)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CommandError(
                "invalid_path", f"Refusing to append to symlink label file: {target}"
            ) from exc
        raise CommandError(
            "failed", f"Could not open label file {target} for append: {exc}"
        ) from exc

    flock = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CommandError(
                "invalid_path", f"Existing path {target} is not a regular file."
            )
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            flock = fcntl
        except (ImportError, OSError):
            flock = None
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write while appending label")
            written += n
        os.fsync(fd)
    except OSError as exc:
        raise CommandError(
            "failed", f"Failed to append label to {target}: {exc}"
        ) from exc
    finally:
        if flock is not None:
            try:
                flock.flock(fd, flock.LOCK_UN)
            except OSError:
                pass
        os.close(fd)
    return target


def append_human_label(
    ctx: RunContext,
    *,
    case_id: str,
    trial_index: int | None = None,
    metric: str | None = None,
    key: str | None = None,
    score: float | None = None,
    verdict: str | None = None,
    reason: str | None = None,
    tags: Sequence[str] = (),
    step_number: int | None = None,
    step_number_end: int | None = None,
    action_id: str | None = None,
    child_trajectory_id: str | None = None,
    supersedes: str | None = None,
    reviewer: str | None = None,
    role: str = "ANNOTATOR",
    blind: bool = False,
    project: str | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
    user_config_dir: Path | None = None,
    store: CatalogStore | None = None,
    client: GcpClient | None = None,
    warn_once_keys: set[str] | None = None,
    ensured_buckets: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate and append one human `Label` row and return an `eval-annotate/v1` envelope."""
    trial = resolve_trial(ctx, case_id=case_id, trial_index=trial_index)
    label_key = resolve_label_key(metric=metric, key=key)

    if score is not None and not math.isfinite(score):
        raise CommandError("bad_param", "--score must be a finite number.")

    norm_verdict: str | None = None
    if verdict is not None:
        v = verdict.strip().upper()
        if v not in VALID_VERDICTS:
            allowed = ", ".join(VALID_VERDICTS)
            raise CommandError(
                "bad_param", f"Invalid --verdict '{verdict}'. Expected one of: {allowed}."
            )
        norm_verdict = v

    norm_reason = validate_reason(reason)
    norm_tags = validate_tags(tags)

    if score is None and norm_verdict is None and norm_reason is None and not norm_tags:
        raise CommandError(
            "bad_param",
            "Provide at least one of --score, --verdict, --reason, or --tag.",
        )

    norm_role = role.strip().upper()
    if norm_role not in VALID_ROLES:
        allowed_roles = ", ".join(VALID_ROLES)
        raise CommandError(
            "bad_param", f"Invalid --role '{role}'. Expected one of: {allowed_roles}."
        )

    clean_child: str | None = None
    if child_trajectory_id is not None:
        clean_child = child_trajectory_id.strip()
        if not clean_child or _CONTROL_CHARS_INLINE.search(clean_child):
            raise CommandError(
                "bad_param", "--child-trajectory must be a non-empty identifier."
            )

    clean_action: str | None = action_id.strip() if action_id is not None else None

    _validate_trajectory_anchors(
        ctx,
        trial,
        step_number=step_number,
        step_number_end=step_number_end,
        action_id=clean_action,
        child_trajectory_id=clean_child,
    )

    clean_supersedes: str | None = None
    if supersedes is not None:
        clean_supersedes = supersedes.strip()
        if not clean_supersedes or _CONTROL_CHARS_INLINE.search(clean_supersedes):
            raise CommandError(
                "bad_param", "--supersedes must be a non-empty annotation ID."
            )
        prior = _find_existing_human_label(ctx.repo_root, clean_supersedes)
        remote_notes: list[str] = []
        allow_remote_lookup = (
            bool(catalog_project)
            or bool(project)
            or (not is_team_host() and publish_enabled(no_publish=no_publish))
        )
        if prior is None and allow_remote_lookup:
            eff_catalog = catalog_project
            if (
                eff_catalog is None
                and not is_team_host()
                and publish_enabled(no_publish=no_publish)
            ):
                try:
                    eff_catalog = resolve_eval_home(config=ctx.config)
                except (click.ClickException, OSError) as exc:
                    detail = (
                        exc.message if isinstance(exc, click.ClickException) else str(exc)
                    )
                    remote_notes.append(f"Could not resolve catalog home: {detail}")
                    eff_catalog = None
            prior = find_remote_human_label(
                clean_supersedes,
                repo_root=ctx.repo_root,
                agent_name=ctx.agent_name,
                config=ctx.config,
                project=project,
                catalog_project=eff_catalog,
                user_config_dir=user_config_dir,
                client=client or (store.client if store is not None else None),
                notes=remote_notes,
            )
        if prior is None:
            diag = (
                f" Remote diagnostics: {'; '.join(remote_notes)}" if remote_notes else ""
            )
            raise CommandError(
                "not_found",
                f"Prior label '{clean_supersedes}' was not found locally under "
                f"{_paths.ARTIFACTS_DIR}/{_paths.LABELS_SUBDIR}/{_paths.HUMAN_LABELS_SUBDIR}/ "
                f"or in configured remote label sources.{diag}",
            )
        prior_traj = prior.get("trajectory_id")
        if prior_traj != trial.trajectory_id:
            raise CommandError(
                "bad_param",
                f"Prior label '{clean_supersedes}' targets trajectory '{prior_traj}', "
                f"not '{trial.trajectory_id}'.",
            )
        prior_data = prior.get("data")
        prior_child = (
            prior_data.get("child_trajectory_id")
            if isinstance(prior_data, Mapping)
            else None
        )
        if prior_child != clean_child:
            raise CommandError(
                "bad_param",
                f"Prior label '{clean_supersedes}' targets child trajectory "
                f"{prior_child!r}, not {clean_child!r}.",
            )

    producer_id, file_stem = resolve_reviewer(reviewer=reviewer, repo_root=ctx.repo_root)

    data: dict[str, Any] = {
        "role": norm_role,
        "judge_visible": not blind,
    }
    if clean_child is not None:
        data["child_trajectory_id"] = clean_child

    references: dict[str, Any] = {
        "run_id": ctx.run_id,
        "case_id": trial.case_id,
    }
    if clean_supersedes is not None:
        references["supersedes"] = clean_supersedes

    record: dict[str, Any] = {
        "annotation_id": generate_ulid(),
        "trajectory_id": trial.trajectory_id,
    }
    if trial.trajectory_version is not None:
        record["trajectory_version"] = trial.trajectory_version
    if step_number is not None:
        record["step_number"] = step_number
    if step_number_end is not None:
        record["step_number_end"] = step_number_end
    if clean_action is not None:
        record["action_id"] = clean_action
    record["key"] = label_key
    record["producer"] = {
        "type": "HUMAN",
        "identifier": producer_id,
    }
    if score is not None:
        record["score"] = float(score)
    if norm_verdict is not None:
        record["verdict"] = norm_verdict
    if norm_reason is not None:
        record["comment"] = norm_reason
    record["data"] = data
    record["references"] = references
    if norm_tags:
        record["tags"] = norm_tags
    record["create_time"] = _now_iso()

    target = _append_jsonl_row(ctx.repo_root, file_stem, record)
    sync_res = sync_human_label_file_to_catalog(
        repo_root=ctx.repo_root,
        file_path=target,
        agent_name=ctx.agent_name,
        config=ctx.config,
        catalog_project=catalog_project,
        no_publish=no_publish,
        store=store,
        warn_on_failure=True,
        warn_once_keys=warn_once_keys,
        ensured_buckets=ensured_buckets,
    )
    rel_file = target.relative_to(ctx.repo_root).as_posix()
    out: dict[str, Any] = {
        "schema": EVAL_ANNOTATE_SCHEMA,
        "run_id": ctx.run_id,
        "labels_file": rel_file,
        "label": record,
    }
    if sync_res.status in ("synced", "already_synced") and sync_res.uri:
        out["synced_uri"] = sync_res.uri
    return out


__all__ = [
    "DEFAULT_LABEL_KEY",
    "EVAL_ANNOTATE_SCHEMA",
    "EVAL_LABELS_LIST_SCHEMA",
    "VALID_ROLES",
    "VALID_VERDICTS",
    "LabelSyncResult",
    "RunContext",
    "TrialEntry",
    "TrialPreview",
    "append_human_label",
    "extract_trial_preview",
    "generate_ulid",
    "list_run_labels",
    "load_local_run_context",
    "resolve_label_key",
    "resolve_reviewer",
    "resolve_run_for_list",
    "resolve_trial",
    "sync_human_label_file_to_catalog",
    "sync_pending_human_label_files",
    "validate_label_row",
    "validate_reason",
    "validate_tags",
]
