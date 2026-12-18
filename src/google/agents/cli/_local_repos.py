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

"""Canonical local repository index, `hub.yaml`, and `recent.json`.

Lives below `hub/`, `deployments/`, `eval/`, and `dev/` so every command
reads the same local repos, projects, regions, and bounded
`deployment_metadata.json` from a single walk.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import click
import yaml

from google.agents.cli import _internal_loader
from google.agents.cli._environments import manifest_environments
from google.agents.cli._project import (
    DEFAULT_FRAMEWORK,
    EXTENSIONS_RELPATH,
    MANIFEST_RELPATH,
    PROJECT_CONFIG_DIR,
    ProjectConfig,
    find_project_root,
    has_manifest,
    read_project_config,
    resolve_deployment_metadata_path,
)
from google.agents.cli._repo_read import (
    MAX_PYPROJECT_BYTES,
    RepoFileRefused,
    read_repo_bytes,
)
from google.agents.cli._targets import CORE_TARGETS
from google.agents.cli.deploy._utils import resolve_service_name
from google.agents.cli.extension import _paths
from google.agents.cli.extension._hook_dispatch import HOST_ENV
from google.agents.cli.extension._manifest import EXTENSIONS_FILE
from google.agents.cli.extension._spec import EXTENSION_FILE

logger = logging.getLogger(__name__)

HUB_CONFIG_FILE = "hub.yaml"
# Repos the hub learned from the activity feed (#915 writes it).
RECENT_FILE = "recent.json"
# Ephemeral single-slot launch repo for temp folders (`ui`/`hub serve`/`create`/`eval`).
# Never persisted into `recent.json`; replaced on the next launch and cleared on hub exit.
SESSION_REPO_FILE = "session_repo.json"
# Overridable in tests (`conftest.py`) so pytest's `tmp_path` can stand in for
# permanent repos; None resolves the host OS temporary directory roots.
_TEMP_ROOTS: tuple[Path, ...] | None = None
MANIFEST_FILENAME = MANIFEST_RELPATH
# What a local row offers.
LOCAL_ACTIONS = ("build", "eval", "deploy")
RECENT_PROJECTS_LIMIT = 10
# Once the checked regions and eval sources; now ignored with a note.
REGIONS_KEY = "regions"
EVAL_SOURCES_KEY = "eval_sources"

# deployment_metadata.json keys that name the deployed resource. `resource` is
# the 2.0 key; `remote_agent_runtime_id` is what Agent Runtime deploys write today.
_RESOURCE_KEYS = ("resource", "remote_agent_runtime_id")
_RESOURCE_PROJECT = re.compile(r"^projects/([^/]+)/")
_RESOURCE_LOCATION = re.compile(r"^projects/[^/]+/locations/([^/]+)/")
# `global` or a region name; they go into registry URLs.
_LOCATION = re.compile(r"global|[a-z][a-z0-9-]{1,40}")
# An agent name as routes take it (`hub.runner.name_param`).
_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
# Core targets reserved by ACC; derived from `_targets.CORE_TARGETS`.
_CORE_TARGETS = frozenset(CORE_TARGETS)
_EXTENSION_TARGET = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
# A Cloud Storage bucket and an optional folder: an extension's hook reads only there.
_RESULTS = re.compile(
    r"gs://[a-z0-9][a-z0-9._-]{1,220}[a-z0-9](/(?!\.\.?(?:/|$))[A-Za-z0-9._-]+)*/?"
)

_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        PROJECT_CONFIG_DIR,
        "artifacts",
        "build",
        "dist",
        "target",
        ".gradle",
        ".kotlin",
        "docs",
        "scripts",
        "tests",
        "tools",
    }
)
_PY_AGENT_MARKERS = ("agent.py", "root_agent.yaml", "fast_api_app.py")
# `adk web` lists agents recursively (ADK's `NestedAgentLoader`): every folder up
# to this many levels below the agents folder that holds `agent.py` or
# `root_agent.yaml`, named by its path with dots (`multi_agent.hello_world_ma`).
_NESTED_AGENT_MAX_DEPTH = 5
_NESTED_AGENT_MARKERS = ("agent.py", "root_agent.yaml")
# Folders `NestedAgentLoader` never walks into, besides hidden ones.
_NESTED_SKIP_DIRS = frozenset({"__pycache__", "tmp"})
_ROOT_AGENT_RE = re.compile(r"\broot_agent\b")
_SUB_MANIFEST_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        "artifacts",
        "build",
        "dist",
        "target",
        ".terraform",
        ".google-agents-cli",
        PROJECT_CONFIG_DIR,
        "templates",
        "base_templates",
        "fixtures",
        "tests",
        "test",
    }
)


@dataclass(frozen=True)
class HubConfig:
    """`hub.yaml` in the user config folder."""

    agents: tuple[str, ...] = ()
    projects: tuple[str, ...] = ()
    pinned_projects: tuple[str, ...] = ()
    recent_projects: tuple[str, ...] = ()
    # Optional default billing project for BigQuery trace queries.
    billing_project: str | None = None
    # Source ids disabled via canonical `sources.disabled`, legacy `sources.off`,
    # or alias `signals.sources.<id>.enabled: false`.
    disabled_sources: frozenset[str] = frozenset()
    acc_auto_start: bool = True


@dataclass(frozen=True)
class DiscoveredAdkAgent:
    """An unmanifested ADK agent discovered in a local directory."""

    agent: str
    project_root: Path
    agent_directory: str
    language: str
    framework: str
    display_root: Path

    @property
    def agent_path(self) -> Path:
        if self.agent_directory in ("", "."):
            return self.project_root
        return (self.project_root / self.agent_directory).resolve()


@dataclass(frozen=True)
class LocalRepo:
    """One local agent repo and any deployment link read via `read_repo_bytes`."""

    agent: str
    root: Path
    repo_folder: Path
    display_path: str
    config: ProjectConfig
    manifested: bool
    service_name: str
    metadata_resource: str | None = None
    metadata_project: str | None = None
    metadata_region: str | None = None
    metadata_service: str | None = None
    metadata_target: str | None = None

    @property
    def linked(self) -> bool:
        return self.metadata_resource is not None

    @property
    def framework(self) -> str | None:
        return self.config.framework

    @property
    def deployment_target(self) -> str | None:
        return self.config.deployment_target

    @property
    def region(self) -> str | None:
        return self.config.region

    @property
    def protocols(self) -> tuple[str, ...]:
        return self.config.protocols

    @property
    def app_name(self) -> str | None:
        return self.config.agent_directory or None

    def to_fleet_row(self) -> dict[str, Any]:
        """The `agents-list/v1` local row for this repo."""
        return {
            "agent": self.agent,
            "target": "local",
            "where": self.display_path,
            "repo": str(self.repo_folder),
            "state": "linked" if self.linked else "not deployed",
            "you_can": list(LOCAL_ACTIONS),
            # Stage is the furthest place an agent reached. Local rows alone
            # reach Build; catalog records will raise it to Dev, Staging or Prod.
            "stage": "Build",
            "framework": self.config.framework,
            # A non-string manifest value would break agents-list/v1; unmanifested
            # discovered ADK folders omit `region`.
            **(
                {"region": self.config.region}
                if self.manifested and isinstance(self.config.region, str)
                else {}
            ),
            **(
                {"environments": manifest_environments(self.config.environments)}
                if self.manifested and self.config.environments
                else {}
            ),
        }


@dataclass(frozen=True)
class LocalWorkspace:
    """Immutable snapshot from one walk of `project_dir`, `hub.yaml`, and `recent.json`."""

    config: HubConfig
    repos: tuple[LocalRepo, ...]
    projects: tuple[str, ...]
    regions: tuple[str, ...]
    notes: tuple[str, ...]
    # Notes from parsing `hub.yaml` itself (subset of `notes`), for callers that
    # look up one agent rather than listing every local repo.
    config_notes: tuple[str, ...] = ()
    suggested_projects: tuple[str, ...] = ()

    def rows(self) -> list[dict[str, Any]]:
        """Local `agents-list/v1` rows, in discovery order."""
        return [repo.to_fleet_row() for repo in self.repos]

    def find(self, agent: str, repo: str | None = None) -> LocalRepo | None:
        """Pick the repo for `agent`; `repo` (a row's `repo` path) disambiguates same-name repos, else first wins."""
        if repo:
            for item in self.repos:
                if item.agent == agent and str(item.repo_folder) == repo:
                    return item
        for item in self.repos:
            if item.agent == agent:
                return item
        return None

    def local_repos(self) -> dict[str, Path]:
        """Each local agent's repo root, first one wins."""
        found: dict[str, Path] = {}
        for item in self.repos:
            found.setdefault(item.agent, item.root)
        return found

    def local_repo_folders(self) -> list[Path]:
        """Every local repo's root folder, keeping same-name repos apart."""
        seen: dict[tuple[str, str], Path] = {}
        for item in self.repos:
            seen[item.agent, str(item.repo_folder)] = item.root
        return list(seen.values())


@dataclass
class _ScanAccumulator:
    seen: set[Path] = field(default_factory=set)
    seen_agents: set[str] = field(default_factory=set)
    repos: list[LocalRepo] = field(default_factory=list)
    projects: list[str] = field(default_factory=list)
    regions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def scan_local_workspace(
    project_dir: Path | None = None,
    user_config_dir: Path | None = None,
) -> LocalWorkspace:
    """Scan `project_dir`, `hub.yaml`, and `recent.json` once into a `LocalWorkspace`."""
    start = project_dir if project_dir is not None else Path.cwd()
    config_dir = (
        user_config_dir if user_config_dir is not None else _paths.user_config_root()
    )

    acc = _ScanAccumulator()
    config_notes: list[str] = []
    config = read_hub_config(config_dir, config_notes)
    acc.notes.extend(config_notes)

    current = find_project_root(start)
    if current is not None:
        _add_local_repo(current, acc)
    elif start.resolve() != Path.home().resolve():
        for sub_root in find_sub_manifest_roots(start):
            _add_local_repo(sub_root, acc)
        _add_discovered_agents(start, acc)

    sources: list[tuple[str, str, bool]] = [
        (e, HUB_CONFIG_FILE, False) for e in config.agents
    ]
    sources.extend(_auto_learned_sources())
    for entry, source, dedupe_agent in sources:
        path = Path(entry).expanduser()
        if not path.is_absolute():
            path = config_dir / path
        if not path.is_dir():
            if source != SESSION_REPO_FILE:
                acc.notes.append(f"Skipped {entry} from {source}: not found.")
            continue
        resolved_path = path.resolve()
        # The manifest must be at or under the entry itself: a parent's manifest
        # would list, and trust, a repo the person never named.
        root = find_project_root(resolved_path)
        if root is not None and root.resolve() == resolved_path:
            _add_local_repo(root, acc, dedupe_agent=dedupe_agent)
            continue
        sub_roots = find_sub_manifest_roots(resolved_path)
        for sub_root in sub_roots:
            _add_local_repo(sub_root, acc, dedupe_agent=dedupe_agent)
        found_adk = _add_discovered_agents(
            resolved_path, acc, allow_parent=False, dedupe_agent=dedupe_agent
        )
        if not sub_roots and not found_adk and source != SESSION_REPO_FILE:
            acc.notes.append(f"Skipped {entry} from {source}: no {MANIFEST_RELPATH}.")

    return LocalWorkspace(
        config=config,
        repos=tuple(acc.repos),
        projects=tuple(_dedupe([*config.projects, *acc.projects])),
        regions=tuple(_dedupe(acc.regions)),
        notes=tuple(acc.notes),
        config_notes=tuple(config_notes),
        suggested_projects=tuple(_dedupe(acc.projects)),
    )


def has_project_extensions(repo: Path) -> bool:
    """Whether the repo has a root extension manifest or a project pins file."""
    # A bare extensions/ folder loads nothing without a pins file.
    return any(
        (repo / name).exists()
        for name in (EXTENSION_FILE, EXTENSIONS_RELPATH, EXTENSIONS_FILE)
    )


def is_temp_path(path: Path) -> bool:
    """Whether `path` lives inside an OS temporary directory."""
    roots = _os_temp_roots() if _TEMP_ROOTS is None else _TEMP_ROOTS
    if not roots:
        return False
    expanded = path.expanduser()
    resolved = _safe_resolve(expanded)
    targets = (expanded, resolved) if resolved is not None else (expanded,)
    return any(
        target == root or target.is_relative_to(root)
        for target in targets
        for root in roots
    )


def recent_path() -> Path:
    return _paths.user_cache_root() / "hub" / RECENT_FILE


def session_repo_path() -> Path:
    return _paths.user_cache_root() / "hub" / SESSION_REPO_FILE


def session_repo() -> str | None:
    """The active ephemeral launch folder (for temp-dir `ui`/`hub serve` runs), or None."""
    entry = _session_repo_entry()
    return entry[1] if entry is not None else None


def clear_session_repo() -> None:
    """Remove the ephemeral launch repo file, if present."""
    with contextlib.suppress(OSError):
        session_repo_path().unlink(missing_ok=True)


def register_launch_repo(repo: Path) -> None:
    """Register `repo` for an explicit ACC launch (`ui`, `hub serve`, `create`, `eval`).

    Permanent folders are persisted to `recent.json`; folders inside OS
    temporary directories go only to the single-slot ephemeral
    `session_repo.json` so they work for the current session without polluting
    `recent.json`.
    """
    if is_temp_path(repo):
        if not _is_existing_dir(repo):
            return
        path = session_repo_path()
        try:
            with _locked(path):
                _write_json_atomic(
                    path,
                    {"path": str(repo), "last_seen": datetime.now(UTC).isoformat()},
                )
        except OSError as e:
            logger.warning("Could not record session repo %s in %s: %s", repo, path, e)
        return
    add_recent_repo(repo)


def recent_repos() -> list[str]:
    """Repos in `recent.json`, most recently active first; none on the team instance or when unreadable."""
    return [repo_str for _, _, repo_str in _recent_repo_entries()]


def auto_learned_repos() -> list[str]:
    """Active ephemeral session repo and `recent.json` paths, ordered most recently active first."""
    return [repo_str for repo_str, _, _ in _auto_learned_sources()]


def add_recent_repo(repo: Path, seen: str | None = None) -> None:
    """Record `repo` in `recent.json` as a command run there would (shape: #915).

    `seen` is the `last_seen` to store (a record's `ts`); default now.
    Paths inside OS temporary directories and missing folders are never
    persisted, and dead/temp entries already in `recent.json` are pruned.
    """
    if is_temp_path(repo) or not _is_existing_dir(repo):
        return
    path = recent_path()
    repo_str = str(repo)
    repo_resolved = _safe_resolve(repo)
    try:
        with _locked(path):
            try:
                listed = [
                    r
                    for r in json.loads(path.read_text(encoding="utf-8"))["repos"]
                    if isinstance(r, dict)
                ]
            except (OSError, ValueError, KeyError, TypeError):
                listed = []
            repos = [
                r
                for r in listed
                if not _same_path(r.get("path"), repo_str, repo_resolved)
                and _keep_recent_entry(r)
            ]
            seen = seen or datetime.now(UTC).isoformat()
            new_ts = _parse_recent_ts(seen)
            for r in listed:  # an older record never moves `last_seen` back
                if not _same_path(r.get("path"), repo_str, repo_resolved):
                    continue
                existing_ts = _parse_recent_ts(r.get("last_seen"))
                if (
                    existing_ts is not None
                    and new_ts is not None
                    and existing_ts > new_ts
                ):
                    seen = r["last_seen"]
                    new_ts = existing_ts
            repos.append({"path": repo_str, "last_seen": seen})
            _write_json_atomic(path, {"repos": repos})
    except OSError as e:
        logger.warning("Could not record %s in %s: %s", repo, path, e)


def prune_recent_repos(max_age: timedelta, now: datetime | None = None) -> None:
    """Drop `recent.json` entries whose folder is gone, in an OS temp dir, or older than `max_age`."""
    path = recent_path()
    if not path.is_file():
        return
    cutoff = (now or datetime.now(UTC)) - max_age
    try:
        with _locked(path):
            try:
                repos = json.loads(path.read_text(encoding="utf-8"))["repos"]
            except (OSError, ValueError, KeyError, TypeError):
                return
            if not isinstance(repos, list):
                return

            def keep(entry: Any) -> bool:
                if not isinstance(entry, dict) or not _keep_recent_entry(entry):
                    return False
                seen = _parse_recent_ts(entry.get("last_seen"))
                return seen is not None and seen >= cutoff

            kept = [e for e in repos if keep(e)]
            if len(kept) == len(repos):
                return
            _write_json_atomic(path, {"repos": kept})
    except OSError as e:
        logger.warning("Could not prune %s: %s", path, e)


def recent_repo_for_dir(cwd: Path) -> Path | None:
    """The folder to record in `recent.json` for `cwd`, or None when `cwd` holds no agents."""
    root = find_project_root(cwd)
    if root is not None:
        return root.resolve()
    resolved = cwd.resolve()
    home = Path.home().resolve()
    # A folder above $HOME (`/`, `/home`) would list, and rescan, every agent under it.
    if resolved == home or resolved in home.parents:
        return None
    for folder in (resolved, resolved.parent):
        if folder != home and _is_py_agent_dir(folder):
            return folder
    discovered = discover_adk_agents(resolved)
    subs = find_sub_manifest_roots(resolved)
    if len(discovered) == 1 and not subs:
        return discovered[0].display_root.resolve()
    if len(subs) == 1 and not discovered:
        return subs[0]
    if discovered or subs:
        return resolved
    return None


def read_hub_yaml(
    user_config_dir: Path,
    notes: list[str] | None = None,
    *,
    error_prefix: str = "Ignored",
) -> Mapping[str, Any]:
    """Read `<user_config_dir>/hub.yaml` as a mapping; missing or bad files return `{}`."""
    path = user_config_dir / HUB_CONFIG_FILE
    try:
        if not path.is_file():
            return {}
    except OSError:
        return {}
    try:
        data = yaml.load(
            path.read_text(encoding="utf-8"),
            Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader),
        )
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        if notes is not None:
            notes.append(f"{error_prefix} {path}: {_first_line(e)}")
        return {}
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        if notes is not None:
            notes.append(
                f"{error_prefix} {path}: expected a mapping with agents: and projects:."
            )
        return {}
    return data


