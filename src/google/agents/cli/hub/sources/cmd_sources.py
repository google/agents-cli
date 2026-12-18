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

"""`agents-cli sources` commands: inspect readiness and run self-serve setup."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import click

from google.agents.cli._click import LazyGroup
from google.agents.cli._gcp_project import resolve_gcp_project
from google.agents.cli._json_output import (
    CommandError,
    ErrorCode,
    OutputMode,
    emit_result,
    json_output,
    output_mode,
    progress,
)
from google.agents.cli._local_repos import read_hub_config, scan_local_workspace
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub.contracts.sources import SourceQueryRequest, SourceScope
from google.agents.cli.hub.sources.query import (
    VALID_RANGES,
    MeasureNotFoundError,
    SourceNotFoundError,
    collect_source_catalog,
    default_provider_registry,
    run_source_query,
)
from google.agents.cli.hub.sources.registry import collect_source_status
from google.agents.cli.hub.sources.setup import SourceSetupPlan, run_source_setup

_STATUS_ICONS = {
    "ready": "ready",
    "needs_setup": "needs setup",
    "no_access": "no access",
    "unavailable": "unavailable",
    "off": "off",
}


@click.group("sources", cls=LazyGroup)
def sources_group() -> None:
    """Inspect and set up data source readiness."""


sources_group.add_lazy_command(
    "status",
    "google.agents.cli.hub.sources.cmd_sources:cmd_status",
    "Check readiness for metric sources and signal producers.",
)
sources_group.add_lazy_command(
    "setup",
    "google.agents.cli.hub.sources.cmd_sources:cmd_setup",
    "Run free, reversible self-serve setup steps for a source.",
)
sources_group.add_lazy_command(
    "catalog",
    "google.agents.cli.hub.sources.cmd_sources:cmd_catalog",
    "List measure definitions advertised by one data source.",
)
sources_group.add_lazy_command(
    "query",
    "google.agents.cli.hub.sources.cmd_sources:cmd_query",
    "Query batched measures from one data source.",
)


def _user_extension_specs() -> Sequence[ExtensionSpec]:
    return extension_set(None, user_config_root()).extensions


@click.command("status")
@click.option(
    "--project",
    default=None,
    help="Google Cloud project ID to check (defaults to hub.yaml or ADC).",
)
@click.option(
    "--catalog-project",
    "catalog_projects",
    multiple=True,
    help="Additional catalog project IDs in scope.",
)
@json_output
def cmd_status(
    *,
    project: str | None,
    catalog_projects: tuple[str, ...],
) -> None:
    """Check readiness for metric sources and signal producers.

    Checks each source's declared requirements as the signed-in person and
    reports ready, needs_setup, no_access, unavailable, or off. GET
    /api/v1/sources runs this command with --json.

    \b
    Examples:
      agents-cli sources status
      agents-cli sources status --project my-project --json
    """
    scope, off_sources, notes = _resolve_scope(project, catalog_projects)
    doc = collect_source_status(
        scope,
        off_sources=off_sources,
        notes=notes,
        extensions=_user_extension_specs(),
    )
    if output_mode() is not OutputMode.HUMAN:
        emit_result(doc)
        return
    _print_status_table(doc)


@click.command("setup")
@click.argument("source")
@click.option(
    "--project",
    default=None,
    help="Google Cloud project ID to configure (defaults to hub.yaml or ADC).",
)
@click.option(
    "-y",
    "--yes",
    "--auto-approve",
    "auto_approve",
    is_flag=True,
    default=False,
    help="Confirm and run free, reversible setup steps without prompting.",
)
@json_output(events=True)
def cmd_setup(
    source: str,
    *,
    project: str | None,
    auto_approve: bool,
) -> None:
    """Run free, reversible self-serve setup steps for a source.

    Enables only free, reversible prerequisites (such as free Google Cloud
    APIs) after confirmation. Paid tiers, allowlists, and IAM role grants are
    never changed automatically; links and commands are printed instead.
    POST /api/v1/sources/{source}/setup runs this command.

    \b
    Examples:
      agents-cli sources setup cloud_monitoring
      agents-cli sources setup cloud_monitoring --project my-project --yes --json
      agents-cli sources setup cloud_monitoring --yes --events jsonl
    """
    scope, off_sources, _ = _resolve_scope(project, ())
    mode = output_mode()

    def _confirm(plan: SourceSetupPlan) -> bool:
        click.echo(
            f"Planned free, reversible setup steps for {plan.source.label} "
            f"in project {plan.project}:"
        )
        for req in plan.runnable:
            cost = f" ({req.cost_note})" if req.cost_note else ""
            click.echo(f"  - Enable {req.label} ({req.id}){cost}")
        if plan.refused:
            click.echo("Steps left for manual action:")
            for req in plan.refused:
                click.echo(f"  - {req.label} ({req.kind}, requires {req.who})")
        return click.confirm("Apply these free setup steps?", default=False)

    def _on_progress(step: str, message: str, current: int, total: int) -> None:
        progress(step, message, current=current, total=total)

    result = run_source_setup(
        source,
        scope,
        off_sources=off_sources,
        confirmed=auto_approve,
        confirm_cb=_confirm if mode is OutputMode.HUMAN else None,
        on_progress=_on_progress,
    )
    if mode is not OutputMode.HUMAN:
        emit_result(result)
        return
    _print_setup_result(result)


def _resolve_scope(
    project: str | None, extra_catalog: Sequence[str]
) -> tuple[SourceScope, frozenset[str], list[str]]:
    user_dir = user_config_root()
    workspace = scan_local_workspace(Path.cwd(), user_dir)
    notes = list(workspace.notes)
    catalog = tuple(dict.fromkeys([*extra_catalog, *workspace.config.projects]))
    resolved_project = (
        project or (catalog[0] if catalog else None) or (resolve_gcp_project() or None)
    )
    off_sources = read_hub_config(user_dir, notes).disabled_sources
    return (
        SourceScope(
            project=resolved_project,
            catalog_projects=catalog,
            user_config_dir=user_dir,
        ),
        off_sources,
        notes,
    )


def _print_status_table(doc: dict[str, Any]) -> None:
    project = doc.get("project") or "(none)"
    click.echo(f"Data sources (project: {project}):")
    for entry in doc.get("sources", []):
        status_label = _STATUS_ICONS.get(entry["status"], entry["status"])
        feeds = ", ".join(entry.get("feeds", ()))
        click.echo(f"  {entry['label']} [{entry['id']}]: {status_label} -> {feeds}")
        for req in entry.get("requirements", []):
            if req["satisfied"]:
                continue
            tag = "self-serve" if req.get("self_serve") else f"ask {req['who']}"
            click.echo(f"    - missing {req['label']} ({req['kind']}, {tag})")
            how = req.get("how", {})
            if how.get("command"):
                click.echo(f"      command: {how['command']}")
            if how.get("console_url"):
                click.echo(f"      console: {how['console_url']}")
            if how.get("docs_url"):
                click.echo(f"      docs:    {how['docs_url']}")
        if entry.get("note"):
            click.echo(f"    note: {entry['note']}")
    for note in doc.get("notes", []):
        click.echo(f"Note: {note}")


def _print_setup_result(result: dict[str, Any]) -> None:
    applied = result.get("applied", [])
    if applied:
        click.echo(f"Enabled: {', '.join(applied)}")
    else:
        click.echo(f"Source {result['source']} is {result['status']}.")
    remaining = result.get("remaining", [])
    if remaining:
        click.echo("Remaining manual steps:")
        for req in remaining:
            click.echo(f"  - {req['label']} ({req['kind']}, requires {req['who']})")
            how = req.get("how", {})
            if how.get("console_url"):
                click.echo(f"    console: {how['console_url']}")
            if how.get("docs_url"):
                click.echo(f"    docs:    {how['docs_url']}")


@click.command("catalog")
@click.option(
    "--source",
    required=True,
    help="Data source identifier (for example `gcp.cloud_monitoring`).",
)
@click.option(
    "--project",
    default=None,
    help="Google Cloud project ID in scope.",
)
@click.option(
    "--catalog-project",
    "catalog_projects",
    multiple=True,
    help="Additional catalog project IDs in scope.",
)
@json_output
def cmd_catalog(
    *,
    source: str,
    project: str | None,
    catalog_projects: tuple[str, ...],
) -> None:
    """List measure definitions advertised by one data source."""
    scope, _, notes = _resolve_scope(project, catalog_projects)
    registry = default_provider_registry(
        cwd=Path.cwd(), extensions=_user_extension_specs()
    )
    try:
        doc = collect_source_catalog(source, scope=scope, registry=registry, notes=notes)
    except SourceNotFoundError as exc:
        raise CommandError(ErrorCode.NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise CommandError(ErrorCode.BAD_PARAM, str(exc)) from exc

    if output_mode() is not OutputMode.HUMAN:
        emit_result(doc)
        return
    click.echo(f"Measures for {doc['source']}:")
    for m in doc["measures"]:
        dims = ", ".join(m.get("dimensions", ())) or "none"
        click.echo(f"  {m['id']} ({m['kind']}, {m['unit']}): {m['label']} [dims: {dims}]")


@click.command("query")
@click.option("--source", required=True, help="Data source identifier.")
@click.option(
    "--measure",
    "measures",
    multiple=True,
    help="Measure ID to query (repeat for multiple; omit to query all measures).",
)
@click.option(
    "--group-by",
    "group_by",
    default=None,
    help="Optional grouping dimension (for example `agent`, `env`, `model`).",
)
@click.option(
    "--range",
    "range_id",
    type=click.Choice(VALID_RANGES),
    default="7d",
    show_default=True,
    help="Time window.",
)
@click.option(
    "--agent",
    "agents",
    multiple=True,
    help="Filter to specific agents (repeatable).",
)
@click.option("--env", default=None, help="Filter to one environment.")
@click.option("--project", default=None, help="Google Cloud project ID in scope.")
@click.option(
    "--catalog-project",
    "catalog_projects",
    multiple=True,
    help="Additional catalog project IDs in scope.",
)
@json_output
def cmd_query(
    *,
    source: str,
    measures: tuple[str, ...],
    group_by: str | None,
    range_id: str,
    agents: tuple[str, ...],
    env: str | None,
    project: str | None,
    catalog_projects: tuple[str, ...],
) -> None:
    """Query batched measures from one data source."""
    scope, _, _ = _resolve_scope(project, catalog_projects)
    request = SourceQueryRequest(
        source=source,
        measures=measures,
        group_by=group_by,
        range_id=range_id,
        agents=agents,
        env=env,
        project=scope.project,
        catalog_projects=scope.catalog_projects,
    )
    registry = default_provider_registry(
        cwd=Path.cwd(), extensions=_user_extension_specs()
    )
    try:
        doc = run_source_query(request, registry=registry)
    except SourceNotFoundError as exc:
        raise CommandError(ErrorCode.NOT_FOUND, str(exc)) from exc
    except (MeasureNotFoundError, ValueError) as exc:
        raise CommandError(ErrorCode.BAD_PARAM, str(exc)) from exc

    if output_mode() is not OutputMode.HUMAN:
        emit_result(doc)
        return
    click.echo(f"{doc['source']} ({doc['range']}):")
    measures_raw = doc.get("measures")
    if isinstance(measures_raw, Sequence):
        for raw_item in measures_raw:
            if isinstance(raw_item, dict):
                item = cast(dict[str, Any], raw_item)
                click.echo(
                    f"  {item.get('label')}: {item.get('value')} ({item.get('unit')})"
                )
