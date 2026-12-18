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

"""Agent Registry as the list of agents in ACC.

An agent is in ACC when its registry entry's description ends with the
marker `<acc>gs://<home>-agents-cli/registry/<agent>~<env>.json</acc>`. The
reader lists the marked entries of each home project in the regions its repos
and records name, plus global (every location for unlisted entries),
as the person, and joins them with one listing of each home bucket's
`registry/` folder, whose objects carry the row fields as custom metadata.

The first half is pure: the marker, its path rules and the join. The rest is
the REST edge: listing, searching and the writes that add or remove a marker.
"""

from __future__ import annotations

import contextvars
import datetime
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import click

from google.agents.cli._gcp_client import (
    HTTP_POOL_SIZE,
    GcpClient,
    GcpHttpError,
    catalog_bucket_name,
)
from google.agents.cli._targets import (
    NONE,
    target_for_resource_collection,
    target_supports,
)
from google.agents.cli.deployments._live_status import DEPLOYING_STALE_SECONDS
from google.agents.cli.hub.fleet import REGISTERED_NO_RECORD, UNLISTED
from google.agents.cli.hub.marker import (
    MARKER_OPEN,
    MarkerError,
    RecordPath,
    check_record_url,
    other_record,
    parse_marker,
    record_path,
    strip_marker,
    with_marker,
    without_marker,
)
from google.agents.cli.hub.record_check import (
    ENGINE,
    record_problem,
    slugify_agent_name,
    valid_entry,
)
from google.agents.cli.hub.record_check import service_id as service_id
from google.agents.cli.hub.records import list_registry_records

REGISTRY_API_BASE = "https://agentregistry.googleapis.com/v1"
GLOBAL = "global"
# Placeholder interface URL base for a `none` (no-endpoint) Service. Agent Registry
# rejects a Service with zero interfaces and an interface URL another Service in the
# location uses, so each entry gets its own path; `.invalid` never resolves (RFC 6761).
NO_ENDPOINT_URL = "https://no-endpoint.invalid"
# How long to wait for a registry create or update operation to finish.
OPERATION_TIMEOUT_SECONDS = 60
NO_ENDPOINT_DESCRIPTION = "No endpoint: ACC entry for eval results or traces."
URL_SERVICE_DESCRIPTION = "Registered by agents-cli for ACC."
# The list filter matches a case-insensitive substring of the description.
MARKER_FILTER = f'description:"{MARKER_OPEN}"'
PAGE_SIZE = 100
_REGION = re.compile(r"[a-z][a-z0-9-]{1,40}")
_LOCATION = re.compile(r"global|[a-z][a-z0-9-]{1,40}")
_RUNTIME_REF = re.compile(
    r"^//(aiplatform|agentregistry)\.googleapis\.com/projects/([^/]+)/locations/([^/]+)"
    r"/(reasoningEngines|services)/([^/]+)$"
)
_RESOURCE = re.compile(
    r"^projects/([^/]+)/locations/([^/]+)/(reasoningEngines|services)/([^/]+)$"
)
_SERVICE_ID = re.compile(r"^[a-z0-9-]{4,63}$")
# Regions taken from records, at most; each is one more call per home project.
MAX_RECORD_REGIONS = 10
# Pages of entries without the marker (`?all=1`) per project and region.
MAX_UNFILTERED_PAGES = 10
# Pages of `locations` read for an unlisted read; Agent Registry has about 50.
MAX_LOCATION_PAGES = 5
_LOCATIONS_TTL_SECONDS = 600.0
_LOCATIONS_MAX_PROJECTS = 64
_UNFILTERED_REGISTRY_WORKERS = 32
_locations_lock = threading.Lock()
_locations_cache: dict[tuple[str, str], tuple[float, tuple[str, ...]]] = {}
_OPERATORS = frozenset({"AND", "OR", "NOT"})
# Only the fields the reader uses; the list and search calls honor `fields`.
_AGENT_FIELDS = (
    "agents(name,agentId,displayName,description,attributes,protocols(interfaces(url))),"
    "nextPageToken"
)
_RUNTIME_KEY = "agentregistry.googleapis.com/system/RuntimeReference"


# Reading


@dataclass(frozen=True)
class RegistryEntry:
    """One registry agent, with only the fields ACC uses."""

    project: str
    location: str
    name: str
    agent_id: str
    display_name: str
    description: str
    # `//<service>.googleapis.com/projects/<number>/...` of the runtime, or "".
    runtime: str
    url: str | None
    interfaces: tuple[str, ...] = ()


@dataclass(frozen=True)
class RegistryRead:
    """The entries found, the record listings, and what went wrong."""

    entries: tuple[RegistryEntry, ...]
    # Home project -> object name -> the object's custom metadata.
    records: Mapping[str, Mapping[str, Mapping[str, str]]]
    regions: tuple[str, ...]
    notes: tuple[str, ...]