def disabled_sources_from_mapping(data: Mapping[str, Any]) -> frozenset[str]:
    """Disabled source ids from `hub.yaml`.

    Canonical key is `sources.disabled: [<id>, ...]`. Legacy `sources.off`
    (including PyYAML 1.1 unquoted `off:` parsed as `False`) and
    `signals.sources.<id>.enabled: false` are honored as aliases.
    """
    disabled: set[str] = set()
    sources_cfg = data.get("sources")
    if isinstance(sources_cfg, Mapping):
        for key in ("disabled", "off", False):
            raw_list = sources_cfg.get(key)
            if isinstance(raw_list, list):
                disabled.update(
                    item.strip()
                    for item in raw_list
                    if isinstance(item, str) and item.strip()
                )
    signals_cfg = data.get("signals")
    if isinstance(signals_cfg, Mapping):
        sig_sources = signals_cfg.get("sources")
        if isinstance(sig_sources, Mapping):
            for source_id, entry in sig_sources.items():
                if (
                    isinstance(source_id, str)
                    and source_id.strip()
                    and isinstance(entry, Mapping)
                    and entry.get("enabled") is False
                ):
                    disabled.add(source_id.strip())
    return frozenset(disabled)


def read_hub_config(user_config_dir: Path, notes: list[str]) -> HubConfig:
    """Read `hub.yaml`; a missing file is an empty config, a bad one adds a note."""
    path = user_config_dir / HUB_CONFIG_FILE
    data = read_hub_yaml(user_config_dir, notes)
    if not data:
        return HubConfig()
    if REGIONS_KEY in data:
        notes.append(
            f"Ignored {REGIONS_KEY}: in {path}: ACC reads every region your repos and "
            "records name, plus global, and filters by region in the list."
        )
    if EVAL_SOURCES_KEY in data:
        notes.append(
            f"Ignored {EVAL_SOURCES_KEY}: in {path}: eval sources now live in catalog "
            "records; register them with `agents-cli hub add --local` or `--catalog-project P`."
        )
    raw_bp = data.get("billing_project")
    billing_project = (
        raw_bp.strip() if isinstance(raw_bp, str) and raw_bp.strip() else None
    )
    return HubConfig(
        agents=_string_list(data, "agents", path, notes),
        projects=_string_list(data, "projects", path, notes),
        pinned_projects=_string_list(data, "pinned_projects", path, notes),
        recent_projects=_string_list(data, "recent_projects", path, notes),
        billing_project=billing_project,
        disabled_sources=disabled_sources_from_mapping(data),
        acc_auto_start=data.get("acc_auto_start") is not False,
    )


