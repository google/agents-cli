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

"""Which agents exist, as `agents-list/v1` rows.

The fleet is the person's local repos plus catalog records in each home
project's `gs://<home>-agents-cli` bucket, plus rows from installed
extensions' `hub <ext> agents list --json` hooks. Local repo scanning lives in
`_local_repos.py`; this module merges that snapshot with a `RemoteFn` the caller
passes in. Without one, the list is local only and names the catalog projects
in a note.

`agents-cli hub agents list --json` prints this result, and `GET /api/v1/agents`
runs that command, so the terminal and ACC never disagree.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from google.agents.cli._local_repos import LocalWorkspace, scan_local_workspace
from google.agents.cli.hub.fleet import (
    RecordEntry,
    RemoteData,
    merge_rows,
    record_row,
    sort_rows,
)
from google.agents.cli.hub.local_store import (
    LocalRecordStore,
    is_team_host,
    local_registry_dir,
)
from google.agents.cli.hub.tiers import EnvSpec, declared_env_specs

AGENTS_LIST_SCHEMA = "agents-list/v1"

# Reads the catalogs of the given projects, the connected project and the
# extension hooks; problems go into the notes list.
RemoteFn = Callable[[Sequence[str], list[str]], RemoteData]
OnLocalFn = Callable[
    [list[dict[str, Any]], list[str], list[dict[str, Any]]],
    None,
]
OnManifestEnvsFn = Callable[[Mapping[tuple[str, str], EnvSpec]], None]


@runtime_checkable
class _WorkspaceRemote(Protocol):
    """A `RemoteFn` that reuses the already-scanned `LocalWorkspace`."""

    def read_workspace(
        self, workspace: LocalWorkspace, notes: list[str]
    ) -> RemoteData: ...


def _invoke_remote(
    remote: RemoteFn, workspace: LocalWorkspace, notes: list[str]
) -> RemoteData:
    if isinstance(remote, _WorkspaceRemote):
        return remote.read_workspace(workspace, notes)
    return remote(workspace.config.projects, notes)


def _local_record_rows(user_config_dir: Path, notes: list[str]) -> list[dict[str, Any]]:
    """Rows built from local registry records; empty on the team instance."""
    if is_team_host():
        return []
    store = LocalRecordStore(local_registry_dir(user_config_dir))
    return [
        record_row(RecordEntry("", rec.raw, rec.object_name, local=True), {})
        for rec in store.list(notes)
    ]


def read_agents(
    project_dir: Path,
    user_config_dir: Path,
    remote: RemoteFn | None = None,
    on_local: OnLocalFn | None = None,
    on_manifest_envs: OnManifestEnvsFn | None = None,
    *,
    on_workspace: Callable[[LocalWorkspace], None] | None = None,
) -> tuple[dict[str, Any], RemoteData | None]:
    """Return `(agents-list/v1 document, RemoteData | None)` for this person on this machine.

    `on_local` gets the local rows, notes, and local record rows before `remote` runs.
    """
    workspace = scan_local_workspace(project_dir, user_config_dir)
    if on_workspace is not None:
        on_workspace(workspace)
    rows = workspace.rows()
    notes = list(workspace.notes)
    local_record_rows = _local_record_rows(user_config_dir, notes)
    env_specs = declared_env_specs(workspace.repos)
    if remote is None:
        for project in workspace.config.projects:
            notes.append(
                f"Did not read the catalog of project {project}: this listing is "
                "local repos only."
            )
    if on_manifest_envs is not None:
        on_manifest_envs(env_specs)
    if on_local is not None:
        on_local(rows, list(notes), local_record_rows)
    unread: tuple[Mapping[str, Any], ...] = ()
    remote_data: RemoteData | None = None
    if remote is not None:
        remote_data = _invoke_remote(remote, workspace, notes)
        rows = merge_rows(
            rows,
            remote_data,
            local_record_rows=local_record_rows,
            env_specs=env_specs,
        )
        unread = remote_data.unread
    else:
        rows = merge_rows(
            rows,
            RemoteData(),
            local_record_rows=local_record_rows,
            env_specs=env_specs,
        )
    rows = sort_rows(rows)
    document = {"schema": AGENTS_LIST_SCHEMA, "rows": rows, "notes": notes}
    doc = {**document, "unread": [dict(u) for u in unread]} if unread else document
    return doc, remote_data


def list_agents(
    project_dir: Path,
    user_config_dir: Path,
    remote: RemoteFn | None = None,
    on_local: OnLocalFn | None = None,
    on_manifest_envs: OnManifestEnvsFn | None = None,
) -> dict[str, Any]:
    """The `agents-list/v1` document for this person on this machine."""
    document, _ = read_agents(
        project_dir,
        user_config_dir,
        remote,
        on_local=on_local,
        on_manifest_envs=on_manifest_envs,
    )
    return document


def search_agents(
    project_dir: Path, user_config_dir: Path, words: Sequence[str], remote: RemoteFn
) -> dict[str, Any]:
    """`agents-list/v1` rows that match: local repos whose name holds every word, and what `remote` found."""
    workspace = scan_local_workspace(project_dir, user_config_dir)
    notes = list(workspace.notes)
    needles = [w.lower() for w in words]
    local = [
        row
        for row in workspace.rows()
        if needles and all(n in row["agent"].lower() for n in needles)
    ]
    local_records = [
        row
        for row in _local_record_rows(user_config_dir, notes)
        if needles and all(n in row["agent"].lower() for n in needles)
    ]
    rows = merge_rows(
        local,
        _invoke_remote(remote, workspace, notes),
        local_record_rows=local_records,
        env_specs=declared_env_specs(workspace.repos),
    )
    rows = sort_rows(rows)
    return {"schema": AGENTS_LIST_SCHEMA, "rows": rows, "notes": notes}