def list_entries(
    client: GcpClient,
    project: str,
    location: str,
    *,
    members_only: bool,
    max_pages: int | None = None,
) -> tuple[list[RegistryEntry], bool]:
    """The entries of one project and location, page after page, and whether pages were left.

    With `members_only`, only entries whose description holds the marker.
    """
    url = f"{REGISTRY_API_BASE}/projects/{project}/locations/{location}/agents"
    params: dict[str, Any] = {"pageSize": PAGE_SIZE, "fields": _AGENT_FIELDS}
    if members_only:
        params["filter"] = MARKER_FILTER
    return _paged(
        project,
        location,
        max_pages,
        lambda page: client.get_json(project, url, params={**params, **page}),
    )


def search_string(text: str) -> str:
    """Free text as a registry search: its words, without the filter grammar's operators and symbols.

    The search parses `searchString` as a filter expression, so `<`, `.`, a
    quote or a bare OR would fail the whole request.
    """
    words = [w for w in re.findall(r"[A-Za-z0-9_-]+", text) if w not in _OPERATORS]
    return " ".join(words[:10])


def search_entries(
    client: GcpClient, project: str, location: str, query: str
) -> list[RegistryEntry]:
    """One page of `agents:search` (up to 100 matches) in one project and location."""
    url = f"{REGISTRY_API_BASE}/projects/{project}/locations/{location}/agents:search"
    body = {"searchString": query, "pageSize": PAGE_SIZE}
    found, _ = _paged(
        project,
        location,
        1,
        lambda page: client.post_json(
            project, url, params={"fields": _AGENT_FIELDS}, json_body={**body, **page}
        ),
    )
    return found


def _paged(
    project: str,
    location: str,
    max_pages: int | None,
    fetch: Callable[[dict[str, str]], Any],
) -> tuple[list[RegistryEntry], bool]:
    entries: list[RegistryEntry] = []
    token: str | None = None
    pages = 0
    while max_pages is None or pages < max_pages:
        payload = fetch({"pageToken": token} if token else {})
        pages += 1
        if not isinstance(payload, Mapping):
            return entries, False
        for raw in payload.get("agents") or []:
            entry = _entry(project, location, raw)
            if entry is not None:
                entries.append(entry)
        token = payload.get("nextPageToken")
        if not isinstance(token, str) or not token:
            return entries, False
    return entries, True


def _entry(project: str, location: str, raw: Any) -> RegistryEntry | None:
    if not isinstance(raw, Mapping) or not isinstance(raw.get("name"), str):
        return None
    runtime = ((raw.get("attributes") or {}).get(_RUNTIME_KEY) or {}).get("uri")
    interfaces = tuple(
        i["url"]
        for p in raw.get("protocols") or []
        if isinstance(p, Mapping)
        for i in p.get("interfaces") or []
        if isinstance(i, Mapping) and isinstance(i.get("url"), str)
    )
    return RegistryEntry(
        project=project,
        location=location,
        name=raw["name"],
        agent_id=str(raw.get("agentId") or raw["name"]),
        display_name=str(raw.get("displayName") or raw["name"].rsplit("/", 1)[-1]),
        description=str(raw.get("description") or ""),
        runtime=runtime if isinstance(runtime, str) else "",
        url=interfaces[0] if interfaces else None,
        interfaces=interfaces,
    )


def list_records(client: GcpClient, home: str) -> dict[str, Mapping[str, str]]:
    """Each `registry/` object's custom metadata, from one listing (no object reads)."""
    return list_registry_records(client, home)


def list_locations(client: GcpClient, project: str) -> list[str]:
    """Every Agent Registry location id (`global`, `us-central1`, ...), as `project` sees them."""
    from google.agents.cli._credentials import current_person

    # Only cache live GCP transport; tests using fake `_transport` expect direct calls.
    use_cache = getattr(client, "_transport", None) is None
    person = current_person()
    loc_key = (person.email if person is not None else "", project)
    if use_cache:
        now = time.monotonic()
        with _locations_lock:
            cached = _locations_cache.get(loc_key)
            if cached is not None and cached[0] > now:
                return list(cached[1])

    url = f"{REGISTRY_API_BASE}/projects/{project}/locations"
    found: list[str] = []
    token: str | None = None
    for _ in range(MAX_LOCATION_PAGES):
        params: dict[str, Any] = {"pageSize": PAGE_SIZE}
        if token:
            params["pageToken"] = token
        payload = client.get_json(project, url, params=params)
        if not isinstance(payload, Mapping):
            break
        for item in payload.get("locations") or []:
            location = item.get("locationId") if isinstance(item, Mapping) else None
            if isinstance(location, str) and _LOCATION.fullmatch(location):
                found.append(location)
        token = payload.get("nextPageToken")
        if not isinstance(token, str) or not token:
            break
    deduped = tuple(dict.fromkeys(found))
    if use_cache and deduped:
        expires = time.monotonic() + _LOCATIONS_TTL_SECONDS
        with _locations_lock:
            if len(_locations_cache) >= _LOCATIONS_MAX_PROJECTS:
                oldest = min(_locations_cache, key=lambda k: _locations_cache[k][0])
                _locations_cache.pop(oldest, None)
            _locations_cache[loc_key] = (expires, deduped)
    return list(deduped)