def set_active_projects(user_config_dir: Path, projects: Sequence[str]) -> None:
    """Set active `projects:` in hub.yaml, moving superseded projects to `recent_projects:`."""
    path = user_config_dir / HUB_CONFIG_FILE
    deduped = list(dict.fromkeys(projects))
    with _locked(path):
        data = _load_for_update(path)
        current = data.get("projects")
        prev_active = (
            [p for p in current if isinstance(p, str)]
            if isinstance(current, list)
            else []
        )
        prev_recent = data.get("recent_projects")
        prior_recent = (
            [p for p in prev_recent if isinstance(p, str)]
            if isinstance(prev_recent, list)
            else []
        )
        moved = [p for p in prev_active if p not in deduped]
        next_recent = list(
            dict.fromkeys(
                [
                    *moved,
                    *(p for p in prior_recent if p not in deduped),
                ]
            )
        )[:RECENT_PROJECTS_LIMIT]
        data["projects"] = deduped
        if next_recent:
            data["recent_projects"] = next_recent
        else:
            data.pop("recent_projects", None)
        _write_yaml_atomic(path, data)


def set_home_project(user_config_dir: Path, project: str) -> None:
    """Make `project` the first of hub.yaml's projects, keeping every other key and project."""
    path = user_config_dir / HUB_CONFIG_FILE
    with _locked(path):
        data = _load_for_update(path)
        current = data.get("projects")
        others = (
            [p for p in current if isinstance(p, str) and p != project]
            if isinstance(current, list)
            else []
        )
        data["projects"] = [project, *others]
        _write_yaml_atomic(path, data)


