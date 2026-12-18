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

"""The cloud and extension reads behind `hub agents list`.

Every failure here is a note: an unreachable catalog, an unsigned-in person or
a broken extension hook never fails the list.
"""

from __future__ import annotations

import contextvars
import logging
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import click

from google.agents.cli._gcp_client import (
    HTTP_POOL_SIZE,
    GcpClient,
    GcpHttpError,
    catalog_bucket_name,
    list_gcs_objects,
)
from google.agents.cli._local_repos import (
    LocalWorkspace,
    scan_local_workspace,
)
from google.agents.cli._targets import target_supports
from google.agents.cli.deployments._live_status import (
    LiveResourceStatus,
    agent_runtime_live_status,
    cloud_run_live_status,
    fetch_cloud_run_services,
    fetch_reasoning_engines,
    fetch_runtime_revisions,
    missing_role_for_target,
    probe_single_resource,
    resource_console_url,
)
from google.agents.cli.extension._hook_dispatch import HookRunner, hook_runner
from google.agents.cli.extension._hub_hooks import has_hub_hook
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub import registry
from google.agents.cli.hub.fleet import (
    PartialFn,
    RecordEntry,
    RemoteData,
    fleet_resource_key,
    is_unknown_target,
    looks_like_agent,
    numbers_to_look_up,
    parse_fleet_resource,
    record_project,
    row_details,
    row_problem,
)
from google.agents.cli.hub.live_cache import (
    LiveListingCache,
    ProjectLiveStatus,
    RawListing,
)
from google.agents.cli.hub.owners import extension_owners, fleets_to_ask
from google.agents.cli.hub.record_check import (
    PROJECT_ID,
    is_extension_target,
)
from google.agents.cli.hub.records import CatalogRecord, list_catalog_records
from google.agents.cli.hub.runner import (
    PROJECT_IDS_ENV,
    parse_project_ids,
)
from google.agents.cli.hub.unread import unread_entry

RESOURCE_MANAGER_PROJECTS = "https://cloudresourcemanager.googleapis.com/v3/projects"
_DEFAULT_HOOK_RUNNER = hook_runner(user_scope=True, id_token=True)
_FleetRows = tuple[
    tuple[RecordEntry, ...], tuple[Mapping[str, Any], ...], tuple[Mapping[str, Any], ...]
]
_Live = tuple[Mapping[str, Any], ...]