def read_registry(
    client: GcpClient,
    *,
    projects: Sequence[str],
    homes: Sequence[str],
    regions: Sequence[str],
    members_only: bool,
    query: str | None = None,
    on_records: Callable[[Mapping[str, Mapping[str, Mapping[str, str]]]], None]
    | None = None,
) -> RegistryRead:
    """The registry entries of `projects`, and the home buckets' records.

    Every call runs at once: the registry list (or, with `query`, one search
    page) of each project and region, and each home bucket's listing. `regions`
    (the repos' regions and global) are read first, then any other region a
    record names, so a record is never ignored for its region alone. Without
    `members_only` every Agent Registry location is read, since an entry
    without the marker names no region; when `len(checked) > 1`, a `403` on
    the first location short-circuits the remaining locations for that
    project into one project-level permission note. `on_records` gets the
    listings as soon as they are in, while the registry calls still run.
    """
    notes: list[str] = []
    ordered_projects = list(dict.fromkeys(projects))
    checked = list(dict.fromkeys(regions))
    if not members_only and ordered_projects:
        checked = list(
            dict.fromkeys([*checked, *_every_locations(client, ordered_projects, notes)])
        )
    workers = (
        min(
            _UNFILTERED_REGISTRY_WORKERS,
            max(HTTP_POOL_SIZE, len(ordered_projects) * len(checked)),
        )
        if not members_only
        else HTTP_POOL_SIZE
    )
    denied_projects: set[str] = set()
    project_results: dict[str, list[tuple[list[RegistryEntry], str | None, bool]]] = {
        p: [] for p in ordered_projects
    }
    with ThreadPoolExecutor(max_workers=workers) as pool:
        listings = {
            home: _submit(pool, _listing, client, home) for home in dict.fromkeys(homes)
        }
        probe_multi_unfiltered = not members_only and len(checked) > 1
        if probe_multi_unfiltered:
            first_loc = checked[0]
            probe_futures = [
                (p, _submit(pool, _region_result, client, p, first_loc, False, query))
                for p in ordered_projects
            ]
            records: dict[str, Mapping[str, Mapping[str, str]]] = {}
            for home, future in listings.items():
                found, note = future.result()
                records[home] = found
                notes += [note] if note else []
            if on_records is not None:
                on_records(records)
            extra = [r for r in record_regions(records) if r not in checked]
            checked += extra
            for p, future in probe_futures:
                found_entries, note, denied = future.result()
                if denied:
                    denied_projects.add(p)
                    notes.append(
                        f"Cannot read Agent Registry in {p} "
                        "(grant roles/agentregistry.viewer)."
                    )
                else:
                    project_results[p].append((found_entries, note, denied))
            rest_futures = [
                (p, _submit(pool, _region_result, client, p, loc, False, query))
                for p in ordered_projects
                if p not in denied_projects
                for loc in [*checked[1:], *extra]
            ]
            for p, future in rest_futures:
                project_results[p].append(future.result())
        else:
            list_futures = [
                (
                    p,
                    _submit(pool, _region_result, client, p, loc, members_only, query),
                )
                for p in ordered_projects
                for loc in checked
            ]
            records = {}
            for home, future in listings.items():
                found, note = future.result()
                records[home] = found
                notes += [note] if note else []
            if on_records is not None:
                on_records(records)
            extra = [r for r in record_regions(records) if r not in checked]
            checked += extra
            list_futures += [
                (
                    p,
                    _submit(pool, _region_result, client, p, loc, members_only, query),
                )
                for p in ordered_projects
                for loc in extra
            ]
            for p, future in list_futures:
                project_results[p].append(future.result())

    entries: list[RegistryEntry] = []
    for p in ordered_projects:
        if p in denied_projects:
            continue
        results = project_results[p]
        if len(results) > 1 and all(denied for _, _, denied in results):
            notes.append(
                f"Cannot read Agent Registry in {p} (grant roles/agentregistry.viewer)."
            )
            continue
        for found_entries, note, _ in results:
            entries += found_entries
            if note:
                notes.append(note)
    return RegistryRead(tuple(entries), records, tuple(checked), tuple(notes))


def _every_locations(
    client: GcpClient, projects: Sequence[str], notes: list[str]
) -> list[str]:
    first_error: tuple[str, str] | None = None
    for project in projects:
        try:
            return list_locations(client, project)
        except (GcpHttpError, click.ClickException) as e:
            if first_error is None:
                first_error = (project, e.message)
    if first_error is not None:
        failed_project, message = first_error
        notes.append(
            f"Could not list the Agent Registry locations of {failed_project}, so only the "
            f"regions your repos and records name were read: {message}"
        )
    return []


def _every_location(client: GcpClient, project: str, notes: list[str]) -> list[str]:
    return _every_locations(client, [project], notes)


def _submit(pool: ThreadPoolExecutor, fn: Callable[..., Any], *args: Any) -> Any:
    # Each call runs in a copy of the caller's context, so on the team
    # instance it reads as the same person.
    return pool.submit(contextvars.copy_context().run, fn, *args)


def _listing(
    client: GcpClient, home: str
) -> tuple[Mapping[str, Mapping[str, str]], str | None]:
    bucket = catalog_bucket_name(home)
    try:
        return list_records(client, home), None
    except GcpHttpError as e:
        if e.status_code == 404:
            return {}, None
        if e.status_code == 403:
            return {}, (
                f"Cannot read gs://{bucket} in project {home} "
                "(grant roles/storage.objectViewer)."
            )
        return {}, f"Could not read gs://{bucket}: {e.message}"
    except click.ClickException as e:
        return {}, f"Could not read gs://{bucket}: {e.message}"