def set_pinned_projects(user_config_dir: Path, projects: Sequence[str]) -> None:
    """Persist `pinned_projects:` in hub.yaml, keeping every other key."""
    path = user_config_dir / HUB_CONFIG_FILE
    deduped = list(dict.fromkeys(projects))
    with _locked(path):
        data = _load_for_update(path)
        if deduped:
            data["pinned_projects"] = deduped
        else:
            data.pop("pinned_projects", None)
        _write_yaml_atomic(path, data)


def add_home_project(user_config_dir: Path, project: str) -> bool:
    """Append `project` to `projects:` in hub.yaml, keeping every other key and order. False if already there."""
    path = user_config_dir / HUB_CONFIG_FILE
    with _locked(path):
        data = _load_for_update(path)
        current = data.get("projects")
        if current is None:
            entries: list[Any] = []
        elif isinstance(current, list):
            entries = current
        else:
            raise click.ClickException(
                f"Cannot update {path}: projects: must be a list of project ids."
            )
        if any(isinstance(p, str) and p == project for p in entries):
            return False
        data["projects"] = [*entries, project]
        _write_yaml_atomic(path, data)
        return True


def remember_home_projects(
    projects: Sequence[str],
    *,
    user_config_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    warn_prefix: str = "Could not add",
) -> list[str]:
    """Append `projects` to local hub.yaml, skipping on remote host or CI runners."""
    from google.agents.cli._coding_agent import is_ci

    env_vars = os.environ if environ is None else environ
    # A remote team instance or CI runner has no local ACC to show projects in.
    if env_vars.get(HOST_ENV) == "remote" or (user_config_dir is None and is_ci()):
        return []
    config_dir = (
        user_config_dir if user_config_dir is not None else _paths.user_config_root()
    )
    added: list[str] = []
    for project in dict.fromkeys(p for p in projects if p):
        try:
            if add_home_project(config_dir, project):
                added.append(project)
        except Exception as e:
            logger.warning(
                "%s %s to hub.yaml: %s",
                warn_prefix,
                project,
                getattr(e, "message", None) or str(e),
            )
    return added


def is_eval_source(extension: object, results: object) -> bool:
    """Whether `extension` is an extension name and `results` a `gs://` bucket and optional folder."""
    return (
        isinstance(extension, str)
        and extension not in _CORE_TARGETS
        and bool(_EXTENSION_TARGET.fullmatch(extension))
        and isinstance(results, str)
        and bool(_RESULTS.fullmatch(results))
    )