class ProjectIdCache:
    """Project number to id, looked up in Resource Manager as the person and kept for the life of the process.

    A failed lookup is a note and is asked again next time.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids: dict[str, str] = {}
        # The answers this process looked up itself, not the ones it was given.
        self._found: dict[str, str] = {}

    def know(self, pairs: Mapping[str, str]) -> None:
        """Take answers someone else looked up for the same person (the team instance's `PROJECT_IDS_ENV`)."""
        with self._lock:
            self._ids.update(pairs)

    def take_found(self) -> dict[str, str]:
        """The answers looked up since the last call, for the team instance to keep."""
        with self._lock:
            found, self._found = self._found, {}
        return found

    def ids(
        self, client: GcpClient, numbers: Mapping[str, str], notes: list[str]
    ) -> dict[str, str]:
        """The id of each of `numbers` (number to the project to bill) that the person may read."""
        found: dict[str, str] = {}
        for number, billing in numbers.items():
            with self._lock:
                known = self._ids.get(number)
            project = known or self._look_up(client, number, billing, notes)
            if project:
                with self._lock:
                    self._ids[number] = project
                    if not known:
                        self._found[number] = project
                found[number] = project
        return found

    @staticmethod
    def _look_up(
        client: GcpClient, number: str, billing: str, notes: list[str]
    ) -> str | None:
        try:
            doc = client.get_json(billing, f"{RESOURCE_MANAGER_PROJECTS}/{number}")
        except (GcpHttpError, click.ClickException) as e:
            notes.append(
                f"Could not look up the id of project {number}, so its agents show "
                f"no project: {getattr(e, 'message', e)}"
            )
            return None
        doc = doc if isinstance(doc, Mapping) else {}
        project = doc.get("projectId")
        if doc.get("name") != f"projects/{number}" or not (
            isinstance(project, str) and PROJECT_ID.fullmatch(project)
        ):
            notes.append(f"Resource Manager sent no project id for project {number}.")
            return None
        return project


# One per process: a team instance child reads for one person, as does the local hub.
PROCESS_PROJECT_IDS = ProjectIdCache()


def read_with_known_ids(
    cache: ProjectIdCache, read: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """`read()`'s `agents-list/v1` document, using and reporting project ids.

    It first takes the answers the team instance passed in `PROJECT_IDS_ENV`,
    and adds the ones it looked up as `project_ids`, for the instance to keep.
    """
    given = os.environ.get(PROJECT_IDS_ENV, "")
    known = parse_project_ids(given)
    if len(known) < len([p for p in given.split(",") if p]):
        logging.warning("Ignored malformed or extra entries in %s.", PROJECT_IDS_ENV)
    cache.know(known)
    doc = read()
    found = cache.take_found()
    if found:
        doc["project_ids"] = found
    return doc


# Project-number lookups at once, beside the registry calls.
_LOOKUP_WORKERS = 4
# Maximum parallel v1beta1 runtimeRevisions probes on a cold fleet read.
_MAX_AR_REVISION_PROBES = 16


@dataclass(frozen=True)
class _StatusTarget:
    target: str
    project: str
    region: str
    resource: str
    short_name: str
    key: str


class _EarlyProjectIds:
    """Project-number lookups started as soon as the record listing names the numbers.

    A record whose registry entry is missing may start a lookup no row uses:
    its note is dropped, and leaving the `with` block does not wait for it.
    """

    def __init__(self, cache: ProjectIdCache, client: GcpClient):
        self._cache = cache
        self._client = client
        self._pool = ThreadPoolExecutor(max_workers=_LOOKUP_WORKERS)
        self._started: dict[str, tuple[Future[dict[str, str]], list[str]]] = {}

    def __enter__(self) -> _EarlyProjectIds:
        return self

    def __exit__(self, *exc: object) -> None:
        # Not a `with ThreadPoolExecutor`: that waits for lookups nobody needs any more.
        self._pool.shutdown(wait=False, cancel_futures=True)

    def start(self, listed: Mapping[str, Mapping[str, Mapping[str, str]]]) -> None:
        records = [
            RecordEntry(home, meta)
            for home, objs in listed.items()
            for meta in objs.values()
        ]
        for number, billing in numbers_to_look_up(records).items():
            if number in self._started:
                continue
            notes: list[str] = []
            future = self._pool.submit(
                contextvars.copy_context().run,
                self._cache.ids,
                self._client,
                {number: billing},
                notes,
            )
            # Context.run hides the return type from the checker.
            self._started[number] = (cast("Future[dict[str, str]]", future), notes)

    def ids(self, records: Sequence[RecordEntry], notes: list[str]) -> dict[str, str]:
        """The ids `records` need: the started lookups' answers, and the rest looked up now."""
        found: dict[str, str] = {}
        rest: dict[str, str] = {}
        for number, billing in numbers_to_look_up(records).items():
            started = self._started.get(number)
            if started is None:
                rest[number] = billing
                continue
            future, its_notes = started
            found.update(future.result())
            notes += its_notes
        if rest:
            found.update(self._cache.ids(self._client, rest, notes))
        return found


class _LiveStatusPrefetch:
    """Overlaps Phase 1 Cloud Run / Agent Runtime live-status listings with Wave 2 registry reads."""

    def __init__(
        self,
        client: GcpClient,
        live_cache: LiveListingCache | None,
        *,
        refresh: bool,
    ) -> None:
        self._client = client
        self._live_cache = live_cache
        self._refresh = refresh
        self._pool: ThreadPoolExecutor | None = None
        self._cr: dict[str, Future[Any]] = {}
        self._ar: dict[tuple[str, str], Future[Any]] = {}

    def __enter__(self) -> _LiveStatusPrefetch:
        return self

    def __exit__(self, *_: object) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False)

    def start(self, raw_records: Mapping[str, Mapping[str, Mapping[str, str]]]) -> None:
        try:
            account = self._client.account() if self._live_cache else None
        except (click.ClickException, AttributeError):
            account = None
        cr_projs: set[str] = set()
        ar_locs: set[tuple[str, str]] = set()
        for home, listing in raw_records.items():
            for meta in listing.values():
                tgt = meta.get("target")
                res = meta.get("resource") or ""
                proj = meta.get("project") or home
                if not proj or proj.isdigit():
                    continue
                if tgt == "cloud_run":
                    cr_projs.add(proj)
                elif tgt == "agent_runtime":
                    parsed = parse_fleet_resource(res)
                    if parsed is not None:
                        ar_locs.add((proj, parsed[1]))
        if account and self._live_cache and not self._refresh:
            for p in list(cr_projs | {ap[0] for ap in ar_locs}):
                cached = self._live_cache.read_status(account, p)
                if cached is None:
                    continue
                if cached.cloud_run_outcome:
                    cr_projs.discard(p)
                for reg in cached.ar_outcomes:
                    ar_locs.discard((p, reg))
        if not cr_projs and not ar_locs:
            return
        total = len(cr_projs) + len(ar_locs)
        self._pool = ThreadPoolExecutor(max_workers=min(HTTP_POOL_SIZE, total))
        for p in sorted(cr_projs):
            self._cr[p] = self._pool.submit(
                contextvars.copy_context().run,
                _list_cloud_run_for_status,
                self._client,
                p,
            )
        for p, reg in sorted(ar_locs):
            self._ar[p, reg] = self._pool.submit(
                contextvars.copy_context().run,
                _list_reasoning_engines_for_status,
                self._client,
                p,
                reg,
            )

    def cloud_run(self, project: str) -> Future[Any] | None:
        return self._cr.get(project)

    def reasoning_engines(self, project: str, region: str) -> Future[Any] | None:
        return self._ar.get((project, region))


@dataclass(frozen=True)
class RemoteReader:
    """Reads catalogs, the connected project and extension hooks as the person."""

    client: GcpClient
    # The one project to live-list for agents with no record, or None to skip that.
    live_project: str | None
    extensions: Sequence[ExtensionSpec]
    cwd: Path
    user_config_dir: Path
    # Keep unlisted services that do not look like agents, marked `other_service`.
    include_all: bool = False
    # Keep Agent Registry entries without the ACC marker as unlisted rows, with no
    # Cloud Run listing (--all adds that).
    include_unlisted: bool = False
    # The live listing is kept for a minute; None skips the cache.
    live_cache: LiveListingCache | None = None
    # List again even when the cache holds a listing, and save the new one.
    refresh: bool = False
    run_hook: HookRunner = _DEFAULT_HOOK_RUNNER
    # Read the old records and list engines per region instead of the registry.
    legacy: bool = False
    # Where project numbers in record resources are turned into ids.
    project_ids: ProjectIdCache = field(default_factory=ProjectIdCache)
    # Ask the extension hooks for their rows; False skips the fleet listing and the hooks.
    extension_rows: bool = True
    # Told what each source added as it finishes (`hub/agents_stream.py`); the
    # legacy reader and search report nothing.
    on_partial: PartialFn | None = None

    def read_workspace(self, workspace: LocalWorkspace, notes: list[str]) -> RemoteData:
        """Read catalogs, live status, and extension rows reusing an already-scanned workspace."""
        return self._read(workspace.config.projects, notes, workspace=workspace)

    def __call__(self, projects: Sequence[str], notes: list[str]) -> RemoteData:
        return self._read(projects, notes, workspace=None)

    def _read(
        self,
        projects: Sequence[str],
        notes: list[str],
        *,
        workspace: LocalWorkspace | None,
    ) -> RemoteData:
        if self.legacy:
            return self._legacy(projects, notes, workspace=workspace)
        homes = list(dict.fromkeys(p for p in projects if p))
        live_projects = list(
            dict.fromkeys([*homes, *([self.live_project] if self.live_project else [])])
        )
        live_notes: list[str] = []
        hook_notes: list[str] = []
        owners = self._owner_fields() if self.extension_rows else {}
        # The registry read, the fleet hooks and (with --unlisted/--all) the
        # Cloud Run listing each wait on the network, so they run at once.
        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            _EarlyProjectIds(self.project_ids, self.client) as early,
        ):
            hooks = (
                pool.submit(
                    contextvars.copy_context().run,
                    self._fleet_rows,
                    homes,
                    hook_notes,
                    owners,
                )
                if self.extension_rows
                else None
            )
            live = (
                pool.submit(
                    contextvars.copy_context().run,
                    self._live_cloud_run,
                    live_projects,
                    live_notes,
                    workspace,
                )
                if (self.include_all or self.include_unlisted) and live_projects
                else None
            )
            with _LiveStatusPrefetch(
                self.client, self.live_cache, refresh=self.refresh
            ) as prefetch:

                def _on_registry_records(
                    raw_records: Mapping[str, Mapping[str, Mapping[str, str]]],
                ) -> None:
                    early.start(raw_records)
                    prefetch.start(raw_records)

                joined = self._registry(homes, _on_registry_records, workspace=workspace)
                core_records = tuple(RecordEntry(h, m) for h, m in joined.records)
                early_notes: list[str] = []
                core_project_ids = early.ids(core_records, early_notes)
                self._report(
                    "registry",
                    RemoteData(
                        records=core_records,
                        registry_rows=joined.rows,
                        project_ids=core_project_ids,
                        owners=owners,
                    ),
                    [*joined.notes, *early_notes],
                )
                status_notes: list[str] = []
                live_status = self._enrich_live_status(
                    core_records,
                    core_project_ids,
                    status_notes,
                    prefetch=prefetch,
                )
            self._report("status", RemoteData(live_status=live_status), status_notes)
            # Context.run hides the return types from the checker.
            fleet_records, extension_rows, unread = (
                cast(_FleetRows, hooks.result()) if hooks is not None else ((), (), ())
            )
            live_rows = cast(_Live, live.result()) if live is not None else ()
            urls = {row.get("url") for row in joined.rows}
            registry_keys = {
                fleet_resource_key(
                    str(row.get("url") or ""), str(row.get("project") or "")
                )
                for row in joined.rows
                if row.get("url")
            }
            live_rows = tuple(
                d
                for d in live_rows
                if d.get("service_url") not in urls
                and fleet_resource_key(
                    str(d.get("resource") or ""), str(d.get("project") or "")
                )
                not in registry_keys
            )
            if live is not None:
                self._report("cloud_run", RemoteData(live=live_rows), live_notes)
            notes += (
                list(joined.notes) + status_notes + live_notes + hook_notes + early_notes
            )
            records = core_records + fleet_records
            project_ids = {**core_project_ids, **early.ids(fleet_records, notes)}
        return RemoteData(
            records=records,
            live=live_rows,
            extension_rows=extension_rows,
            registry_rows=joined.rows,
            project_ids=project_ids,
            owners=owners,
            unread=unread,
            live_status=live_status,
        )

    def _report(
        self, source: str, data: RemoteData, notes: Sequence[str], status: str = "ok"
    ) -> None:
        if self.on_partial is not None:
            self.on_partial(source, status, data, notes)

    def search(self, query: str) -> _RegistrySearch:
        """A `RemoteFn` that searches the registry for `query` instead of listing it.

        Members only: an entry without the marker is never a match.
        """
        return _RegistrySearch(self, query)

    def _search(
        self,
        query: str,
        projects: Sequence[str],
        notes: list[str],
        *,
        workspace: LocalWorkspace | None,
    ) -> RemoteData:
        homes = list(dict.fromkeys(p for p in projects if p))
        words = registry.search_string(query)
        if not homes or not words:
            return RemoteData()
        regions = (
            workspace.regions
            if workspace is not None
            else scan_local_workspace(self.cwd, self.user_config_dir).regions
        )
        defaults = [*regions, registry.GLOBAL]
        with _EarlyProjectIds(self.project_ids, self.client) as early:
            read = registry.read_registry(
                self.client,
                projects=homes,
                homes=homes,
                regions=defaults,
                members_only=True,
                query=words,
                on_records=early.start,
            )
            joined = registry.join(read, homes, include_unmarked=False)
            # A record whose entry did not match is not a miss, so its note is dropped.
            notes += [n for n in joined.notes if not n.startswith("Ignored gs://")]
            records = tuple(RecordEntry(h, m) for h, m in joined.records)
            project_ids = early.ids(records, notes)
        return RemoteData(
            records=records,
            registry_rows=joined.rows,
            project_ids=project_ids,
        )

    def _project_ids(
        self, records: Sequence[RecordEntry], notes: list[str]
    ) -> dict[str, str]:
        """The ids of the project numbers in record resources that name no `project`."""
        numbers = numbers_to_look_up(records)
        return self.project_ids.ids(self.client, numbers, notes) if numbers else {}

    def _registry(
        self,
        homes: Sequence[str],
        on_records: Callable[[Mapping[str, Mapping[str, Mapping[str, str]]]], None],
        *,
        workspace: LocalWorkspace | None = None,
    ) -> registry.Joined:
        # The connected project's entries can only be unlisted rows, so only they read it.
        unmarked = self.include_all or self.include_unlisted
        live = [self.live_project] if unmarked and self.live_project else []
        projects = list(dict.fromkeys([*homes, *live]))
        if not projects:
            return registry.Joined((), (), ())
        regions = (
            workspace.regions
            if workspace is not None
            else scan_local_workspace(self.cwd, self.user_config_dir).regions
        )
        defaults = [*regions, registry.GLOBAL]
        read = registry.read_registry(
            self.client,
            projects=projects,
            homes=homes,
            regions=defaults,
            members_only=not unmarked,
            on_records=on_records,
        )
        return registry.join(
            read,
            homes,
            include_unmarked=unmarked,
            reconcile_engine=lambda engine, billing: (
                registry.read_engine_description_for_join(self.client, engine, billing)
            ),
        )

    def _fleet_rows(
        self,
        homes: Sequence[str],
        notes: list[str],
        owners: Mapping[str, Mapping[str, str]],
    ) -> _FleetRows:
        """The fleets named by `agents/` records, and the rows their extensions return.

        Extension fleets are not in Agent Registry, so their old records still
        say which fleets exist and which to ask. Each extension is reported
        as its hooks finish; the first report carries the fleet records.
        """
        fleets = extension_fleet_records(self.client, homes, self.extensions, notes)
        unread: list[Mapping[str, Any]] = []
        pending, reported = fleets, 0

        def report(spec: ExtensionSpec, rows: Sequence[Mapping[str, Any]], failed: bool):
            nonlocal pending, reported
            data = RemoteData(records=pending, extension_rows=tuple(rows), owners=owners)
            status = "error" if failed else "ok"
            self._report(f"extension:{spec.name}", data, notes[reported:], status)
            pending, reported = (), len(notes)

        rows = self._extension_rows(fleets, notes, unread, on_spec=report)
        return fleets, rows, tuple(unread)

    def _live_cloud_run(
        self,
        projects: Sequence[str],
        notes: list[str],
        workspace: LocalWorkspace | None = None,
    ) -> tuple[Mapping[str, Any], ...]:
        """With --unlisted or --all: Cloud Run services of home projects and --project; Agent Registry already lists every engine."""
        # Lazy import: the listing code is only needed with --unlisted or --all.
        from google.agents.cli.deployments.cmd_list import list_project_deployments

        def read_one(project: str) -> tuple[list[Mapping[str, Any]], list[str]]:
            try:
                listing = list_project_deployments(
                    self.client,
                    project=project,
                    cwd=self.cwd,
                    user_config_dir=self.user_config_dir,
                    workspace=workspace,
                    fetch_live=lambda client, proj, region, _regions, read_notes: (
                        self._fetch_live(client, proj, region, (), read_notes)
                    ),
                    read_catalog=lambda *_args, **_kwargs: [],
                )
            except click.ClickException as e:
                return [], [f"Did not list project {project}: {e.message}"]
            # `read_catalog` is empty (fleet.merge_rows drops recorded resources);
            # a service matched only to local metadata/name still has no record.
            from google.agents.cli.hub.discovery import default_discovery_sources

            enabled_targets = {s.target for s in default_discovery_sources()}
            unmatched = [
                d
                for d in listing["deployments"]
                if d.get("match_source") != "catalog"
                and d.get("target") in enabled_targets
            ]
            if self.include_all:
                found = [
                    d if looks_like_agent(d) else {**d, "other_service": True}
                    for d in unmatched
                ]
            else:
                found = [d for d in unmatched if looks_like_agent(d)]
            return found, list(listing["notes"])

        if len(projects) == 1:
            found, proj_notes = read_one(projects[0])
            notes.extend(proj_notes)
            return tuple(found)

        rows: list[Mapping[str, Any]] = []
        workers = min(HTTP_POOL_SIZE, len(projects))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(contextvars.copy_context().run, read_one, project)
                for project in projects
            ]
            for future in futures:
                found, proj_notes = cast(
                    "tuple[list[Mapping[str, Any]], list[str]]", future.result()
                )
                notes.extend(proj_notes)
                rows.extend(found)
        return tuple(rows)

    def _legacy(
        self,
        projects: Sequence[str],
        notes: list[str],
        *,
        workspace: LocalWorkspace | None = None,
    ) -> RemoteData:
        # The project listing runs beside the catalog and the hooks, and both
        # sides share one read of each catalog.
        catalog = SharedCatalog()
        live_notes: list[str] = []
        hook_notes: list[str] = []
        with ThreadPoolExecutor(max_workers=1) as pool:
            live = pool.submit(self._live, live_notes, catalog, workspace)
            records = self._records(projects, notes, catalog)
            if self.extension_rows:
                records = _drop_unknown_targets(records, self._owner_fields(), notes)
            unread: list[Mapping[str, Any]] = []
            extension_rows = (
                self._extension_rows(records, hook_notes, unread)
                if self.extension_rows
                else ()
            )
            live_rows = live.result()
        project_ids = self._project_ids(records, notes)
        status_notes: list[str] = []
        live_status = self._enrich_live_status(records, project_ids, status_notes)
        notes += status_notes + live_notes + hook_notes
        return RemoteData(
            records=records,
            live=live_rows,
            extension_rows=extension_rows,
            unread=tuple(unread),
            project_ids=project_ids,
            owners=self._owner_fields() if self.extension_rows else {},
            live_status=live_status,
        )

    def _records(
        self, projects: Sequence[str], notes: list[str], catalog: SharedCatalog
    ) -> tuple[RecordEntry, ...]:
        if not projects:
            return ()
        try:
            found = catalog(self.client, list(projects), notes)
        except click.ClickException as e:
            notes.append(
                f"Did not read the catalog of {', '.join(projects)}: {e.message}"
            )
            return ()
        return tuple(RecordEntry(r.home_project, r.raw) for r in found)

    def _live(
        self,
        notes: list[str],
        catalog: SharedCatalog,
        workspace: LocalWorkspace | None = None,
    ) -> tuple[Mapping[str, Any], ...]:
        if not self.live_project:
            return ()
        # Lazy import: the listing code is only needed when a project is connected.
        from google.agents.cli.deployments.cmd_list import list_project_deployments

        try:
            listing = list_project_deployments(
                self.client,
                project=self.live_project,
                cwd=self.cwd,
                user_config_dir=self.user_config_dir,
                workspace=workspace,
                fetch_live=self._fetch_live,
                read_catalog=catalog,
            )
        except click.ClickException as e:
            notes.append(f"Did not list project {self.live_project}: {e.message}")
            return ()
        notes.extend(listing["notes"])
        unlisted = (d for d in listing["deployments"] if d.get("state") == "unlisted")
        if self.include_all:
            return tuple(
                d if looks_like_agent(d) else {**d, "other_service": True}
                for d in unlisted
            )
        return tuple(d for d in unlisted if looks_like_agent(d))

    def _fetch_live(
        self,
        client: GcpClient,
        project: str,
        region: str | None,
        ar_regions: Sequence[str],
        notes: list[str],
    ) -> list[dict[str, Any]]:
        """The live read of `list_project_deployments`, kept for a minute per account and project."""
        # Lazy import: see `_live`.
        from google.agents.cli.deployments.cmd_list import fetch_live_deployments

        account = client.account() if self.live_cache else None
        if account and self.live_cache and not self.refresh:
            cached = self.live_cache.read(account, project, ar_regions)
            if cached is not None:
                notes.extend(cached.notes)
                return [dict(d) for d in cached.deployments]
        read_notes: list[str] = []
        rows = fetch_live_deployments(client, project, region, ar_regions, read_notes)
        notes.extend(read_notes)
        if account and self.live_cache:
            self.live_cache.write(
                account,
                project,
                RawListing(tuple(ar_regions), tuple(rows), tuple(read_notes)),
            )
        return rows

    def _enrich_live_status(
        self,
        records: Sequence[RecordEntry],
        project_ids: Mapping[str, str],
        notes: list[str],
        *,
        prefetch: _LiveStatusPrefetch | None = None,
    ) -> dict[str, LiveResourceStatus]:
        """Batch live Cloud Run and Agent Runtime status reads for catalog records, cached 60s."""
        targets: list[_StatusTarget] = []
        seen_keys: set[str] = set()
        for entry in records:
            target = str(entry.raw.get("target") or "")
            if not target_supports(target, "live_status"):
                continue
            resource = str(entry.raw.get("resource") or "")
            parsed = parse_fleet_resource(resource)
            project = record_project(entry.raw, project_ids)
            if parsed is None or not project:
                continue
            _, region, _, short = parsed
            key = fleet_resource_key(resource, project)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            targets.append(
                _StatusTarget(
                    target=target,
                    project=project,
                    region=region,
                    resource=resource,
                    short_name=short,
                    key=key,
                )
            )
        if not targets:
            return {}

        try:
            account = self.client.account() if self.live_cache else None
        except (click.ClickException, AttributeError):
            account = None

        all_projects = sorted({t.project for t in targets})
        cr_projects = sorted({t.project for t in targets if t.target == "cloud_run"})
        ar_pairs = sorted(
            {(t.project, t.region) for t in targets if t.target == "agent_runtime"}
        )

        cr_outcomes: dict[str, str] = {}
        ar_outcomes: dict[tuple[str, str], str] = {}
        statuses_by_project: dict[str, dict[str, LiveResourceStatus]] = {
            p: {} for p in all_projects
        }
        ar_checked_by_project: dict[str, set[str]] = {p: set() for p in all_projects}
        project_notes: dict[str, list[str]] = {p: [] for p in all_projects}
        dirty_projects: set[str] = set()
        uncacheable_projects: set[str] = set()

        if account and self.live_cache and not self.refresh:
            for proj in all_projects:
                cached = self.live_cache.read_status(account, proj)
                if cached is None:
                    continue
                if cached.cloud_run_outcome:
                    cr_outcomes[proj] = cached.cloud_run_outcome
                for reg, out in cached.ar_outcomes.items():
                    ar_outcomes[proj, reg] = out
                ar_checked_by_project[proj].update(cached.ar_revisions_checked)
                project_notes[proj].extend(cached.notes)
                for k, raw_st in cached.statuses.items():
                    parsed_st = LiveResourceStatus.from_dict(raw_st)
                    if parsed_st is not None:
                        statuses_by_project[proj][k] = parsed_st

        uncached_cr = [p for p in cr_projects if p not in cr_outcomes]
        uncached_ar = [(p, r) for p, r in ar_pairs if (p, r) not in ar_outcomes]
        raw_engines_by_key: dict[str, Mapping[str, Any]] = {}
        transient_notes: list[str] = []

        if uncached_cr or uncached_ar:
            to_fetch_cr = [
                p
                for p in uncached_cr
                if prefetch is None or prefetch.cloud_run(p) is None
            ]
            to_fetch_ar = [
                (p, r)
                for p, r in uncached_ar
                if prefetch is None or prefetch.reasoning_engines(p, r) is None
            ]
            workers = max(1, min(HTTP_POOL_SIZE, len(to_fetch_cr) + len(to_fetch_ar)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                cr_futures: dict[str, Future[Any]] = {
                    proj: (
                        pre_fut
                        if prefetch is not None
                        and (pre_fut := prefetch.cloud_run(proj)) is not None
                        else pool.submit(
                            contextvars.copy_context().run,
                            _list_cloud_run_for_status,
                            self.client,
                            proj,
                        )
                    )
                    for proj in uncached_cr
                }
                ar_futures: dict[tuple[str, str], Future[Any]] = {
                    (proj, reg): (
                        pre_fut
                        if prefetch is not None
                        and (pre_fut := prefetch.reasoning_engines(proj, reg)) is not None
                        else pool.submit(
                            contextvars.copy_context().run,
                            _list_reasoning_engines_for_status,
                            self.client,
                            proj,
                            reg,
                        )
                    )
                    for proj, reg in uncached_ar
                }
                for proj, fut in cr_futures.items():
                    svcs, outcome, call_notes = cast(
                        "tuple[list[Mapping[str, Any]], str, list[str]]", fut.result()
                    )
                    cr_outcomes[proj] = outcome
                    if outcome in ("ok", "forbidden"):
                        project_notes[proj].extend(call_notes)
                        dirty_projects.add(proj)
                    else:
                        transient_notes.extend(call_notes)
                        uncacheable_projects.add(proj)
                    for svc in svcs:
                        st = cloud_run_live_status(proj, svc)
                        if st is not None:
                            statuses_by_project[proj][
                                fleet_resource_key(st.resource, proj)
                            ] = st

                for (proj, reg), fut in ar_futures.items():
                    engines, outcome, call_notes = cast(
                        "tuple[list[Mapping[str, Any]], str, list[str]]", fut.result()
                    )
                    ar_outcomes[proj, reg] = outcome
                    if outcome in ("ok", "forbidden"):
                        project_notes[proj].extend(call_notes)
                        dirty_projects.add(proj)
                    else:
                        transient_notes.extend(call_notes)
                        uncacheable_projects.add(proj)
                    for eng in engines:
                        st = agent_runtime_live_status(proj, reg, eng, known_agent=True)
                        if st is not None:
                            key = fleet_resource_key(st.resource, proj)
                            statuses_by_project[proj][key] = st
                            raw_engines_by_key[key] = eng

        to_probe: list[_StatusTarget] = []
        to_check_revs: list[_StatusTarget] = []
        for t in targets:
            proj_map = statuses_by_project[t.project]
            outcome = (
                cr_outcomes.get(t.project)
                if t.target == "cloud_run"
                else ar_outcomes.get((t.project, t.region))
            )
            if t.key not in proj_map:
                if outcome == "ok":
                    to_probe.append(t)
                elif outcome == "forbidden":
                    proj_map[t.key] = LiveResourceStatus(
                        target=t.target,
                        project=t.project,
                        region=t.region,
                        resource=t.resource,
                        state="no access",
                        console_url=resource_console_url(
                            t.target, t.project, t.region, t.short_name
                        ),
                        missing_role_hint=missing_role_for_target(t.target),
                    )
                    dirty_projects.add(t.project)
            elif (
                t.target == "agent_runtime"
                and t.key not in ar_checked_by_project[t.project]
                and t.key in raw_engines_by_key
                and len(to_check_revs) < _MAX_AR_REVISION_PROBES
            ):
                to_check_revs.append(t)

        if to_probe or to_check_revs:
            workers = min(HTTP_POOL_SIZE, len(to_probe) + len(to_check_revs))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                probe_futures = {
                    t: pool.submit(
                        contextvars.copy_context().run,
                        _probe_resource_for_status,
                        self.client,
                        t,
                    )
                    for t in to_probe
                }
                rev_futures = {
                    t: pool.submit(
                        contextvars.copy_context().run,
                        fetch_runtime_revisions,
                        self.client,
                        t.project,
                        t.region,
                        statuses_by_project[t.project][t.key].resource,
                    )
                    for t in to_check_revs
                }
                for t, fut in probe_futures.items():
                    probed, probe_notes = cast(
                        "tuple[LiveResourceStatus | None, list[str]]", fut.result()
                    )
                    transient_notes.extend(probe_notes)
                    if probed is not None:
                        statuses_by_project[t.project][t.key] = probed
                        if t.target == "agent_runtime":
                            ar_checked_by_project[t.project].add(t.key)
                        dirty_projects.add(t.project)
                    else:
                        uncacheable_projects.add(t.project)

                for t, fut in rev_futures.items():
                    revs = cast("list[Mapping[str, Any]] | None", fut.result())
                    ar_checked_by_project[t.project].add(t.key)
                    dirty_projects.add(t.project)
                    if revs is not None:
                        updated = agent_runtime_live_status(
                            t.project,
                            t.region,
                            raw_engines_by_key[t.key],
                            revisions=revs,
                            known_agent=True,
                        )
                        if updated is not None:
                            statuses_by_project[t.project][t.key] = updated

        for proj in all_projects:
            notes.extend(project_notes[proj])
        notes.extend(transient_notes)

        if account and self.live_cache:
            for proj in dirty_projects - uncacheable_projects:
                proj_ar = {
                    reg: out
                    for (p, reg), out in ar_outcomes.items()
                    if p == proj and out in ("ok", "forbidden")
                }
                proj_cr = cr_outcomes.get(proj)
                self.live_cache.write_status(
                    account,
                    proj,
                    ProjectLiveStatus(
                        cloud_run_outcome=(
                            proj_cr if proj_cr in ("ok", "forbidden") else None
                        ),
                        ar_outcomes=proj_ar,
                        statuses={
                            k: v.to_dict() for k, v in statuses_by_project[proj].items()
                        },
                        ar_revisions_checked=tuple(sorted(ar_checked_by_project[proj])),
                        notes=tuple(dict.fromkeys(project_notes[proj])),
                    ),
                )

        combined: dict[str, LiveResourceStatus] = {}
        for proj in all_projects:
            combined.update(statuses_by_project[proj])
        return combined

    def _extension_rows(
        self,
        records: Sequence[RecordEntry],
        notes: list[str],
        unread: list[Mapping[str, Any]] | None = None,
        on_spec: Callable[[ExtensionSpec, Sequence[Mapping[str, Any]], bool], None]
        | None = None,
    ) -> tuple[Mapping[str, Any], ...]:
        """The rows each owner's hook returned; a hook that failed goes in `notes` and `unread`.

        `on_spec` gets each extension's rows, and whether a hook of it failed,
        once its hooks are done.
        """
        rows: list[Mapping[str, Any]] = []
        owners = extension_owners(self.extensions, notes)
        spec_tasks: list[tuple[ExtensionSpec, set[str], list[str | None]]] = []
        for spec in dict.fromkeys(owners.values()):
            if not has_hub_hook(spec, ("agents", "list")):
                continue
            owned = {t for t, owner in owners.items() if owner is spec}
            mine = [e for e in records if e.raw.get("target") in owned]
            fleets = list(fleets_to_ask(spec, mine, notes))
            spec_tasks.append((spec, owned, fleets))

        all_asks = [
            (idx, spec, owned, fleet)
            for idx, (spec, owned, fleets) in enumerate(spec_tasks)
            for fleet in fleets
        ]
        if not all_asks:
            for spec, _, _ in spec_tasks:
                if on_spec is not None:
                    on_spec(spec, [], False)
            return ()

        def _invoke(spec: ExtensionSpec, fleet: str | None) -> Any:
            args = ["hub", spec.name, "agents", "list", "--json"]
            return self.run_hook(args + (["--fleet", fleet] if fleet else []))

        if len(all_asks) == 1:
            outputs = [_invoke(all_asks[0][1], all_asks[0][3])]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(all_asks))) as pool:
                futs = [
                    pool.submit(contextvars.copy_context().run, _invoke, spec, fleet)
                    for _, spec, _, fleet in all_asks
                ]
                outputs = [f.result() for f in futs]

        by_spec: dict[int, list[tuple[ExtensionSpec, set[str], str | None, Any]]] = {}
        for (idx, spec, owned, fleet), printed in zip(all_asks, outputs, strict=True):
            by_spec.setdefault(idx, []).append((spec, owned, fleet, printed))

        for idx, (spec, _, _) in enumerate(spec_tasks):
            first, failed = len(rows), False
            for _, owned, fleet, printed in by_spec.get(idx, ()):
                if isinstance(printed, str):
                    notes.append(
                        f"Skipped the agents of extension {spec.name}: {printed}"
                    )
                    if unread is not None:
                        unread.append(unread_entry(spec, fleet, printed))
                    failed = True
                    continue
                rows += _hook_rows(spec, owned, fleet, printed, notes)
            if on_spec is not None:
                on_spec(spec, rows[first:], failed)
        return tuple(rows)

    def _owner_fields(self) -> dict[str, dict[str, str]]:
        """How rows name the extension that answers for each extension target."""
        owners = extension_owners(self.extensions, [])
        return {t: _extension_fields(s) for t, s in owners.items()}


