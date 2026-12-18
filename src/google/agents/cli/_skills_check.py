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

"""Skills version drift detection for agents-cli."""

from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path

import yaml

from google.agents.cli._coding_agent import is_ci

# Pin the skills npm package to avoid executing an unverified version.
SKILLS_NPX_PACKAGE = "skills@1.11.0"

# Truthy value skips the startup update and skills checks (servers, containers).
NO_UPDATE_CHECK_ENV = "AGENTS_CLI_NO_UPDATE_CHECK"

_SKILLS_CHECK_INTERVAL = 12 * 60 * 60  # 12 hours in seconds
_SKILLS_CHECK_STAMP = Path.home() / ".agents" / ".acli_skills_check"


def _parse_skill_version(skill_md: Path) -> str | None:
    """Extract ``metadata.version`` from a SKILL.md YAML frontmatter.

    Returns the version string, or ``None`` on any failure.
    Warns to stderr when the file exists but cannot be parsed.
    """
    try:
        content = skill_md.read_text(encoding="utf-8")
    except OSError:
        return None
    except ValueError:
        # Covers UnicodeDecodeError on non-UTF-8 bytes.
        logging.warning(f"Malformed skill file (invalid UTF-8): {skill_md}")
        return None

    if not content.startswith("---"):
        logging.warning(f"Malformed skill file (no frontmatter): {skill_md}")
        return None
    parts = content.split("---", 2)
    if len(parts) < 3:
        logging.warning(f"Malformed skill file (incomplete frontmatter): {skill_md}")
        return None
    try:
        frontmatter = yaml.safe_load(parts[1])
    except yaml.YAMLError:
        logging.warning(f"Malformed skill file (invalid YAML): {skill_md}")
        return None

    if not isinstance(frontmatter, dict):
        logging.warning(
            f"Malformed skill file (frontmatter must be a mapping): {skill_md}"
        )
        return None
    metadata = frontmatter.get("metadata")
    if not isinstance(metadata, dict):
        logging.warning(f"Malformed skill file (missing metadata.version): {skill_md}")
        return None
    version = metadata.get("version")
    if not version:
        logging.warning(f"Malformed skill file (missing metadata.version): {skill_md}")
        return None
    return str(version)