def parse_eval_sources(
    raw: Any, where: str, notes: list[str]
) -> dict[str, dict[str, str]]:
    """Eval sources as agent -> extension -> `gs://` location; a bad entry is a note naming `where`."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        notes.append(
            f"Ignored {where}: expected AGENT: {{EXTENSION: gs://BUCKET/FOLDER}}."
        )
        return {}
    found: dict[str, dict[str, str]] = {}
    for agent, sources in raw.items():
        if not isinstance(sources, Mapping):
            sources = {None: None}
        for extension, results in sources.items():
            if (
                isinstance(agent, str)
                and _AGENT_NAME.fullmatch(agent)
                and is_eval_source(extension, results)
            ):
                found.setdefault(agent, {})[str(extension)] = str(results)
                continue
            notes.append(
                f"Ignored the eval source {extension} of {agent} in {where}: use "
                "AGENT: {EXTENSION: gs://BUCKET/FOLDER}, with a lowercase extension "
                "name and a folder of letters, digits, '.', '_' or '-'."
            )
    return found


def is_listed(user_config_dir: Path, repo: Path) -> bool:
    """Whether hub.yaml already lists `repo` under `agents:`."""
    target = repo.resolve()
    for entry in read_hub_config(user_config_dir, []).agents:
        listed = Path(entry).expanduser()
        if not listed.is_absolute():
            listed = user_config_dir / listed
        if listed.resolve() == target:
            return True
    return False


def add_agent_path(user_config_dir: Path, repo: Path) -> bool:
    """Add `repo` to `agents:` in hub.yaml, keeping every other key. False if it was already there."""
    path = user_config_dir / HUB_CONFIG_FILE
    with _locked(path):
        data = _load_for_update(path)
        entries = data.get("agents")
        if entries is None:
            entries = []
        if not isinstance(entries, list):
            raise click.ClickException(
                f"Cannot update {path}: agents: must be a list of paths."
            )
        target = repo.resolve()
        for entry in entries:
            existing = Path(str(entry)).expanduser()
            if not existing.is_absolute():
                existing = user_config_dir / existing
            if existing.resolve() == target:
                return False
        data["agents"] = [*entries, str(target)]
        _write_yaml_atomic(path, data)
        return True


# --- Unmanifested ADK and sub-manifest discovery -----------------------------


def _sanitize_project_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-_")
    if not cleaned:
        return "adk-agent"
    if not cleaned[0].isalpha():
        cleaned = f"agent-{cleaned}"
    return cleaned[:128]


def _read_repo_text(path: Path, limit: int = MAX_PYPROJECT_BYTES) -> str | None:
    try:
        return read_repo_bytes(path, limit).decode("utf-8", errors="ignore")
    except (OSError, RepoFileRefused):
        return None


def _read_pyproject_data(root: Path) -> Mapping[str, Any] | None:
    try:
        data = tomllib.loads(
            read_repo_bytes(root / "pyproject.toml", MAX_PYPROJECT_BYTES).decode("utf-8")
        )
    except (OSError, RepoFileRefused, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    return data if isinstance(data, Mapping) else None


def _read_pyproject_name(root: Path) -> str | None:
    data = _read_pyproject_data(root)
    if data is None:
        return None
    project = data.get("project")
    if isinstance(project, Mapping):
        name = project.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _has_legacy_pyproject_config(root: Path) -> bool:
    data = _read_pyproject_data(root)
    if data is None:
        return False
    tool = data.get("tool")
    return isinstance(tool, Mapping) and "agents-cli" in tool


def _is_py_agent_dir(candidate: Path) -> bool:
    if not candidate.is_dir():
        return False
    if any((candidate / marker).is_file() for marker in _PY_AGENT_MARKERS):
        return True
    text = _read_repo_text(candidate / "__init__.py")
    return text is not None and bool(_ROOT_AGENT_RE.search(text))


def _has_own_manifest(directory: Path) -> bool:
    """True when `directory` itself has `.agents-cli/manifest.yaml`, legacy root manifest, or `[tool.agents-cli]`."""
    if has_manifest(directory):
        return True
    return _has_legacy_pyproject_config(directory)


def find_sub_manifest_roots(start: Path, *, max_depth: int = 3) -> list[Path]:
    """Return subdirectory roots under `start` that carry an agents-cli manifest."""
    try:
        resolved = start.resolve()
        if not resolved.is_dir():
            return []
    except OSError:
        return []

    found: list[Path] = []

    def _walk(current: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            children = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for child in children:
            if child.name.startswith(".") or child.name in _SUB_MANIFEST_SKIP_DIRS:
                continue
            try:
                if not child.is_dir():
                    continue
            except OSError:
                continue
            if _has_own_manifest(child):
                found.append(child.resolve())
                continue
            _walk(child, depth + 1)

    _walk(resolved, 1)
    return found


def _child_py_agent_dirs(folder: Path) -> list[Path]:
    try:
        children = sorted(folder.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    result: list[Path] = []
    for child in children:
        if child.name.startswith(".") or child.name in _IGNORED_DIRS:
            continue
        if not child.is_dir():
            continue
        if _has_own_manifest(child):
            continue
        if _is_py_agent_dir(child):
            result.append(child)
    return result


def _is_go_adk_dir(directory: Path) -> bool:
    mod_text = _read_repo_text(directory / "go.mod")
    return mod_text is not None and "google.golang.org/adk" in mod_text


def _has_gradle_manifest(directory: Path) -> bool:
    return (directory / "build.gradle.kts").is_file() or (
        directory / "build.gradle"
    ).is_file()


def _is_kotlin_adk_dir(directory: Path) -> bool:
    if not _has_gradle_manifest(directory):
        return False
    for rel in ("build.gradle.kts", "build.gradle", "gradle/libs.versions.toml"):
        text = _read_repo_text(directory / rel)
        if text is not None and "google-adk-kotlin" in text:
            return True
    return False


def _is_java_adk_dir(directory: Path) -> bool:
    if not _has_gradle_manifest(directory) or _is_kotlin_adk_dir(directory):
        return False
    for rel in ("build.gradle.kts", "build.gradle", "gradle/libs.versions.toml"):
        text = _read_repo_text(directory / rel)
        if text is not None and "com.google.adk" in text and "google-adk" in text:
            return True
    return False


def _read_package_json(directory: Path) -> dict[str, Any] | None:
    text = _read_repo_text(directory / "package.json")
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _is_ts_adk_dir(directory: Path) -> bool:
    data = _read_package_json(directory)
    if data is None:
        return False
    for section in ("dependencies", "devDependencies"):
        deps = data.get(section)
        if isinstance(deps, Mapping) and (
            "@google/adk" in deps or "@google/adk-devtools" in deps
        ):
            return True
    return False


def _discover_non_python_adk_dir(directory: Path) -> DiscoveredAdkAgent | None:
    """Return a `DiscoveredAdkAgent` when `directory` is a bare Go/Kotlin/Java/TS ADK project."""
    resolved = directory.resolve()
    if _is_go_adk_dir(directory):
        agent_dir = "agent" if (directory / "agent").is_dir() else "."
        return DiscoveredAdkAgent(
            agent=_sanitize_project_name(directory.name),
            project_root=resolved,
            agent_directory=agent_dir,
            language="go",
            framework=DEFAULT_FRAMEWORK,
            display_root=resolved,
        )
    if _is_kotlin_adk_dir(directory):
        agent_dir = (
            "src/main/kotlin" if (directory / "src" / "main" / "kotlin").is_dir() else "."
        )
        return DiscoveredAdkAgent(
            agent=_sanitize_project_name(directory.name),
            project_root=resolved,
            agent_directory=agent_dir,
            language="kotlin",
            framework=DEFAULT_FRAMEWORK,
            display_root=resolved,
        )
    if _is_java_adk_dir(directory):
        agent_dir = (
            "src/main/java" if (directory / "src" / "main" / "java").is_dir() else "."
        )
        return DiscoveredAdkAgent(
            agent=_sanitize_project_name(directory.name),
            project_root=resolved,
            agent_directory=agent_dir,
            language="java",
            framework=DEFAULT_FRAMEWORK,
            display_root=resolved,
        )
    if _is_ts_adk_dir(directory):
        pkg = _read_package_json(directory) or {}
        raw_name = (
            pkg["name"].strip()
            if isinstance(pkg.get("name"), str) and pkg["name"].strip()
            else directory.name
        )
        # Scoped npm names (`@org/my-agent`) reduce to their package stem.
        if "/" in raw_name:
            raw_name = raw_name.rsplit("/", 1)[-1]
        agent_dir = (
            "app"
            if (directory / "app").is_dir()
            else ("src" if (directory / "src").is_dir() else ".")
        )
        return DiscoveredAdkAgent(
            agent=_sanitize_project_name(raw_name),
            project_root=resolved,
            agent_directory=agent_dir,
            language="typescript",
            framework=DEFAULT_FRAMEWORK,
            display_root=resolved,
        )
    return None


def _unique_agent_name(candidate: str, fallback: str, seen: set[str]) -> str:
    name = _sanitize_project_name(candidate)
    if name in seen:
        name = _sanitize_project_name(fallback)
    base = name
    counter = 2
    while name in seen:
        name = f"{base}-{counter}"
        counter += 1
    seen.add(name)
    return name


def _detect_python_framework(agent_dir: Path) -> str:
    """Return an optional internal framework label for `agent_dir`, else `DEFAULT_FRAMEWORK`."""
    internal = _internal_loader.load_internal()
    if internal is not None:
        detected = internal.detect_python_framework(agent_dir)
        if detected:
            return detected
    return DEFAULT_FRAMEWORK


def discover_adk_agents(
    start: Path, *, allow_parent: bool = True
) -> list[DiscoveredAdkAgent]:
    """Discover all ADK agents in `start` (single-agent or multi-agent directory).

    A folder of agents also lists its nested agent folders the way `adk web`
    does (`_nested_adk_agents`), so an agent at `start/group/my_agent/agent.py`
    shows as `group.my_agent`. A project or agent folder stays one agent.
    """
    top = _discover_top_level_adk_agents(start, allow_parent=allow_parent)
    try:
        resolved = start.resolve()
    except OSError:
        return top
    if (
        not resolved.is_dir()
        or _is_py_agent_dir(resolved)
        or _discover_non_python_adk_dir(resolved) is not None
    ):
        return top
    if any(item.display_root.resolve() == resolved for item in top):
        return top
    nested = _nested_adk_agents(resolved, top)
    if not nested:
        return top
    return sorted([*top, *nested], key=lambda d: d.agent)


def _nested_adk_agents(
    start: Path, top: list[DiscoveredAdkAgent]
) -> list[DiscoveredAdkAgent]:
    """Agent folders two or more levels below `start`, as `adk web` lists them."""
    covered = {item.display_root.resolve() for item in top} | {
        (item.project_root / item.agent_directory).resolve() for item in top
    }
    seen = {item.agent for item in top}
    found: list[DiscoveredAdkAgent] = []
    for root, dirs, _ in os.walk(start):
        current = Path(root)
        depth = len(current.relative_to(start).parts)
        if depth >= _NESTED_AGENT_MAX_DEPTH:
            dirs[:] = []
        else:
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".")
                and d not in _NESTED_SKIP_DIRS
                and d not in _IGNORED_DIRS
            )
        if depth == 0:
            continue
        if _has_own_manifest(current):
            dirs[:] = []
            continue
        if depth < 2 or not any((current / m).is_file() for m in _NESTED_AGENT_MARKERS):
            continue
        resolved = current.resolve()
        if resolved in covered:
            continue
        parts = current.relative_to(start).parts
        name = ".".join(parts)
        if not _AGENT_NAME.fullmatch(name):
            name = ".".join(_sanitize_project_name(part) for part in parts)[:128]
        base, counter = name, 2
        while name in seen:
            name = f"{base}-{counter}"
            counter += 1
        seen.add(name)
        found.append(
            DiscoveredAdkAgent(
                agent=name,
                project_root=resolved.parent,
                agent_directory=resolved.name,
                language="python",
                framework=_detect_python_framework(resolved),
                display_root=resolved,
            )
        )
    return found


def _discover_top_level_adk_agents(
    start: Path, *, allow_parent: bool = True
) -> list[DiscoveredAdkAgent]:
    """The ADK agents `start` itself is or directly holds (single or multi-agent)."""
    try:
        resolved = start.resolve()
    except OSError:
        return []
    if not resolved.is_dir():
        return []

    sub_manifest_roots = set(find_sub_manifest_roots(resolved))
    py_children = _child_py_agent_dirs(resolved)

    # Also inspect child folders that are unmanifested single-agent ADK projects
    # (for example, <workspace>/<project>/app/agent.py).
    nested_single_projects: list[DiscoveredAdkAgent] = []
    try:
        all_children = sorted(resolved.iterdir(), key=lambda p: p.name)
    except OSError:
        all_children = []
    for child in all_children:
        if child.name.startswith(".") or child.name in _IGNORED_DIRS:
            continue
        if not child.is_dir() or _has_own_manifest(child):
            continue
        child_resolved = child.resolve()
        if any(
            m == child_resolved or child_resolved in m.parents for m in sub_manifest_roots
        ):
            continue
        if _is_py_agent_dir(child):
            continue
        non_py = _discover_non_python_adk_dir(child)
        if non_py is not None:
            nested_single_projects.append(non_py)
            continue
        grand_py = _child_py_agent_dirs(child)
        if len(grand_py) == 1 and (
            grand_py[0].name == "app"
            or (child / "pyproject.toml").is_file()
            or (child / "main.py").is_file()
        ):
            pkg = grand_py[0]
            raw_name = _read_pyproject_name(child) or child.name
            fw = _detect_python_framework(pkg)
            nested_single_projects.append(
                DiscoveredAdkAgent(
                    agent=_sanitize_project_name(raw_name),
                    project_root=child_resolved,
                    agent_directory=pkg.name,
                    language="python",
                    framework=fw,
                    display_root=child_resolved,
                )
            )

    if py_children or nested_single_projects:
        if (
            len(py_children) == 1
            and not nested_single_projects
            and not sub_manifest_roots
            and (
                py_children[0].name == "app"
                or (resolved / "pyproject.toml").is_file()
                or (resolved / "main.py").is_file()
            )
        ):
            child = py_children[0]
            raw_name = _read_pyproject_name(resolved) or resolved.name
            fw = _detect_python_framework(child)
            return [
                DiscoveredAdkAgent(
                    agent=_sanitize_project_name(raw_name),
                    project_root=resolved,
                    agent_directory=child.name,
                    language="python",
                    framework=fw,
                    display_root=resolved,
                )
            ]

        discovered: list[DiscoveredAdkAgent] = []
        seen_names: set[str] = set()
        for child in py_children:
            raw_name = (
                (_read_pyproject_name(resolved) or resolved.name)
                if child.name == "app"
                else child.name
            )
            agent_name = _unique_agent_name(raw_name, child.name, seen_names)
            fw = _detect_python_framework(child)
            discovered.append(
                DiscoveredAdkAgent(
                    agent=agent_name,
                    project_root=resolved,
                    agent_directory=child.name,
                    language="python",
                    framework=fw,
                    display_root=child,
                )
            )
        for item in nested_single_projects:
            agent_name = _unique_agent_name(
                item.agent, item.project_root.name, seen_names
            )
            discovered.append(
                DiscoveredAdkAgent(
                    agent=agent_name,
                    project_root=item.project_root,
                    agent_directory=item.agent_directory,
                    language=item.language,
                    framework=item.framework,
                    display_root=item.display_root,
                )
            )
        return sorted(discovered, key=lambda d: d.agent)

    if _is_py_agent_dir(resolved):
        parent = resolved.parent
        fw = _detect_python_framework(resolved)
        if (
            allow_parent
            and parent != resolved
            and parent.resolve() != Path.home().resolve()
            and not _has_own_manifest(parent)
        ):
            parent_children = _child_py_agent_dirs(parent)
            if len(parent_children) == 1 and (
                resolved.name == "app"
                or (parent / "pyproject.toml").is_file()
                or (parent / "main.py").is_file()
            ):
                raw_name = _read_pyproject_name(parent) or parent.name
                return [
                    DiscoveredAdkAgent(
                        agent=_sanitize_project_name(raw_name),
                        project_root=parent,
                        agent_directory=resolved.name,
                        language="python",
                        framework=fw,
                        display_root=parent,
                    )
                ]
        return [
            DiscoveredAdkAgent(
                agent=_sanitize_project_name(resolved.name),
                project_root=resolved,
                agent_directory=".",
                language="python",
                framework=fw,
                display_root=resolved,
            )
        ]

    non_py = _discover_non_python_adk_dir(resolved)
    if non_py is not None:
        return [non_py]

    return []


# --- Internal helpers --------------------------------------------------------


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold an exclusive lock on a file beside `path`, so two jobs' read-modify-write of it never interleave."""
    try:
        import fcntl
    except ImportError:  # Windows: no lock, the last writer wins as before.
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


