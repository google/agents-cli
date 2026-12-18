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

"""Validation and atomic updates for user-attached eval run labels and hyperlinks."""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import tempfile
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import click

from google.agents.cli._json_output import CommandError
from google.agents.cli._text import CONTROL_CHARS, FREE_TEXT_CONTROL_CHARS
from google.agents.cli.eval import _paths
from google.agents.cli.eval._run_model import MAX_FILE_BYTES

EVAL_RUN_LABELS_SCHEMA = "eval-run-labels/v1"
LINK_PREFIX = "link."
MAX_VALUE_LENGTH = 2048

# System-managed label keys that user --label/--link/--remove must not overwrite or drop.
RESERVED_LABEL_KEYS: frozenset[str] = frozenset(
    {
        "source",
        "source_format",
        "extension",
        "fingerprint",
        "baseline",
        "stopped",
        "control",
        "job",
        "harbor_agent",
        "skills",
        "mcp_servers",
        "env",
    }
)

_LABEL_KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_LINK_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,58}$")
_WHITESPACE_RE = re.compile(r"\s")


def validate_label_key(key: str) -> str:
    """Validate a user label key (including `link.<name>`) and refuse reserved keys."""
    if key in RESERVED_LABEL_KEYS:
        raise CommandError(
            "bad_param",
            f"Label key '{key}' is reserved by the system and cannot be modified.",
        )
    if key.startswith(LINK_PREFIX):
        validate_link_name(key[len(LINK_PREFIX) :])
        return key
    if not _LABEL_KEY_RE.fullmatch(key):
        raise CommandError(
            "bad_param",
            f"Invalid label key {key!r}: must match [a-zA-Z0-9][a-zA-Z0-9._-]{{0,63}}.",
        )
    return key


def validate_label_value(value: str, *, key: str) -> str:
    """Validate a label value: bounded length, no control characters."""
    if len(value) > MAX_VALUE_LENGTH:
        raise CommandError(
            "bad_param",
            f"Label '{key}' value exceeds maximum length of {MAX_VALUE_LENGTH} characters.",
        )
    if FREE_TEXT_CONTROL_CHARS.search(value):
        raise CommandError(
            "bad_param",
            f"Label '{key}' value must not contain control characters.",
        )
    return value


def validate_link_name(name: str) -> str:
    """Validate the `<name>` part of `--link NAME=URL` (stored as `link.<name>`)."""
    if not _LINK_NAME_RE.fullmatch(name):
        raise CommandError(
            "bad_param",
            f"Invalid link name {name!r}: must match [a-zA-Z0-9][a-zA-Z0-9._-]{{0,58}}.",
        )
    return name


def validate_link_url(url: str, *, name: str) -> str:
    """Validate a hyperlink URL: strictly https, non-empty host, no whitespace/control chars."""
    if not url:
        raise CommandError("bad_param", f"Link '{name}' URL must not be empty.")
    if len(url) > MAX_VALUE_LENGTH:
        raise CommandError(
            "bad_param",
            f"Link '{name}' URL exceeds maximum length of {MAX_VALUE_LENGTH} characters.",
        )
    if CONTROL_CHARS.search(url) or _WHITESPACE_RE.search(url):
        raise CommandError(
            "bad_param",
            f"Link '{name}' URL must not contain whitespace or control characters.",
        )
    try:
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname
    except ValueError as exc:
        raise CommandError(
            "bad_param",
            f"Link '{name}' URL is malformed (got {url!r}).",
        ) from exc
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise CommandError(
            "bad_param",
            f"Link '{name}' URL must be a valid https:// URL with a host (got {url!r}).",
        )
    return url


def parse_label_options(
    labels: Sequence[str] = (),
    links: Sequence[str] = (),
    *,
    tags: Sequence[str] = (),
) -> dict[str, str]:
    """Parse and validate repeatable `--tag`/`--label KEY=VALUE` and `--link NAME=URL` options."""
    out: dict[str, str] = {}
    for flag, items in (("--label", labels), ("--tag", tags)):
        for raw in items:
            key, sep, value = raw.partition("=")
            if not sep:
                raise CommandError(
                    "bad_param",
                    f"Invalid {flag} {raw!r}: expected 'KEY=VALUE'.",
                )
            validate_label_key(key)
            if key.startswith(LINK_PREFIX):
                validate_link_url(value, name=key[len(LINK_PREFIX) :])
            else:
                validate_label_value(value, key=key)
            out[key] = value
    for raw in links:
        name, sep, url = raw.partition("=")
        if not sep:
            raise CommandError(
                "bad_param", f"Invalid --link {raw!r}: expected 'NAME=URL'."
            )
        validate_link_name(name)
        validate_link_url(url, name=name)
        out[f"{LINK_PREFIX}{name}"] = url
    return out


def validate_remove_keys(keys: Sequence[str]) -> list[str]:
    """Validate repeatable `--remove KEY` arguments, refusing reserved keys."""
    validated: list[str] = []
    for key in keys:
        validate_label_key(key)
        validated.append(key)
    return validated