def list_skills_all_scopes() -> list[dict]:
    """Return ``npx skills list --json`` entries for project and global scope.

    ``skills list`` without ``-g`` only reports project-scoped skills and
    ``-g`` only reports global ones, so both are queried and merged. Entries
    that share a path are reported once: run from the home directory, the
    project store (``~/.agents/skills``) is also the global store.

    Raises ``subprocess.CalledProcessError`` if the project query exits
    non-zero, or ``ValueError`` if its output is not a JSON list. If only the
    global query fails, the project entries are returned and a warning is
    logged.
    """
    import json

    from google.agents.cli._runner import run_resolved

    entries: list[dict] = []
    seen_paths: set[str] = set()
    # Sequential on purpose: concurrent `npx -y` runs race on the shared npm
    # cache when the package isn't downloaded yet.
    for scope_args in ([], ["-g"]):
        cmd = ["npx", "-y", SKILLS_NPX_PACKAGE, "list", *scope_args, "--json"]
        try:
            proc = run_resolved(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            proc.check_returncode()
            data = json.loads(proc.stdout)
            if not isinstance(data, list):
                raise ValueError(f"expected a JSON list, got {type(data).__name__}")
        except (subprocess.SubprocessError, ValueError) as e:
            if not scope_args:
                raise
            logging.warning(
                "Could not list global skills; using project skills only: %s", e
            )
            continue
        for entry in data:
            path = entry.get("path") if isinstance(entry, dict) else None
            if path in seen_paths:
                continue
            if path:
                seen_paths.add(path)
            entries.append(entry)
    return entries


def _local_skill_dirs() -> list[Path]:
    """Return local skills store directories (global, then current workspace)."""
    dirs: list[Path] = []
    seen: set[Path] = set()
    for base_fn in (Path.home, Path.cwd):
        try:
            skills_dir = base_fn() / ".agents" / "skills"
        except (OSError, RuntimeError):
            continue
        try:
            key = skills_dir.resolve()
        except (OSError, RuntimeError):
            key = skills_dir
        if key not in seen:
            seen.add(key)
            dirs.append(skills_dir)
    return dirs


def _scan_skills_dir(skills_dir: Path, result: dict[str, str]) -> None:
    """Populate ``result`` with ``{skill_name: version}`` from one skills store."""
    try:
        if not skills_dir.is_dir():
            return
        entries = sorted(skills_dir.iterdir())
    except OSError:
        return

    for skill_dir in entries:
        if not skill_dir.name.startswith("google-agents-cli-"):
            continue
        version = _parse_skill_version(skill_dir / "SKILL.md")
        if version:
            result[skill_dir.name] = version


def _find_installed_skills() -> dict[str, str]:
    """Return ``{skill_name: version}`` for locally installed agents-cli skills.

    Scans ``~/.agents/skills`` and ``<cwd>/.agents/skills`` directly without
    spawning ``npx``, so passive startup checks stay fast, work offline, and
    never fail in sandboxed shells where ``~/.agents`` is inaccessible.
    """
    result: dict[str, str] = {}
    for skills_dir in _local_skill_dirs():
        _scan_skills_dir(skills_dir, result)
    return result


def _scan_local_skills() -> list[dict]:
    """Scan local project and global ``.agents/skills`` dirs for agents-cli skills."""
    entries: list[dict] = []
    seen_dirs: set[Path] = set()
    scopes = (
        ("project", Path.cwd() / ".agents" / "skills"),
        ("global", Path.home() / ".agents" / "skills"),
    )
    for scope, skills_dir in scopes:
        try:
            if not skills_dir.is_dir():
                continue
            resolved_dir = skills_dir.resolve()
            if resolved_dir in seen_dirs:
                continue
            seen_dirs.add(resolved_dir)
            for skill_dir in sorted(skills_dir.iterdir()):
                if not skill_dir.name.startswith("google-agents-cli-"):
                    continue
                if not (skill_dir / "SKILL.md").is_file():
                    continue
                entries.append(
                    {
                        "name": skill_dir.name,
                        "path": str(skill_dir),
                        "scope": scope,
                    }
                )
        except OSError:
            continue
    return entries


def get_installed_skills() -> list[dict] | None:
    """Return installed agents-cli skills as a list of dicts.

    Falls back to scanning ``<cwd>/.agents/skills`` and ``~/.agents/skills``
    when ``npx`` is unavailable or fails. Returns None if ``npx`` fails and no
    agents-cli skills are found locally.
    """
    try:
        skills = list_skills_all_scopes()
        return [s for s in skills if s.get("name", "").startswith("google-agents-cli-")]
    except subprocess.CalledProcessError as e:
        logging.warning(
            "npx skills list failed (exit %d): %s",
            e.returncode,
            (e.stderr or "").strip(),
        )
    except Exception as e:
        logging.warning("Could not query installed skills: %s", e)

    local = _scan_local_skills()
    return local or None


def find_parent_workspace_skills(start: Path) -> Path | None:
    """Return the nearest parent of ``start`` with workspace-scope agents-cli skills.

    ``agents-cli setup --workspace`` installs skills relative to the directory it
    ran in, and coding agents started in a subdirectory (e.g. a project created
    there) may not load them. Returns ``None`` when ``start`` has its own
    workspace skills or no parent has any. The home directory is skipped because
    ``~/.agents/skills`` is the global store, which agents load from anywhere.
    """
    start = start.resolve()
    if _has_workspace_skills(start):
        return None
    home = Path.home().resolve()
    for parent in start.parents:
        if parent != home and _has_workspace_skills(parent):
            return parent
    return None


def _has_workspace_skills(directory: Path) -> bool:
    skills_dir = directory / ".agents" / "skills"
    try:
        return any(
            (d / "SKILL.md").is_file() for d in skills_dir.glob("google-agents-cli-*")
        )
    except OSError:
        return False


def _is_ci() -> bool:
    """Return True when running in a CI/automation environment."""
    return is_ci()


def update_checks_disabled() -> bool:
    """Return True when `AGENTS_CLI_NO_UPDATE_CHECK` is set to a truthy value."""
    return os.environ.get(NO_UPDATE_CHECK_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _skills_check_is_due() -> bool:
    """Return True if enough time has elapsed since the last check."""
    try:
        last = float(_SKILLS_CHECK_STAMP.read_text().strip())
        return (time.time() - last) > _SKILLS_CHECK_INTERVAL
    except (OSError, ValueError):
        return True


def _record_skills_check() -> None:
    """Write the current timestamp to the stamp file."""
    try:
        _SKILLS_CHECK_STAMP.parent.mkdir(parents=True, exist_ok=True)
        _SKILLS_CHECK_STAMP.write_text(str(time.time()))
    except OSError:
        pass


def check_skills_version() -> None:
    """Warn if any installed skill version doesn't match the running CLI version.

    Rate-limited to once per 12 hours via a timestamp file so it can
    run globally on every command without adding latency.

    Scans locally installed ``google-agents-cli-*`` skills, compares each
    ``metadata.version`` with the running ``__version__``, and lists
    the mismatched ones. Never blocks execution or spawns subprocesses.
    Skipped in CI and when ``AGENTS_CLI_NO_UPDATE_CHECK`` is set.
    """
    try:
        if _is_ci() or update_checks_disabled() or not _skills_check_is_due():
            return

        installed = _find_installed_skills()
        _record_skills_check()
        if not installed:
            return

        from google.agents.cli import __version__

        mismatched = {name: ver for name, ver in installed.items() if ver != __version__}
        if not mismatched:
            return

        lines = [f"  - {name} (v{ver})" for name, ver in mismatched.items()]
        logging.warning(
            "Skills version mismatch — CLI is v%s, but %d skill(s) differ:\n%s\n"
            "Run 'agents-cli update' to sync.",
            __version__,
            len(mismatched),
            "\n".join(lines),
        )
    except Exception as exc:
        logging.debug("Skills version check failed unexpectedly: %s", exc)