_CACHED_OS_TEMP_ROOTS: tuple[tuple[str, ...], tuple[Path, ...]] | None = None


def _os_temp_roots() -> tuple[Path, ...]:
    """OS temporary directory roots (raw and symlink-resolved), memoized by env vars."""
    global _CACHED_OS_TEMP_ROOTS
    env_key = (
        tempfile.gettempdir(),
        os.environ.get("TMPDIR", ""),
        os.environ.get("TEMP", ""),
        os.environ.get("TMP", ""),
    )
    cached = _CACHED_OS_TEMP_ROOTS
    if cached is not None and cached[0] == env_key:
        return cached[1]
    candidates: list[str] = [env_key[0]]
    for val in env_key[1:]:
        if val:
            candidates.append(val)
    if os.name != "nt":
        candidates.extend(
            ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders")
        )
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in candidates:
        raw_path = Path(raw)
        for candidate in (raw_path, _safe_resolve(raw_path)):
            if candidate is not None and candidate not in seen:
                seen.add(candidate)
                roots.append(candidate)
    result = tuple(roots)
    _CACHED_OS_TEMP_ROOTS = (env_key, result)
    return result


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.resolve()
    except OSError:
        return None


def _is_existing_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _same_path(raw: object, target_str: str, target_resolved: Path | None) -> bool:
    if not isinstance(raw, str) or not raw:
        return False
    if raw == target_str:
        return True
    if target_resolved is None:
        return False
    return _safe_resolve(Path(raw)) == target_resolved