def _check_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise CommandError("invalid_path", f"Refusing to follow symlink: {path}")


def _check_chain_no_symlinks(path: Path, *, stop_at: Path | None) -> None:
    if stop_at is None:
        _check_not_symlink(path)
        return
    cur = path
    stop_resolved = stop_at.resolve()
    while True:
        if cur == stop_at or cur.resolve() == stop_resolved:
            break
        _check_not_symlink(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent


def find_local_run_file(repo_root: Path, run_id: str) -> Path:
    """Locate a local RFC `run.json` or legacy `grade_results/<run_id>.json` safely."""
    if (
        not run_id
        or run_id in (".", "..")
        or "/" in run_id
        or "\\" in run_id
        or "\x00" in run_id
    ):
        raise CommandError(
            "bad_param",
            f"Invalid run ID {run_id!r}: must not contain path separators or traversal.",
        )
    if not repo_root.is_dir():
        raise CommandError(
            "invalid_path", f"Repository path is not a directory: {repo_root}"
        )
    root_resolved = repo_root.resolve()
    artifacts_dir = repo_root / _paths.ARTIFACTS_DIR
    _check_not_symlink(artifacts_dir)

    # 1. RFC run bundle: artifacts/runs/<run_id>/run.json
    runs_dir = artifacts_dir / "runs"
    _check_not_symlink(runs_dir)
    rfc_dir = runs_dir / run_id
    _check_not_symlink(rfc_dir)
    rfc_file = rfc_dir / "run.json"
    _check_not_symlink(rfc_file)
    if rfc_file.is_file():
        _ensure_within(rfc_file, root_resolved)
        return rfc_file

    # 2. Legacy grade result: artifacts/grade_results/<run_id>.json
    grade_dir = artifacts_dir / _paths.GRADE_RESULTS_SUBDIR
    _check_not_symlink(grade_dir)
    legacy_file = grade_dir / f"{run_id}.json"
    _check_not_symlink(legacy_file)
    if legacy_file.is_file():
        _ensure_within(legacy_file, root_resolved)
        return legacy_file

    raise CommandError(
        "not_found",
        f"Local evaluation run '{run_id}' not found under {artifacts_dir}.",
    )


def _ensure_within(target: Path, root_resolved: Path) -> None:
    try:
        target.resolve().relative_to(root_resolved)
    except ValueError as exc:
        raise CommandError(
            "invalid_path",
            f"Refusing path outside repository root: {target}",
        ) from exc


def _read_json_nofollow(target: Path) -> tuple[dict[str, Any], int]:
    _check_not_symlink(target)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise click.ClickException(f"Could not open {target}: {exc}") from exc
    try:
        st = os.fstat(fd)
        orig_mode = stat.S_IMODE(st.st_mode)
        if st.st_size > MAX_FILE_BYTES:
            raise click.ClickException(
                f"Run file {target} exceeds maximum size ({MAX_FILE_BYTES} bytes)."
            )
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            parsed = json.load(fh)
    except ValueError as exc:
        raise click.ClickException(f"Invalid JSON in {target}: {exc}") from exc
    except OSError as exc:
        raise click.ClickException(f"Could not read {target}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(parsed, dict):
        raise click.ClickException(f"Expected JSON object in {target}.")
    return parsed, orig_mode


def update_run_labels_file(
    target: Path,
    *,
    set_labels: Mapping[str, str] | None = None,
    remove_keys: Sequence[str] = (),
    root: Path | None = None,
) -> dict[str, str]:
    """Atomically merge `set_labels` and remove `remove_keys` in a run JSON file."""
    updates = set_labels or {}
    for key in updates:
        validate_label_key(key)
    for key in remove_keys:
        validate_label_key(key)

    _check_chain_no_symlinks(target, stop_at=root)
    if root is not None:
        _ensure_within(target, root.resolve())

    doc, orig_mode = _read_json_nofollow(target)
    raw_labels = doc.get("labels")
    merged: dict[str, str] = {}
    if isinstance(raw_labels, Mapping):
        for lk, lv in raw_labels.items():
            if lv is not None:
                merged[str(lk)] = str(lv).lower() if isinstance(lv, bool) else str(lv)

    for key in remove_keys:
        merged.pop(key, None)
    for key, value in updates.items():
        merged[key] = value

    sorted_labels = dict(sorted(merged.items()))
    if sorted_labels:
        doc["labels"] = sorted_labels
    else:
        doc.pop("labels", None)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            os.fchmod(fh.fileno(), orig_mode)
            json.dump(doc, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        _check_not_symlink(target)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        raise click.ClickException(f"Could not write {target}: {exc}") from exc
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()

    return sorted_labels


__all__ = [
    "EVAL_RUN_LABELS_SCHEMA",
    "LINK_PREFIX",
    "MAX_VALUE_LENGTH",
    "RESERVED_LABEL_KEYS",
    "find_local_run_file",
    "parse_label_options",
    "update_run_labels_file",
    "validate_label_key",
    "validate_label_value",
    "validate_link_name",
    "validate_link_url",
    "validate_remove_keys",
]