@dataclass(frozen=True)
class _RegistrySearch:
    """`RemoteFn` returned by `RemoteReader.search`; reuses the scanned `LocalWorkspace`."""

    reader: RemoteReader
    query: str

    def __call__(self, projects: Sequence[str], notes: list[str]) -> RemoteData:
        return self.reader._search(self.query, projects, notes, workspace=None)

    def read_workspace(self, workspace: LocalWorkspace, notes: list[str]) -> RemoteData:
        return self.reader._search(
            self.query, workspace.config.projects, notes, workspace=workspace
        )


class SharedCatalog:
    """`list_catalog_records` that reads each home project once, however many callers ask.

    A caller that asks while another reads the same project waits for that read.
    Each caller gets the read's notes, as if it had read the project itself.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reads: dict[
            tuple[str, str | None], Future[tuple[list[CatalogRecord], list[str]]]
        ] = {}

    def __call__(
        self,
        client: GcpClient,
        homes: Sequence[str],
        notes: list[str],
        *,
        agent_filter: str | None = None,
    ) -> list[CatalogRecord]:
        found: list[CatalogRecord] = []
        for home in dict.fromkeys(h for h in homes if h):
            records, read_notes = self._read(client, home, agent_filter)
            found += records
            notes += read_notes
        return found

    def _read(
        self, client: GcpClient, home: str, agent_filter: str | None
    ) -> tuple[list[CatalogRecord], list[str]]:
        key = (home, agent_filter)
        with self._lock:
            pending = self._reads.get(key)
            mine = pending is None
            if pending is None:
                pending = self._reads[key] = Future()
        if mine:
            read_notes: list[str] = []
            try:
                records = list_catalog_records(
                    client, [home], read_notes, agent_filter=agent_filter
                )
            except BaseException as e:
                pending.set_exception(e)
                raise
            pending.set_result((records, read_notes))
        return pending.result()


def extension_fleet_records(
    client: GcpClient,
    homes: Sequence[str],
    extensions: Sequence[ExtensionSpec],
    notes: list[str],
) -> tuple[RecordEntry, ...]:
    """The records of extension targets in `homes`, which name the fleets to ask; a note for each one no installed extension serves."""
    unique_homes = list(dict.fromkeys(h for h in homes if h))
    found: list[RecordEntry] = []
    if len(unique_homes) <= 1:
        for home in unique_homes:
            found.extend(_fleet_records(client, home, notes))
    else:

        def _one(home: str) -> tuple[list[RecordEntry], list[str]]:
            local_notes: list[str] = []
            return _fleet_records(client, home, local_notes), local_notes

        with ThreadPoolExecutor(
            max_workers=min(HTTP_POOL_SIZE, len(unique_homes))
        ) as pool:
            futs = [
                pool.submit(
                    lambda ctx, h: ctx.run(_one, h),
                    contextvars.copy_context(),
                    home,
                )
                for home in unique_homes
            ]
            for fut in futs:
                entries, local_notes = fut.result()
                found.extend(entries)
                notes.extend(local_notes)
    owners = {
        t: _extension_fields(s) for t, s in extension_owners(extensions, []).items()
    }
    return _drop_unknown_targets(found, owners, notes)


def _fleet_records(client: GcpClient, home: str, notes: list[str]) -> list[RecordEntry]:
    """Records of an extension's target under `agents/`, from the listing's metadata alone."""
    bucket = catalog_bucket_name(home)
    try:
        objects = list_gcs_objects(
            client,
            billing_project=home,
            bucket=bucket,
            prefix="agents/",
            fields="items(name,metadata),nextPageToken",
        )
    except GcpHttpError as e:
        if e.status_code != 404:
            notes.append(f"Could not read the fleets in gs://{bucket}: {e.message}")
        return []
    except click.ClickException as e:
        notes.append(f"Could not read the fleets in gs://{bucket}: {e.message}")
        return []
    found: list[RecordEntry] = []
    for obj in objects:
        meta = obj.get("metadata")
        if not isinstance(meta, Mapping) or not is_extension_target(meta.get("target")):
            continue
        if all(
            isinstance(meta.get(k), str) and meta[k] for k in ("agent", "env", "resource")
        ):
            found.append(RecordEntry(home, dict(meta)))
    return found


def _drop_unknown_targets(
    records: Sequence[RecordEntry],
    owners: Mapping[str, Mapping[str, str]],
    notes: list[str],
) -> tuple[RecordEntry, ...]:
    """The records whose target is core's or one an installed extension serves; a note for each other one."""
    kept: list[RecordEntry] = []
    for entry in records:
        if is_unknown_target(entry.raw, owners):
            notes.append(
                f"Ignored {entry.raw.get('agent')} ({entry.raw.get('env')}) in "
                f"{entry.home}: its target '{entry.raw.get('target')}' is unknown, "
                "as no installed extension serves it."
            )
            continue
        kept.append(entry)
    return tuple(kept)