def _region_result(
    client: GcpClient,
    project: str,
    location: str,
    members_only: bool,
    query: str | None,
) -> tuple[list[RegistryEntry], str | None, bool]:
    try:
        if query is not None:
            return search_entries(client, project, location, query), None, False
        if members_only:
            found, _ = list_entries(client, project, location, members_only=True)
            return found, None, False
        found, more = list_entries(
            client,
            project,
            location,
            members_only=False,
            max_pages=MAX_UNFILTERED_PAGES,
        )
        note = (
            f"Listed the first {len(found)} entries of Agent Registry in "
            f"{project}/{location}; the rest are not shown."
            if more
            else None
        )
        return found, note, False
    except GcpHttpError as e:
        if e.status_code == 403:
            return (
                [],
                (
                    f"Cannot read Agent Registry in {project}/{location} "
                    "(grant roles/agentregistry.viewer)."
                ),
                True,
            )
        return (
            [],
            f"Could not read Agent Registry in {project}/{location}: {e.message}",
            False,
        )
    except click.ClickException as e:
        return (
            [],
            f"Could not read Agent Registry in {project}/{location}: {e.message}",
            False,
        )


def _region(
    client: GcpClient,
    project: str,
    location: str,
    members_only: bool,
    query: str | None,
) -> tuple[list[RegistryEntry], str | None]:
    entries, note, _ = _region_result(client, project, location, members_only, query)
    return entries, note


def list_marked_entries(
    client: GcpClient, project: str, location: str
) -> tuple[list[RegistryEntry], str | None]:
    """Marked registry entries of one `(project, location)`, or `([], note)` on read failure."""
    return _region(client, project, location, members_only=True, query=None)


def entry_targets(
    records_by_home: Mapping[str, Mapping[str, Mapping[str, str]]],
    homes: Sequence[str],
) -> list[tuple[str, str]]:
    """Distinct `(project, location)` pairs in `homes` implied by these records' `entry` fields."""
    ordered_homes = list(dict.fromkeys(h for h in homes if h))
    home_set = set(ordered_homes)
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(project: str, location: str) -> None:
        pair = (project, location)
        if pair not in seen:
            seen.add(pair)
            pairs.append(pair)

    for listing in records_by_home.values():
        for meta in listing.values():
            match = valid_entry(meta.get("entry", ""))
            if not match:
                continue
            entry_project, location = match.group(1), match.group(2)
            if not _LOCATION.fullmatch(location):
                continue
            if entry_project.isdigit():
                # Agent Runtime entries carry a project number; prefer `meta["project"]`
                # when it names a home, else check every home at that location.
                rec_proj = meta.get("project", "")
                if rec_proj and rec_proj in home_set:
                    add(rec_proj, location)
                else:
                    for home in ordered_homes:
                        add(home, location)
            elif entry_project in home_set:
                add(entry_project, location)
    return pairs


def marked_records(
    client: GcpClient,
    records_by_home: Mapping[str, Mapping[str, Mapping[str, str]]],
    homes: Sequence[str],
    notes: list[str],
    *,
    fetch_entries: Callable[[str, str], tuple[list[RegistryEntry], str | None]]
    | None = None,
) -> dict[str, dict[str, Mapping[str, str]]]:
    """Subset of `records_by_home` that a listed marked Agent Registry entry points to.

    Reads only the `(project, location)` pairs implied by the records' `entry`
    fields, joins them through `join()`, and fails closed with a note on any
    registry read error (such as 403) without raising.
    """
    if not any(records_by_home.values()):
        return {}
    pairs = entry_targets(records_by_home, homes)
    if not pairs:
        return {}
    fetch = fetch_entries or (lambda proj, loc: list_marked_entries(client, proj, loc))
    entries: list[RegistryEntry] = []
    read_notes: list[str] = []
    if len(pairs) == 1:
        found, note = fetch(*pairs[0])
        entries.extend(found)
        if note:
            read_notes.append(note)
    else:
        with ThreadPoolExecutor(max_workers=min(HTTP_POOL_SIZE, len(pairs))) as pool:
            futures = [_submit(pool, fetch, proj, loc) for proj, loc in pairs]
            for future in futures:
                found, note = future.result()
                entries.extend(found)
                if note:
                    read_notes.append(note)
    locations_read = tuple(dict.fromkeys(loc for _, loc in pairs))
    read = RegistryRead(
        entries=tuple(entries),
        records=records_by_home,
        regions=locations_read,
        notes=tuple(read_notes),
    )
    joined = join(read, homes, include_unmarked=False)
    verified: dict[str, dict[str, Mapping[str, str]]] = {}
    for home, meta in joined.records:
        dep_raw = meta.get("deployment_id")
        dep_id = dep_raw if isinstance(dep_raw, str) and dep_raw else None
        name = record_path(home, meta["agent"], meta["env"], deployment_id=dep_id).name
        verified.setdefault(home, {})[name] = meta
    notes.extend(n for n in read_notes if n not in notes)
    return verified


