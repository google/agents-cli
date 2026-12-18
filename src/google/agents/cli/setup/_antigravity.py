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

"""One-way cleanup for legacy Antigravity skill symlinks."""

from __future__ import annotations

import logging
import os
from pathlib import Path

_CANONICAL_SUBPATH = (".agents", "skills")

# Legacy mirror locations populated by earlier CLI versions.
_ANTIGRAVITY_SUBPATHS = (
    (".gemini", "config", "skills"),
    (".gemini", "antigravity-cli", "skills"),
)


def _display(path: Path, home: Path) -> str:
    """Render ``path`` with the home directory collapsed to ``~`` for output."""
    try:
        return f"~/{path.relative_to(home)}"
    except ValueError:
        return str(path)


def _is_link(path: Path) -> bool:
    """Return True if ``path`` is a symlink or a Windows directory junction."""
    if path.is_symlink():
        return True
    try:
        os.readlink(path)
        return True
    except OSError:
        return False


def _link_target_into(entry: Path, source_root: Path) -> bool:
    """Return True if the link at ``entry`` points somewhere under ``source_root``."""
    try:
        target_str = os.readlink(entry)
        # Strip Windows NT (\??\) and Win32 device (\\?\) prefixes before Path().
        if target_str.startswith(("\\??\\", "\\\\?\\")):
            target_str = target_str[4:]
        target = Path(target_str)
    except OSError:
        return False
    if not target.is_absolute():
        target = entry.parent / target
    try:
        resolved_parent = target.parent.resolve()
        resolved_source = source_root.resolve()
        return (
            resolved_source == resolved_parent
            or resolved_source in resolved_parent.parents
        )
    except OSError:
        return False


def _unlink_link(path: Path) -> None:
    """Remove a symlink or Windows directory junction without touching its target."""
    try:
        path.unlink()
    except OSError:
        if os.name == "nt":
            os.rmdir(path)
        else:
            raise


def remove_legacy_antigravity_links(home: Path | None = None) -> list[str]:
    """Remove legacy symlinks/junctions in Antigravity dirs pointing into ~/.agents/skills.

    One-way cleanup only: never creates files or directories, and leaves real
    directories and symlinks pointing outside ~/.agents/skills untouched.
    """
    home = home or Path.home()
    source_root = home.joinpath(*_CANONICAL_SUBPATH)
    summary: list[str] = []

    for subpath in _ANTIGRAVITY_SUBPATHS:
        target_root = home.joinpath(*subpath)
        if not target_root.is_dir():
            continue
        try:
            entries = sorted(target_root.iterdir())
        except OSError as e:
            logging.warning("Could not scan %s: %s", target_root, e)
            continue
        removed = 0
        for entry in entries:
            if not _is_link(entry) or not _link_target_into(entry, source_root):
                continue
            try:
                _unlink_link(entry)
                removed += 1
            except OSError as e:
                logging.warning("Could not remove legacy skill link %s: %s", entry, e)
        if removed:
            summary.append(
                f"Removed {removed} legacy skill link(s) from {_display(target_root, home)}"
            )
    return summary