def _extension_fields(spec: ExtensionSpec) -> dict[str, str]:
    """How a row names the extension that serves it, from the extension's own manifest."""
    return {"extension": spec.name, "extension_label": spec.display_name or spec.name}


def _hook_rows(
    spec: ExtensionSpec,
    owned: set[str],
    fleet: str | None,
    printed: Any,
    notes: list[str],
) -> list[Mapping[str, Any]]:
    extension = spec.name
    if not isinstance(printed, Mapping) or printed.get("schema") != "agents-list/v1":
        notes.append(
            f"Skipped the agents of extension {extension}: expected agents-list/v1."
        )
        return []
    raw_rows = printed.get("rows")
    if not isinstance(raw_rows, list):
        notes.append(f"Skipped the agents of extension {extension}: rows must be a list.")
        return []
    rows: list[Mapping[str, Any]] = []
    # The hub, not the hook, says which extension a row came from.
    named = _extension_fields(spec)
    for index, row in enumerate(raw_rows):
        problem = row_problem(row, owned)
        # row_problem passed, so the row is a mapping.
        if problem is None and cast(Mapping[str, Any], row).get("fleet") != fleet:
            # A row can't join a fleet the hub did not ask this extension about.
            problem = (
                f"its fleet must be {fleet or 'absent'}, the fleet it was asked about."
            )
        if problem:
            notes.append(f"Skipped row {index} of extension {extension}: {problem}")
            continue
        checked = cast(Mapping[str, Any], row)
        kept = {k: v for k, v in checked.items() if k != "details"}
        if "details" in checked:
            details, dropped = row_details(checked["details"])
            if details:
                kept["details"] = details
            if dropped:
                notes.append(
                    f"Dropped details of row {index} of extension {extension}: {dropped}"
                )
        rows.append({**kept, **named})
    notes.extend(
        f"{extension}: {n}" for n in printed.get("notes", []) if isinstance(n, str)
    )
    return rows


def _list_cloud_run_for_status(
    client: GcpClient, project: str
) -> tuple[list[Mapping[str, Any]], str, list[str]]:
    notes: list[str] = []
    services, outcome = fetch_cloud_run_services(client, project, None, notes)
    return services, outcome, notes


def _list_reasoning_engines_for_status(
    client: GcpClient, project: str, region: str
) -> tuple[list[Mapping[str, Any]], str, list[str]]:
    notes: list[str] = []
    engines, outcome = fetch_reasoning_engines(client, project, region, notes)
    return engines, outcome, notes


def _probe_resource_for_status(
    client: GcpClient, target: _StatusTarget
) -> tuple[LiveResourceStatus | None, list[str]]:
    notes: list[str] = []
    probed = probe_single_resource(
        client,
        target=target.target,
        project=target.project,
        region=target.region,
        resource=target.resource,
        short_name_str=target.short_name,
        notes=notes,
    )
    return probed, notes