def record_regions(records: Mapping[str, Mapping[str, Mapping[str, str]]]) -> list[str]:
    """The locations the records' resources and entries are in, first seen first, at most `MAX_RECORD_REGIONS`."""
    found: list[str] = []
    for listing in records.values():
        for meta in listing.values():
            for key in ("entry", "resource"):
                match = _RESOURCE.match(meta.get(key, ""))
                region = match.group(2) if match else None
                if region and _LOCATION.fullmatch(region) and region not in found:
                    found.append(region)
    return found[:MAX_RECORD_REGIONS]


def check_region(value: str) -> str:
    """`value` as a location name (`global` or a region), or a ClickException."""
    if value != GLOBAL and not _REGION.fullmatch(value):
        raise click.ClickException(
            f"Region {value!r} is not a location name: use one such as us-central1, "
            "or global."
        )
    return value


# Joining


@dataclass(frozen=True)
class Joined:
    """Record rows' raw metadata with their home, extra rows, and notes."""

    records: tuple[tuple[str, Mapping[str, str]], ...]
    rows: tuple[dict[str, Any], ...]
    notes: tuple[str, ...]


_RECONCILE_MAX_AGE_SECONDS = 300.0
_RECONCILE_MAX_FUTURE_SECONDS = 60.0


def _parse_iso_utc(raw: str | None) -> datetime.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return parsed.astimezone(datetime.UTC)


def _runtime_engine_key(runtime_uri: str) -> tuple[str, str] | None:
    match = _RUNTIME_REF.match(runtime_uri)
    if not match or match.group(4) != "reasoningEngines":
        return None
    return match.group(3), match.group(5)


def _entry_engine_key(entry_name: str) -> tuple[str, str] | None:
    match = valid_entry(entry_name)
    if not match or match.group(3) != "reasoningEngines":
        return None
    return match.group(2), match.group(4)


def join(
    read: RegistryRead,
    homes: Sequence[str],
    *,
    include_unmarked: bool,
    reconcile_engine: Callable[[str, str], str | None] | None = None,
    now: datetime.datetime | None = None,
) -> Joined:
    """Each marked entry with its record, per the consistency rules.

    Entry and record: the record's row. Entry, no record: a row from the
    entry's own fields, `registered, no record`. Record, no entry: ignored, with
    a note (unless a fresh `<5 min` `agent_runtime` record reconciles against the
    live engine description while Agent Registry catches up). No marker: hidden
    unless `include_unmarked`, then `unlisted`.
    """
    joined: list[tuple[str, Mapping[str, str]]] = []
    rows: list[dict[str, Any]] = []
    unmarked_keys: dict[int, tuple[str, str] | None] = {}
    notes = list(read.notes)
    used: set[tuple[str, str]] = set()
    seen_ids: set[str] = set()
    for entry in read.entries:
        if entry.agent_id in seen_ids:
            continue
        seen_ids.add(entry.agent_id)
        url = parse_marker(entry.description)
        if url is None:
            if include_unmarked:
                unmarked_keys[len(rows)] = _runtime_engine_key(entry.runtime)
                rows.append(_entry_row(entry, "unlisted"))
            continue
        try:
            path = check_record_url(url, homes)
        except MarkerError as e:
            notes.append(f"Skipped {entry.display_name} ({entry.name}): its marker {e}.")
            continue
        meta = read.records.get(path.home, {}).get(path.name)
        if meta is None:
            if _is_none_entry(entry):
                hint = (
                    f"Run `agents-cli hub add --agent <name> --catalog-project {path.home} "
                    "--environment <env> ...` to write it again, or delete the registry "
                    f"Service {_resource(entry) or entry.name}."
                )
            else:
                hint = (
                    f"Run `agents-cli hub add {_resource(entry) or entry.name} "
                    "--agent <name> --environment <env>` to write it again."
                )
            notes.append(
                f"{entry.display_name} is in Agent Registry but {path.url} is missing. "
                f"{hint}"
            )
            rows.append(_entry_row(entry, REGISTERED_NO_RECORD))
            continue
        problem = record_problem(meta, path) or (
            None
            if _same_entry(meta.get("entry", ""), entry)
            else f"it names another registry entry ({meta.get('entry') or 'none'})"
        )
        used.add((path.home, path.name))
        if problem:
            notes.append(f"Skipped {path.url} for {entry.display_name}: {problem}.")
            rows.append(_entry_row(entry, REGISTERED_NO_RECORD))
            continue
        joined.append((path.home, meta))

    if reconcile_engine is not None:
        current = now or datetime.datetime.now(tz=datetime.UTC)
        fresh: list[tuple[str, str, Mapping[str, str], str]] = []
        for home, listing in read.records.items():
            for name, meta in listing.items():
                if (home, name) in used:
                    continue
                if meta.get("target") != "agent_runtime":
                    continue
                entry_res = meta.get("entry", "")
                if not ENGINE.fullmatch(entry_res) or meta.get("resource") != entry_res:
                    continue
                if record_problem(meta, RecordPath(home, name)) is not None:
                    continue
                written_dt = _parse_iso_utc(meta.get("written_at"))
                if written_dt is None:
                    continue
                max_age = (
                    float(DEPLOYING_STALE_SECONDS)
                    if meta.get("deploy_state") == "deploying"
                    else _RECONCILE_MAX_AGE_SECONDS
                )
                age = (current - written_dt).total_seconds()
                if -_RECONCILE_MAX_FUTURE_SECONDS <= age < max_age:
                    fresh.append((home, name, meta, entry_res))
        if fresh:
            descriptions: list[str | None]
            if len(fresh) == 1:
                descriptions = [reconcile_engine(fresh[0][3], fresh[0][0])]
            else:
                with ThreadPoolExecutor(
                    max_workers=min(HTTP_POOL_SIZE, len(fresh))
                ) as pool:
                    futures = [
                        _submit(pool, reconcile_engine, item[3], item[0])
                        for item in fresh
                    ]
                    descriptions = [f.result() for f in futures]
            reconciled_keys: set[tuple[str, str]] = set()
            for (home, name, meta, entry_res), live_desc in zip(
                fresh, descriptions, strict=True
            ):
                if (
                    live_desc is not None
                    and parse_marker(live_desc) == RecordPath(home, name).url
                ):
                    used.add((home, name))
                    joined.append((home, meta))
                    key = _entry_engine_key(entry_res)
                    if key is not None:
                        reconciled_keys.add(key)
            if reconciled_keys and unmarked_keys:
                rows = [
                    row
                    for idx, row in enumerate(rows)
                    if unmarked_keys.get(idx) not in reconciled_keys
                ]

    checked = set(read.regions)
    for home, listing in read.records.items():
        for name, meta in listing.items():
            if (home, name) in used:
                continue
            location = _location(meta.get("entry", "")) or _location(
                meta.get("resource", "")
            )
            why = (
                f"its region {location} was not read (at most {MAX_RECORD_REGIONS} "
                "regions named by records are)"
                if location and location not in checked
                else "no registry entry in a region read points to it, so it is not shown"
            )
            notes.append(f"Ignored gs://{catalog_bucket_name(home)}/{name}: {why}.")
    return Joined(tuple(joined), tuple(rows), tuple(notes))