def _parse_recent_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _session_repo_entry() -> tuple[datetime, str] | None:
    if os.environ.get(HOST_ENV) == "remote":
        return None
    try:
        data: Any = json.loads(session_repo_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, Mapping):
        return None
    raw = data.get("path")
    if not isinstance(raw, str) or not raw or not _is_existing_dir(Path(raw)):
        return None
    ts = _parse_recent_ts(data.get("last_seen")) or datetime.min.replace(tzinfo=UTC)
    return ts, raw


def _recent_repo_entries() -> list[tuple[datetime, int, str]]:
    if os.environ.get(HOST_ENV) == "remote":
        return []
    try:
        raw_repos: Any = json.loads(recent_path().read_text(encoding="utf-8"))["repos"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    if not isinstance(raw_repos, list):
        return []
    entries: list[Any] = raw_repos
    floor = datetime.min.replace(tzinfo=UTC)
    valid: list[tuple[datetime, int, str]] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            continue
        item: Mapping[str, Any] = entry
        repo_str = item.get("path")
        if not isinstance(repo_str, str) or not repo_str:
            continue
        if is_temp_path(Path(repo_str)):
            continue
        ts = _parse_recent_ts(item.get("last_seen")) or floor
        valid.append((ts, idx, repo_str))
    valid.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return valid


def _auto_learned_sources() -> list[tuple[str, str, bool]]:
    """Active temp session repo and `recent.json` entries ordered most recently active first."""
    combined: list[tuple[datetime, int, int, str, str]] = [
        (ts, 0, idx, repo_str, RECENT_FILE)
        for ts, idx, repo_str in _recent_repo_entries()
    ]
    session_entry = _session_repo_entry()
    if session_entry is not None:
        ts, repo_str = session_entry
        combined.append((ts, 1, 0, repo_str, SESSION_REPO_FILE))
    combined.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [(repo_str, source, True) for _, _, _, repo_str, source in combined]


def _keep_recent_entry(entry: Mapping[str, Any]) -> bool:
    raw = entry.get("path")
    if not isinstance(raw, str) or not raw:
        return False
    candidate = Path(raw)
    return not is_temp_path(candidate) and _is_existing_dir(candidate)


def _write_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    staged = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text(json.dumps(dict(data)), encoding="utf-8")
        os.replace(staged, path)
    except OSError:
        staged.unlink(missing_ok=True)
        raise


def _write_yaml_atomic(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        staged.write_text(yaml.safe_dump(dict(data), sort_keys=False), encoding="utf-8")
        os.replace(staged, path)
    except OSError:
        staged.unlink(missing_ok=True)
        raise


def _load_for_update(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise click.ClickException(
            f"Cannot update {path}: {_first_line(e)}. Fix or remove the file."
        ) from e
    if loaded is not None and not isinstance(loaded, dict):
        raise click.ClickException(
            f"Cannot update {path}: expected a mapping with agents: and projects:."
        )
    return loaded or {}


def _string_list(
    data: Mapping[str, Any], key: str, path: Path, notes: list[str]
) -> tuple[str, ...]:
    value = data.get(key)
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        notes.append(f"Ignored {key}: in {path}: expected a list of strings.")
        return ()
    return tuple(value)


def _add_local_repo(
    root: Path, acc: _ScanAccumulator, *, dedupe_agent: bool = False
) -> None:
    resolved = root.resolve()
    if resolved in acc.seen:
        return
    acc.seen.add(resolved)
    try:
        cfg = read_project_config(str(resolved))
    except (click.ClickException, yaml.YAMLError, OSError) as e:
        acc.notes.append(f"Skipped {_display_path(resolved)}: {_first_line(e)}")
        return
    agent = cfg.project_name or resolved.name
    if dedupe_agent and agent in acc.seen_agents:
        return
    acc.seen_agents.add(agent)
    meta = _read_metadata(resolved)
    acc.projects.extend(_manifest_projects(cfg, meta))
    acc.regions.extend(_manifest_regions(cfg, meta))
    acc.repos.append(
        _build_local_repo(
            agent=agent,
            root=resolved,
            repo_folder=resolved,
            cfg=cfg,
            manifested=True,
            meta=meta,
        )
    )


def _add_discovered_agents(
    start: Path,
    acc: _ScanAccumulator,
    *,
    allow_parent: bool = True,
    dedupe_agent: bool = False,
) -> bool:
    discovered = discover_adk_agents(start, allow_parent=allow_parent)
    if not discovered:
        return False
    for item in discovered:
        seen_key = item.display_root.resolve()
        if seen_key in acc.seen:
            continue
        acc.seen.add(seen_key)
        if dedupe_agent and item.agent in acc.seen_agents:
            continue
        acc.seen_agents.add(item.agent)
        cfg = ProjectConfig(
            project_name=item.agent,
            agent_directory=item.agent_directory,
            raw_language=item.language,
            framework=item.framework,
        )
        seen_meta = _read_metadata(seen_key)
        root_meta = (
            _read_metadata(item.project_root) if item.project_root != seen_key else {}
        )
        if _first_str(seen_meta, _RESOURCE_KEYS):
            meta = seen_meta
        elif _first_str(root_meta, _RESOURCE_KEYS):
            meta = root_meta
        else:
            meta = seen_meta or root_meta
        acc.projects.extend(_manifest_projects(cfg, meta))
        acc.regions.extend(_manifest_regions(cfg, meta))
        acc.repos.append(
            _build_local_repo(
                agent=item.agent,
                root=item.project_root,
                repo_folder=seen_key,
                cfg=cfg,
                manifested=False,
                meta=meta,
            )
        )
    return True


def _build_local_repo(
    *,
    agent: str,
    root: Path,
    repo_folder: Path,
    cfg: ProjectConfig,
    manifested: bool,
    meta: Mapping[str, Any],
) -> LocalRepo:
    return LocalRepo(
        agent=agent,
        root=root,
        repo_folder=repo_folder,
        display_path=_display_path(repo_folder),
        config=cfg,
        manifested=manifested,
        service_name=resolve_service_name(cfg, None),
        metadata_resource=_first_str(meta, _RESOURCE_KEYS),
        metadata_project=_first_str(meta, ("project", "gcp_project")),
        metadata_region=_first_str(meta, ("region", "location")),
        metadata_service=_first_str(meta, ("service_name", "service")),
        metadata_target=_first_str(meta, ("target", "deployment_target")),
    )


def _read_metadata(root: Path) -> dict[str, Any]:
    meta_path = resolve_deployment_metadata_path(root)
    if meta_path is None:
        return {}
    try:
        data = json.loads(read_repo_bytes(meta_path))
    except (
        OSError,
        RepoFileRefused,
        UnicodeDecodeError,
        json.JSONDecodeError,
        RecursionError,
    ):
        return {}
    return data if isinstance(data, dict) else {}


def _first_str(data: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    for key in keys:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _manifest_projects(cfg: ProjectConfig, meta: Mapping[str, Any]) -> list[str]:
    """Projects a repo names: its home project, its environments' projects, its deploys'."""
    found = [cfg.home_project]
    found += [str(env.get("project") or "") for env in cfg.environments.values()]
    for key in _RESOURCE_KEYS:
        match = _RESOURCE_PROJECT.match(str(meta.get(key) or ""))
        if match:
            found.append(match.group(1))
    # A project number names no bucket, so only ids are catalog homes.
    return [p for p in found if p and not p.isdigit()]


def _manifest_regions(cfg: ProjectConfig, meta: Mapping[str, Any]) -> list[str]:
    """Regions a repo names: its region, its environments' regions, its deploys'."""
    found = [cfg.region]
    found += [str(env.get("region") or "") for env in cfg.environments.values()]
    for key in _RESOURCE_KEYS:
        match = _RESOURCE_LOCATION.match(str(meta.get(key) or ""))
        if match:
            found.append(match.group(1))
    return [r for r in found if r and _LOCATION.fullmatch(r)]


def _dedupe(items: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _display_path(path: Path) -> str:
    home = Path.home().resolve()
    if path.is_relative_to(home):
        return str(Path("~") / path.relative_to(home))
    return str(path)


def _first_line(error: BaseException) -> str:
    message = error.message if isinstance(error, click.ClickException) else str(error)
    return message.strip().splitlines()[0] if message.strip() else type(error).__name__
