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

"""Per-person cached fleet snapshot shared across `/agents`, `/fleet/metrics`, and `/signals`.

A Builder Home page load calls `/agents`, `/fleet/metrics`, and `/signals` at
once. Without a shared snapshot, each route independently lists the fleet
(`agents_listing`) and `fleet_metrics` resolves each deployment twice (once for
Cloud Monitoring and again inside `deployment_trace_series`).

`HubCache` (`hub/cache.py`) keeps one `FleetSnapshot` per person and scope under
the hub's `CATALOG` freshness and stale-while-revalidate rules, with single-flight
coalescing so concurrent requests share one listing. Each `FleetSnapshot` also
caches resolved deployment coordinates with per-deployment single-flight so
each deployment is resolved at most once per snapshot.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.agents.cli._credentials import current_person
from google.agents.cli.hub.freshness import CATALOG, Freshness

if TYPE_CHECKING:
    from google.agents.cli._local_repos import LocalRepo, LocalWorkspace
    from google.agents.cli.deployments._gcp import (
        ExtensionDeployment,
        ResolvedDeployment,
    )

logger = logging.getLogger(__name__)

# Path to a short-lived 0o600 JSON snapshot handed to one child process.
FLEET_SNAPSHOT_ENV = "ACC_FLEET_SNAPSHOT_FILE"
SNAPSHOT_FRESHNESS = CATALOG
UNLISTED_SNAPSHOT_FRESHNESS = CATALOG.lasting(300)

DeploymentKey = tuple[str, str, str | None, str | None]


@dataclass(frozen=True)
class SnapshotKey:
    """Per-person cache key for one fleet snapshot."""

    person: str
    cwd: Path
    project: str | None = None
    projects: tuple[str, ...] = ()
    include_all: bool = False
    include_unlisted: bool = False
    include_extensions: bool = True
    with_lifecycle: bool = False


def _normalize_projects(
    projects: Sequence[str] | None, fallback_project: str | None
) -> tuple[str, ...]:
    items = [p.strip() for p in projects if p and p.strip()] if projects else []
    if not items and fallback_project and fallback_project.strip():
        items = [fallback_project.strip()]
    return tuple(sorted(set(items)))


def snapshot_key(
    *,
    cwd: Path,
    project: str | None = None,
    projects: Sequence[str] | None = None,
    include_all: bool = False,
    include_unlisted: bool = False,
    include_extensions: bool = True,
    with_lifecycle: bool = False,
    person: str | None = None,
) -> SnapshotKey:
    """Build a normalized `SnapshotKey` for the current person.

    `project` only affects unlisted/all listings (`remote.py`), so it is
    normalized to `None` for the canonical fleet snapshot; `/agents`,
    `/fleet/metrics`, and `/signals` then map to the exact same key even when
    only some pass `--project` / `GOOGLE_CLOUD_PROJECT`. Explicit multi-project
    sets keep a sorted, deduplicated `projects` tuple for isolation.
    """
    who = person
    if who is None:
        signed_in = current_person()
        who = signed_in.email if signed_in is not None else ""
    explicit_projects = _normalize_projects(projects, None)
    scoped_projects = explicit_projects or (
        _normalize_projects(None, project) if (include_all or include_unlisted) else ()
    )
    effective_project = (
        project
        if (include_all or include_unlisted)
        else (
            explicit_projects[0]
            if len(explicit_projects) == 1
            else (",".join(explicit_projects) if explicit_projects else None)
        )
    )
    return SnapshotKey(
        person=who,
        cwd=cwd,
        project=effective_project,
        projects=scoped_projects,
        include_all=include_all,
        include_unlisted=include_unlisted,
        include_extensions=include_extensions,
        with_lifecycle=with_lifecycle,
    )


def freshness_for(key: SnapshotKey) -> Freshness:
    """The freshness policy governing `key` (`CATALOG`, or 300s for unlisted/all)."""
    if key.include_all or key.include_unlisted:
        return UNLISTED_SNAPSHOT_FRESHNESS
    return SNAPSHOT_FRESHNESS


class FleetSnapshot:
    """One cached fleet snapshot: the `agents-list/v1` document plus resolved deployment locations."""

    def __init__(
        self,
        listing: Mapping[str, Any],
        *,
        include_extensions: bool = True,
        started_at: float = 0.0,
    ) -> None:
        self._listing = dict(listing)
        self.include_extensions = include_extensions
        self.started_at = started_at
        self._lock = threading.Lock()
        self._deployments: dict[
            DeploymentKey, ResolvedDeployment | ExtensionDeployment
        ] = {}
        self._resolving: dict[
            DeploymentKey, Future[ResolvedDeployment | ExtensionDeployment]
        ] = {}
        self._workspaces: dict[tuple[str | None, str | None], LocalWorkspace] = {}
        self._scanning_workspaces: dict[
            tuple[str | None, str | None], Future[LocalWorkspace]
        ] = {}

    @property
    def listing(self) -> dict[str, Any]:
        """The `agents-list/v1` document (shallow copy so callers cannot mutate the snapshot)."""
        return dict(self._listing)

    @property
    def rows(self) -> tuple[Mapping[str, Any], ...]:
        raw = self._listing.get("rows")
        if not isinstance(raw, list):
            return ()
        return tuple(r for r in raw if isinstance(r, Mapping))

    @property
    def notes(self) -> tuple[str, ...]:
        raw = self._listing.get("notes")
        if not isinstance(raw, list):
            return ()
        return tuple(str(n) for n in raw)

    def core_listing(self) -> dict[str, Any]:
        """The listing filtered to core (non-extension) rows, matching `extension_rows=False`."""
        if not self.include_extensions:
            return dict(self._listing)
        raw_rows = self._listing.get("rows")
        core_rows = (
            [
                r
                for r in raw_rows
                if not isinstance(r, Mapping) or r.get("extension") is None
            ]
            if isinstance(raw_rows, list)
            else []
        )
        return {**self._listing, "rows": core_rows}

    def resolve_deployment(
        self,
        agent: str,
        env: str,
        *,
        catalog_project: str | None,
        resource: str | None = None,
        loader: Callable[[], ResolvedDeployment | ExtensionDeployment],
    ) -> ResolvedDeployment | ExtensionDeployment:
        """Resolve `(agent, env, catalog_project, resource)` at most once for this snapshot (single-flight)."""
        dep_key: DeploymentKey = (agent, env, catalog_project, resource)
        with self._lock:
            cached = self._deployments.get(dep_key)
            if cached is not None:
                return cached
            pending = self._resolving.get(dep_key)
            mine = pending is None
            if pending is None:
                pending = self._resolving[dep_key] = Future()
        if not mine:
            return pending.result()
        try:
            resolved = loader()
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        else:
            with self._lock:
                self._deployments[dep_key] = resolved
            pending.set_result(resolved)
            return resolved
        finally:
            with self._lock:
                if self._resolving.get(dep_key) is pending:
                    del self._resolving[dep_key]

    def peek_deployment(
        self,
        agent: str,
        env: str,
        *,
        catalog_project: str | None,
        resource: str | None = None,
    ) -> ResolvedDeployment | ExtensionDeployment | None:
        """Return the already-resolved location for `(agent, env, catalog_project, resource)`, or None."""
        with self._lock:
            exact = self._deployments.get((agent, env, catalog_project, resource))
            if exact is not None or resource is None:
                return exact
            candidates = [
                resolved
                for (k_agent, k_env, k_proj, k_res), resolved in self._deployments.items()
                if k_agent == agent
                and k_env == env
                and k_proj == catalog_project
                and k_res is not None
            ]
        if not candidates:
            return None
        from google.agents.cli.deployments._gcp import (
            ResolvedDeployment,
            resource_key,
        )

        for resolved in candidates:
            if not isinstance(resolved, ResolvedDeployment):
                continue
            if resolved.resource == resource or resource_key(
                resolved.target, resolved.resource
            ) == resource_key(resolved.target, resource):
                return resolved
        return None

    def seed_deployments(
        self,
        entries: Mapping[DeploymentKey, ResolvedDeployment | ExtensionDeployment],
    ) -> None:
        """Pre-populate deployment resolutions learned during `agents_listing` (zero GCS GETs)."""
        if not entries:
            return
        with self._lock:
            for key, resolved in entries.items():
                self._deployments.setdefault(key, resolved)

    def seed_local_workspace(
        self,
        cwd: Path | None,
        user_config_dir: Path | None,
        workspace: LocalWorkspace,
    ) -> None:
        """Pre-populate `workspace` scanned during `agents_listing` so producers never re-walk."""
        ws_key = (
            str(cwd.resolve()) if cwd is not None else None,
            str(user_config_dir.resolve()) if user_config_dir is not None else None,
        )
        with self._lock:
            self._workspaces.setdefault(ws_key, workspace)

    def find_cached_local_repo(
        self, agent: str | None, cwd: Path | None = None
    ) -> tuple[LocalRepo, tuple[str, ...]] | None:
        """Return `(repo, config_notes)` for `agent` from any cached workspace, or None."""
        if agent is None:
            return None
        with self._lock:
            workspaces = tuple(self._workspaces.values())
        if not workspaces:
            return None
        repo_hint = str(cwd.resolve()) if cwd is not None else None
        for workspace in workspaces:
            repo = workspace.find(agent, repo_hint)
            if repo is not None:
                return repo, workspace.config_notes
        return None

    def find_cached_local_root(
        self, agent: str | None, cwd: Path | None = None
    ) -> tuple[Path, tuple[str, ...]] | None:
        """Return `(repo.root, config_notes)` for `agent` from any cached workspace, or None."""
        found = self.find_cached_local_repo(agent, cwd=cwd)
        if found is None:
            return None
        repo, config_notes = found
        return repo.root, config_notes

    def local_workspace(
        self,
        cwd: Path | None,
        user_config_dir: Path | None,
        *,
        loader: Callable[[], LocalWorkspace],
    ) -> LocalWorkspace:
        """Scan `(cwd, user_config_dir)` at most once for this snapshot (single-flight)."""
        ws_key = (
            str(cwd.resolve()) if cwd is not None else None,
            str(user_config_dir.resolve()) if user_config_dir is not None else None,
        )
        with self._lock:
            cached = self._workspaces.get(ws_key)
            if cached is not None:
                return cached
            pending = self._scanning_workspaces.get(ws_key)
            mine = pending is None
            if pending is None:
                pending = self._scanning_workspaces[ws_key] = Future()
        if not mine:
            return pending.result()
        try:
            scanned = loader()
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        else:
            with self._lock:
                self._workspaces[ws_key] = scanned
            pending.set_result(scanned)
            return scanned
        finally:
            with self._lock:
                if self._scanning_workspaces.get(ws_key) is pending:
                    del self._scanning_workspaces[ws_key]


_seeded_snapshot: contextvars.ContextVar[FleetSnapshot | None] = contextvars.ContextVar(
    "seeded_fleet_snapshot", default=None
)
_active_snapshot: contextvars.ContextVar[FleetSnapshot | None] = contextvars.ContextVar(
    "active_fleet_snapshot", default=None
)
WorkspaceLoader = Callable[[Path | None, Path | None], "LocalWorkspace"]
_active_workspace_loader: contextvars.ContextVar[WorkspaceLoader | None] = (
    contextvars.ContextVar("active_workspace_loader", default=None)
)


@contextlib.contextmanager
def active_fleet_snapshot(snapshot: FleetSnapshot | None) -> Iterator[None]:
    """Expose `snapshot` to nested deployment readers (such as `deployment_trace_series`) on this call."""
    reset = _active_snapshot.set(snapshot)
    try:
        yield
    finally:
        _active_snapshot.reset(reset)


def current_fleet_snapshot() -> FleetSnapshot | None:
    """The `FleetSnapshot` active for the current in-process fleet read, or None."""
    return _active_snapshot.get()


@contextlib.contextmanager
def active_workspace_loader(loader: WorkspaceLoader | None) -> Iterator[None]:
    """Expose a cached workspace loader for cold in-process reads when no `FleetSnapshot` is active."""
    reset = _active_workspace_loader.set(loader)
    try:
        yield
    finally:
        _active_workspace_loader.reset(reset)


def current_workspace_loader() -> WorkspaceLoader | None:
    """Return the active cached workspace loader, or None outside `InProcessFleet`."""
    return _active_workspace_loader.get()


@contextlib.contextmanager
def seeding_fleet_snapshot(snapshot: FleetSnapshot | None) -> Iterator[None]:
    """Hand `snapshot` to a child process started inside this block (same person only)."""
    reset = _seeded_snapshot.set(snapshot)
    try:
        yield
    finally:
        _seeded_snapshot.reset(reset)


def seeded_fleet_snapshot() -> FleetSnapshot | None:
    return _seeded_snapshot.get()


@contextlib.contextmanager
def fleet_snapshot_file() -> Iterator[dict[str, str]]:
    """Write the seeded snapshot to a 0o600 temp file for one child process, then remove it."""
    snapshot = seeded_fleet_snapshot()
    if snapshot is None:
        yield {}
        return
    fd, raw_path = tempfile.mkstemp(prefix="acc-fleet-snapshot-", suffix=".json")
    path = Path(raw_path)
    try:
        payload = {
            "include_extensions": snapshot.include_extensions,
            "listing": snapshot.listing,
        }
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        yield {FLEET_SNAPSHOT_ENV: str(path)}
    finally:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def read_env_fleet_snapshot() -> FleetSnapshot | None:
    """Read a hub-provided snapshot file from `FLEET_SNAPSHOT_ENV`, or None if absent/invalid."""
    raw_path = os.environ.get(FLEET_SNAPSHOT_ENV)
    if not raw_path:
        return None
    try:
        doc = json.loads(Path(raw_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.debug("Ignored unreadable fleet snapshot file %s", raw_path)
        return None
    if not isinstance(doc, Mapping):
        return None
    listing = doc.get("listing")
    if not isinstance(listing, Mapping) or not isinstance(listing.get("rows"), list):
        return None
    include_extensions = bool(doc.get("include_extensions", True))
    return FleetSnapshot(listing, include_extensions=include_extensions)