def _same_entry(recorded: str, entry: RegistryEntry) -> bool:
    """Whether a record's `entry` is this registry entry's runtime (project id or number)."""
    have = _RUNTIME_REF.match(entry.runtime)
    want = valid_entry(recorded)
    if not have or not want:
        return False
    _, number, location, collection, rid = have.groups()
    project, w_location = want.group(1), want.group(2)
    w_collection = want.group(3) or want.group(5)
    w_id = want.group(4) or want.group(6)
    return project in (entry.project, number) and (location, collection, rid) == (
        w_location,
        w_collection,
        w_id,
    )


def _resource(entry: RegistryEntry) -> str | None:
    """The runtime resource as `projects/<id>/locations/...`, if the entry has one."""
    match = _RUNTIME_REF.match(entry.runtime)
    if not match:
        return None
    _, _, location, collection, rid = match.groups()
    return f"projects/{entry.project}/locations/{location}/{collection}/{rid}"


def _location(resource: str) -> str | None:
    match = _RESOURCE.match(resource)
    return match.group(2) if match else None


def no_endpoint_url(sid: str) -> str:
    """The placeholder interface URL of the `none` Service `sid`."""
    return f"{NO_ENDPOINT_URL}/{sid}"


def _is_none_entry(entry: RegistryEntry) -> bool:
    """Whether a registry entry is a `none` (no-endpoint) Service created by ACC."""
    return len(entry.interfaces) == 1 and entry.interfaces[0].startswith(
        f"{NO_ENDPOINT_URL}/"
    )


def wait_operation(client: GcpClient, project: str, operation: Any, what: str) -> None:
    """Block until a registry long-running operation is done; raise its error.

    Create and update answer with an operation that can still fail (an interface
    URL in use, for example), so nothing is written to the catalog before it ends.
    """
    deadline = time.monotonic() + OPERATION_TIMEOUT_SECONDS
    op = operation if isinstance(operation, Mapping) else {}
    while not op.get("done"):
        name = op.get("name")
        if not isinstance(name, str) or not name or time.monotonic() > deadline:
            raise click.ClickException(
                f"Agent Registry did not finish {what} in "
                f"{OPERATION_TIMEOUT_SECONDS} s; run the command again."
            )
        time.sleep(1)
        polled = client.get_json(project, f"{REGISTRY_API_BASE}/{name}")
        op = polled if isinstance(polled, Mapping) else {}
    error = op.get("error")
    if isinstance(error, Mapping):
        raise click.ClickException(
            f"Agent Registry refused {what}: {error.get('message') or error}"
        )


