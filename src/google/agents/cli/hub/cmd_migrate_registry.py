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

"""agents-cli hub migrate-registry."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._gcp_client import GcpHttpError
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli._targets import target_supports
from google.agents.cli._trust import require_confirmation
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub import _tab_target, marker, records, registry
from google.agents.cli.hub.membership import cloud_run_url, join_acc
from google.agents.cli.hub.record_check import (
    CLOUD_RUN,
    ENGINE,
    extension_targets,
    is_extension_target,
)
from google.agents.cli.hub.records import CatalogRecord


@dataclass(frozen=True)
class _Step:
    record: CatalogRecord
    # What happens in the registry, or why the record is skipped.
    action: str
    skip: bool
    # The record to write; a Cloud Run URL comes from the Cloud Run Admin API.
    doc: Mapping[str, Any] = field(default_factory=dict)


@click.command("migrate-registry")
@directory_option(
    help="Workspace directory for catalog project discovery (defaults to current directory)."
)
@click.option(
    "--catalog-project",
    "projects",
    multiple=True,
    help="Catalog project (home project) to migrate. Repeat for several. Default: the projects "
    "hub.yaml and your repos name.",
)
@click.option(
    "--dry-run", is_flag=True, default=False, help="Print the plan and write nothing."
)
@require_confirmation(
    "Add the ACC marker to these agents' registry entries and write their records?"
)
def cmd_migrate_registry(
    projects: tuple[str, ...],
    dry_run: bool,
    auto_approve: bool,
    directory: Path | None = None,
) -> None:
    """Move acc-record/v1 records to Agent Registry membership.

    For each record at gs://<project>-agents-cli/agents/<agent>/<env>.json:
    an Agent Runtime agent gets the ACC marker in its engine's description
    (its text stays); a Cloud Run or URL agent is registered as a Service with
    the marker; then the record is written to registry/<agent>~<env>.json.
    The old records stay where they are. Extension fleets are skipped: they
    keep their old record until the fleet registers itself. Touches only the
    engines and services the records name. Exits 1 if any agent failed.

    \b
    Examples:
      agents-cli hub migrate-registry --catalog-project my-agents --dry-run
      agents-cli hub migrate-registry --catalog-project my-agents --yes
    """
    del auto_approve
    homes = list(projects) or list(
        scan_local_workspace(
            directory if directory is not None else Path.cwd(), user_config_root()
        ).projects
    )
    if not homes:
        raise click.UsageError("No home project. Pass --catalog-project.")
    store = records.open_store()
    served = _served_targets()
    failed = 0
    for home in dict.fromkeys(homes):
        records.check_project(home)
        notes: list[str] = []
        found = store.read_records([home], notes)
        if notes:
            raise click.ClickException(
                f"Could not read every record of {home}, so nothing is migrated: "
                + " ".join(notes)
            )
        steps = [_plan(store, home, record, served) for record in found]
        click.echo(f"Project {home}: {len(steps)} records.")
        for step in steps:
            verb = "Skip" if step.skip else ("Would migrate" if dry_run else "Migrate")
            click.echo(f"  {verb} {step.record.agent} ({step.record.env}): {step.action}")
        if dry_run:
            continue
        for step in steps:
            if step.skip:
                continue
            record = step.record
            try:
                where = join_acc(
                    store,
                    home,
                    step.doc,
                    location=_bucket_location(record.resource),
                    retry=f"agents-cli hub migrate-registry --catalog-project {home}",
                )
            except click.ClickException as e:
                failed += 1
                click.echo(f"  Failed {record.agent} ({record.env}): {e.message}")
                continue
            click.echo(f"  Wrote {where}")
    if dry_run:
        click.echo("Dry run, nothing written.")
    elif failed:
        click.echo(f"{failed} agents failed; run the command again to retry them.")
        raise click.exceptions.Exit(1)


def _served_targets() -> set[str]:
    """The extension targets the installed extensions serve."""
    return {
        target
        for spec in _tab_target.load_specs().extensions
        for target in extension_targets(spec.name, spec.serves_targets)
    }


def _plan(
    store: records.CatalogStore, home: str, record: CatalogRecord, served: set[str]
) -> _Step:
    path = marker.record_path(home, record.agent, record.env)
    if is_extension_target(record.target):
        if record.target not in served:
            return _Step(
                record,
                f"its target '{record.target}' is unknown, as no installed extension "
                "serves it",
                True,
            )
        return _Step(record, "an extension's fleet keeps its old record", True)
    if store.read_registry_metadata(home, record.agent, record.env) is not None:
        return _Step(record, f"{path.url} is already there", True)
    try:
        return _registry_step(store, home, record, path)
    except GcpHttpError as e:
        return _Step(record, f"could not read its registry entry: {e.message}", True)


def _registry_step(
    store: records.CatalogStore,
    home: str,
    record: CatalogRecord,
    path: marker.RecordPath,
) -> _Step:
    if record.target == "agent_runtime" and ENGINE.fullmatch(record.resource):
        other = registry.engine_other_record(store.client, record.resource, home, path)
        if other is not None:
            return _Step(record, f"engine {record.resource} already names {other}", True)
        return _Step(
            record,
            f"marker on engine {record.resource}, then {path.url}",
            False,
            record.raw,
        )
    if record.target == "cloud_run" and (match := CLOUD_RUN.fullmatch(record.resource)):
        _, location, service = match.groups()
        name = f"projects/{home}/locations/{location}/services/{registry.service_id(service)}"
        other = registry.service_other_record(store.client, name, path)
        if other is not None:
            return _Step(record, f"{name} already names {other}", True)
        # Never the old record's `url`: anyone who could write the bucket set it.
        try:
            url = cloud_run_url(store, home, record.resource)
        except click.ClickException as e:
            return _Step(record, e.message, True)
        return _Step(
            record,
            f"register {name} for {url} with the marker, then {path.url}",
            False,
            {**record.raw, "url": url},
        )
    if target_supports(record.target, "url_resource") and record.resource.startswith(
        "https://"
    ):
        sid = registry.service_id(f"{record.agent}-{record.env}")
        name = f"projects/{home}/locations/global/services/{sid}"
        other = registry.service_other_record(store.client, name, path)
        if other is not None:
            return _Step(record, f"{name} already names {other}", True)
        return _Step(
            record,
            f"register {name} for {record.resource}, then {path.url}",
            False,
            record.raw,
        )
    return _Step(record, f"{record.resource} cannot go in Agent Registry", True)


def _bucket_location(resource: str) -> str:
    """The bucket exists already for a migrated record; this only matters if it does not."""
    match = re.match(r"^projects/[^/]+/locations/([^/]+)/", resource)
    return match.group(1) if match else records.DEFAULT_BUCKET_LOCATION