def _entry_row(entry: RegistryEntry, state: str) -> dict[str, Any]:
    """A row from the registry's own fields, shaped like `fleet.unlisted_row`: no env, no repo."""
    resource = _resource(entry)
    resource_tail = (resource or entry.name).rsplit("/", 1)[-1]
    raw_name = entry.display_name.strip() or resource_tail
    agent_slug = slugify_agent_name(raw_name, fallback=resource_tail)
    if _is_none_entry(entry):
        row: dict[str, Any] = {
            "agent": agent_slug,
            "target": NONE,
            "where": entry.project,
            "project": entry.project,
            "state": state,
            "you_can": ["view"],
            "stage": "Build",
            "url": resource or entry.name,
        }
        if raw_name != agent_slug:
            row["display_name"] = raw_name
        return row
    match = _RUNTIME_REF.match(entry.runtime)
    collection = match.group(4) if match else None
    target = target_for_resource_collection(collection)
    location = match.group(3) if match else entry.location
    can_chat = (
        state == UNLISTED
        and resource is not None
        and target_supports(target, "runtime_proxy")
    )
    row = {
        "agent": agent_slug,
        "target": target,
        "where": f"{entry.project} / {location}",
        "project": entry.project,
        "state": state,
        "you_can": ["view", "chat"] if can_chat else ["view"],
        "stage": "Dev",
        "url": resource or entry.url or entry.name,
    }
    if location:
        row["region"] = location
    if raw_name != agent_slug:
        row["display_name"] = raw_name
    if (
        resource
        and entry.url
        and entry.url != resource
        and entry.url.startswith("https://")
    ):
        row["service_url"] = entry.url
    return row


# Writing


def ensure_engine_marker(client: GcpClient, engine: str, path: RecordPath) -> bool:
    """Put the marker in an Agent Runtime engine's description, keeping its text; True if it changed.

    Agent Runtime copies the description into the engine's registry entry. The
    record's home project is billed, as the engine name may hold a project number.
    """
    description, etag = _engine_description(client, engine, path.home)
    wanted = with_marker(description, path)
    if wanted == description:
        return False
    _patch_engine(client, engine, path.home, wanted, etag)
    return True


def remove_engine_marker(
    client: GcpClient, engine: str, billing: str, path: RecordPath
) -> bool:
    """Take this record's marker out of an engine's description; True if it was there.

    A marker that names another record is left alone.
    """
    description, etag = _engine_description(client, engine, billing)
    kept = without_marker(description, path)
    if kept == description.strip():
        return False
    _patch_engine(client, engine, billing, kept, etag)
    return True


def read_engine_description_for_join(
    client: GcpClient, engine: str, billing: str
) -> str | None:
    """Read an engine's live description for fresh-deploy marker reconciliation; None on error."""
    try:
        current = client.get_json(
            billing, _engine_url(engine), params={"fields": "description"}
        )
    except (GcpHttpError, click.ClickException):
        return None
    if not isinstance(current, Mapping):
        return None
    desc = current.get("description")
    return str(desc) if isinstance(desc, str) else ""


def _engine_description(
    client: GcpClient, engine: str, billing: str
) -> tuple[str, str | None]:
    """The engine's description and etag, read together so the patch can't overwrite a newer edit."""
    current = client.get_json(
        billing, _engine_url(engine), params={"fields": "description,etag"}
    )
    if not isinstance(current, Mapping):
        return "", None
    etag = current.get("etag")
    return str(current.get("description") or ""), etag if isinstance(etag, str) else None


def _patch_engine(
    client: GcpClient, engine: str, billing: str, description: str, etag: str | None
) -> None:
    body: dict[str, str] = {"description": description}
    if etag:
        # ReasoningEngine fails the update when the etag no longer matches.
        body["etag"] = etag
    client.patch_json(
        billing,
        _engine_url(engine),
        params={"updateMask": "description"},
        json_body=body,
    )


def _engine_url(engine: str) -> str:
    _, location = _project_location(engine, "reasoningEngines")
    return f"https://{location}-aiplatform.googleapis.com/v1/{engine}"


def engine_other_record(
    client: GcpClient, engine: str, billing: str, path: RecordPath
) -> str | None:
    """The other record an engine's description already names, if any."""
    description, _ = _engine_description(client, engine, billing)
    return other_record(description, path)


def service_other_record(client: GcpClient, service: str, path: RecordPath) -> str | None:
    """The other record an existing registry Service's description names; None if none or no Service."""
    project, _ = _project_location(service, "services")
    try:
        current = client.get_json(
            project, f"{REGISTRY_API_BASE}/{service}", params={"fields": "description"}
        )
    except GcpHttpError as e:
        if e.status_code == 404:
            return None
        raise
    description = current.get("description") if isinstance(current, Mapping) else None
    return other_record(description if isinstance(description, str) else None, path)


def engine_marker_state(client: GcpClient, engine: str, path: RecordPath) -> str:
    """What marking `engine` would do: `'unchanged'` if already marked for `path`, else `'mark'`."""
    try:
        description, _ = _engine_description(client, engine, path.home)
    except GcpHttpError as e:
        if e.status_code == 404:
            return "mark"
        raise
    return "unchanged" if with_marker(description, path) == description else "mark"


def service_marker_state(client: GcpClient, service: str, path: RecordPath) -> str:
    """What ensuring `service` would do: `'create'`, `'mark'`, or `'unchanged'`."""
    project, _ = _project_location(service, "services")
    try:
        current = client.get_json(
            project, f"{REGISTRY_API_BASE}/{service}", params={"fields": "description"}
        )
    except GcpHttpError as e:
        if e.status_code == 404:
            return "create"
        raise
    description = str(
        (current.get("description") if isinstance(current, Mapping) else None) or ""
    )
    return "unchanged" if with_marker(description, path) == description else "mark"


def ensure_service(
    client: GcpClient,
    *,
    project: str,
    location: str,
    sid: str,
    display_name: str,
    url: str,
    path: RecordPath,
    description: str = "",
    adopt_unmarked: bool = True,
) -> str:
    """Register `url` as a no-spec agent Service with the marker, or mark the one there; its resource name.

    An existing Service with another endpoint is never changed. With
    `adopt_unmarked=False`, an existing unmarked Service or one with a different
    interface list is refused instead of adopted.
    """
    if not _SERVICE_ID.fullmatch(sid):
        raise click.ClickException(
            f"Service id {sid!r} is not 4 to 63 lowercase letters, digits or hyphens."
        )
    check_region(location)
    name = f"projects/{project}/locations/{location}/services/{sid}"
    endpoint = f"{REGISTRY_API_BASE}/{name}"
    try:
        current = client.get_json(project, endpoint)
    except GcpHttpError as e:
        if e.status_code != 404:
            raise
        operation = client.post_json(
            project,
            f"{REGISTRY_API_BASE}/projects/{project}/locations/{location}/services",
            params={"serviceId": sid},
            json_body={
                "displayName": display_name[:63],
                "description": with_marker(description, path),
                "agentSpec": {"type": "NO_SPEC"},
                "interfaces": [{"url": url, "protocolBinding": "HTTP_JSON"}],
            },
        )
        wait_operation(client, project, operation, f"creating {name}")
        return name
    raw_interfaces = (
        current.get("interfaces") or [] if isinstance(current, Mapping) else []
    )
    urls = {i.get("url") for i in raw_interfaces if isinstance(i, Mapping)}
    if urls != {url} or (not adopt_unmarked and len(raw_interfaces) != 1):
        raise click.ClickException(
            f"Agent Registry already has {name} for another endpoint. Pick another "
            "agent name, or remove that Service first."
        )
    current_description = str(current.get("description") or "")
    if not adopt_unmarked and parse_marker(current_description) is None:
        raise click.ClickException(
            f"Agent Registry already has {name} without an ACC marker. Pick another "
            "agent name, or remove that Service first."
        )
    wanted = with_marker(current_description, path)
    if wanted != current_description:
        operation = client.patch_json(
            project,
            endpoint,
            params={"updateMask": "description"},
            json_body={"description": wanted},
        )
        wait_operation(client, project, operation, f"marking {name}")
    return name


def delete_service(client: GcpClient, service: str) -> bool:
    """Delete a registry Service; False if it was already gone (404)."""
    project, _ = _project_location(service, "services")
    try:
        client.delete(project, f"{REGISTRY_API_BASE}/{service}")
    except GcpHttpError as e:
        if e.status_code == 404:
            return False
        raise
    return True


def remove_none_service(client: GcpClient, service: str, path: RecordPath) -> bool:
    """Delete a `none` registry Service only if it is ours; otherwise strip only our marker.

    GETs the Service first so a bucket-writable record cannot trigger deletion of
    a foreign Service that happens to sit at the computed `none-` id.
    """
    project, _ = _project_location(service, "services")
    endpoint = f"{REGISTRY_API_BASE}/{service}"
    try:
        current = client.get_json(project, endpoint)
    except GcpHttpError as e:
        if e.status_code == 404:
            return False
        raise
    description = str((current or {}).get("description") or "")
    raw_interfaces = (
        current.get("interfaces") or [] if isinstance(current, Mapping) else []
    )
    interfaces = [i.get("url") for i in raw_interfaces if isinstance(i, Mapping)]
    if (
        parse_marker(description) == path.url
        and strip_marker(description) == NO_ENDPOINT_DESCRIPTION
        and interfaces == [no_endpoint_url(service.rsplit("/", 1)[-1])]
    ):
        return delete_service(client, service)
    return remove_service_marker(client, service, path)


def remove_service_marker(
    client: GcpClient,
    service: str,
    path: RecordPath,
    *,
    delete_if_ours: bool = False,
) -> bool:
    """Take this record's marker out of a registry Service's description; True if it changed.

    A marker that names another record is left alone. With `delete_if_ours`,
    deletes the Service instead only when `path`'s marker is present and the
    stripped description equals `URL_SERVICE_DESCRIPTION` (created by agents-cli,
    never an adopted or foreign Service).
    """
    project, _ = _project_location(service, "services")
    endpoint = f"{REGISTRY_API_BASE}/{service}"
    current = client.get_json(project, endpoint, params={"fields": "description"})
    description = str((current or {}).get("description") or "")
    kept = without_marker(description, path)
    if kept == description.strip():
        return False
    if (
        delete_if_ours
        and parse_marker(description) == path.url
        and strip_marker(description) == URL_SERVICE_DESCRIPTION
    ):
        delete_service(client, service)
        return True
    client.patch_json(
        project,
        endpoint,
        params={"updateMask": "description"},
        json_body={"description": kept},
    )
    return True


def _project_location(resource: str, collection: str) -> tuple[str, str]:
    match = _RESOURCE.match(resource)
    if not match or match.group(3) != collection:
        raise click.ClickException(
            f"{resource!r} is not projects/P/locations/L/{collection}/ID."
        )
    check_region(match.group(2))
    return match.group(1), match.group(2)
