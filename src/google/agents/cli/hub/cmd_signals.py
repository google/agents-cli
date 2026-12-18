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

"""agents-cli hub signals: the read-only signals/v1 feed."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import LazyGroup, directory_option
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli.extension._hook_dispatch import hook_runner
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub._tab_target import load_specs
from google.agents.cli.hub.cmd_agents_list import agents_listing
from google.agents.cli.hub.contracts import SignalScope, SignalVulnerability
from google.agents.cli.hub.fleet_snapshot import (
    FleetSnapshot,
    active_fleet_snapshot,
    read_env_fleet_snapshot,
)
from google.agents.cli.hub.row_state import is_unlisted_row
from google.agents.cli.hub.signals.config import read_signals_config
from google.agents.cli.hub.signals.context import (
    EvalSummaryReader,
    ProducerContext,
    ProducerError,
)
from google.agents.cli.hub.signals.feed import (
    ProducerPoller,
    SourceCallback,
    collect_signals,
)
from google.agents.cli.hub.signals.producers import discover_factories
from google.agents.cli.hub.signals.validate import CATEGORIES, STATES
from google.agents.cli.hub.signals.views import VIEWS, ViewFilter


@click.group("signals", cls=LazyGroup, invoke_without_command=True)
@directory_option(
    help="Workspace directory to scan for local agents (defaults to current directory)."
)
@click.option(
    "--view",
    type=click.Choice(VIEWS),
    default="all",
    show_default=True,
    help="The list to show: attention (Needs attention), issues, alerts, limits, "
    "security, or all.",
)
@click.option("--agent", "agents", multiple=True, help="Only this agent. Repeatable.")
@click.option(
    "--category",
    "categories",
    multiple=True,
    type=click.Choice(CATEGORIES),
    help="Only this category. Repeatable.",
)
@click.option(
    "--state",
    "states",
    multiple=True,
    type=click.Choice(STATES),
    help="Only signals in this state, instead of the view's own rule. Repeatable.",
)
@click.option(
    "--project",
    default=None,
    help="Also read this project's Agent Registry for agents. "
    "Defaults to projects in hub.yaml; ignores GOOGLE_CLOUD_PROJECT so CLI scope matches the hub.",
)
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project that holds eval results.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
@click.pass_context
def signals_group(
    ctx: click.Context,
    *,
    directory: Path | None = None,
    view: str,
    agents: tuple[str, ...],
    categories: tuple[str, ...],
    states: tuple[str, ...],
    project: str | None,
    catalog_project: str | None,
    as_json: bool,
) -> None:
    """Show signals across your agents, as signals/v1.

    One read-only feed from every source: failed or missing deploys, open Cloud
    Monitoring alerts, eval regressions on deployed revisions, approvals
    waiting on you, the bundled cost and security producers, and each
    extension's hub.<name>.signals hook. Problems are notes, never errors.
    GET /api/v1/signals runs this.

    \b
    Examples:
      agents-cli hub signals
      agents-cli hub signals --view issues --json
    """
    if ctx.invoked_subcommand is not None:
        return
    document = signals_document(
        GcpClient(),
        view=view,
        agents=agents,
        categories=categories,
        states=states,
        project=project,
        catalog_project=catalog_project,
        cwd=directory,
    )
    if as_json:
        # Strict JSON: a browser can't read NaN or Infinity.
        click.echo(json.dumps(document, allow_nan=False))
        return
    if not document["signals"]:
        click.echo("No signals.")
    for signal in document["signals"]:
        mark = "*" if signal["admitted_to_attention"] else " "
        state = "" if signal["state"] == "open" else f"  [{signal['state']}]"
        click.echo(
            f"{mark} {signal['severity']:<8} {signal['agent']}  {signal['title']}{state}"
        )
    for source in document["sources"]:
        if source["status"] != "ready":
            click.echo(f"Source {source['source']}: {source['status']}")
    for note in document["notes"]:
        click.echo(f"Note: {note}")


def signals_document(
    client: GcpClient,
    *,
    view: str = "all",
    agents: tuple[str, ...] = (),
    categories: tuple[str, ...] = (),
    states: tuple[str, ...] = (),
    project: str | None = None,
    catalog_project: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    specs: Sequence[ExtensionSpec] | None = None,
    snapshot: FleetSnapshot | None = None,
    summarize_evals: EvalSummaryReader | None = None,
    poll_source: ProducerPoller | None = None,
    on_source: SourceCallback | None = None,
) -> dict[str, Any]:
    """Build `signals/v1`, consuming `snapshot` (or a hub-seeded snapshot) when provided."""
    notes: list[str] = []
    user_dir = user_config_dir or user_config_root()
    config = read_signals_config(user_dir, notes)
    resolved_specs = (
        tuple(specs)
        if specs is not None
        else tuple(
            load_specs(cwd=cwd).extensions if cwd is not None else load_specs().extensions
        )
    )
    active_snapshot = snapshot
    if active_snapshot is None:
        env_snapshot = read_env_fleet_snapshot()
        if env_snapshot is not None and env_snapshot.include_extensions:
            active_snapshot = env_snapshot
    if active_snapshot is not None:
        listing: Mapping[str, Any] = active_snapshot.listing
    else:
        listing = agents_listing(
            client,
            project=project,
            include_all=False,
            include_unlisted=False,
            refresh=False,
            cwd=cwd or Path.cwd(),
            extensions=resolved_specs,
            extension_rows=True,
        )
        active_snapshot = FleetSnapshot(listing, include_extensions=True)
    rows = tuple(_in_scope(listing.get("rows", [])))

    # A call without a fleet gets no ID token, as a panels read of a fleetless row.
    run_hook = hook_runner(user_scope=True, id_token=lambda args: "--fleet" in args)

    context = ProducerContext(
        rows=rows,
        client=client,
        now=datetime.now(UTC),
        person=client.account(),
        scope=SignalScope(
            project=project,
            catalog_projects=(catalog_project,) if catalog_project else (),
            agents=agents,
        ),
        source_settings=config.sources,
        extensions=resolved_specs,
        run_hook=run_hook,
        cwd=cwd or Path.cwd(),
        user_config_dir=user_dir,
        summarize_evals=summarize_evals,
    )
    producers = [p for factory in discover_factories() for p in factory(context)]
    emit_partial: SourceCallback | None = None
    if on_source is not None:

        def _emit_partial(
            partial: dict[str, Any],
            source_id: str,
            pending: int,
            attention_pending: int,
        ) -> None:
            wrapped = {
                **partial,
                "notes": notes + list(partial["notes"]),
            }
            on_source(wrapped, source_id, pending, attention_pending)

        emit_partial = _emit_partial
    with active_fleet_snapshot(active_snapshot):
        document = collect_signals(
            context,
            producers,
            None,
            config,
            ViewFilter(view, agents, categories, states),
            poll_source=poll_source,
            on_source=emit_partial,
        )
    document["notes"] = notes + document["notes"]
    return document


def signal_detail_document(
    client: GcpClient,
    *,
    signal_id: str,
    agent: str | None = None,
    project: str | None = None,
    catalog_project: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    specs: Sequence[ExtensionSpec] | None = None,
    snapshot: FleetSnapshot | None = None,
) -> dict[str, Any]:
    """Build `signal-detail/v1` with on-demand vulnerability details for one signal."""
    notes: list[str] = []
    user_dir = user_config_dir or user_config_root()
    config = read_signals_config(user_dir, notes)
    scope = SignalScope(
        project=project,
        catalog_projects=(catalog_project,) if catalog_project else (),
        agents=(agent,) if agent else (),
    )
    vulns: Sequence[SignalVulnerability] = ()

    if signal_id.startswith("aa:"):
        from google.agents.cli.hub.signals.producers.artifact_analysis import (
            ArtifactAnalysisProducer,
        )

        context = ProducerContext(
            rows=(),
            client=client,
            now=datetime.now(UTC),
            person=client.account(),
            scope=scope,
            source_settings=config.sources,
            cwd=cwd or Path.cwd(),
            user_config_dir=user_dir,
        )
        producer = ArtifactAnalysisProducer(
            client=client, context=context, user_config_dir=user_dir
        )
        try:
            vulns = producer.detail(signal_id)
        except ProducerError as exc:
            notes.append(exc.note)
    elif signal_id.startswith("osv:"):
        from google.agents.cli.hub.signals.producers.osv import OsvProducer

        resolved_specs = (
            tuple(specs)
            if specs is not None
            else tuple(
                load_specs(cwd=cwd).extensions
                if cwd is not None
                else load_specs().extensions
            )
        )
        active_snapshot = snapshot
        if active_snapshot is None:
            env_snapshot = read_env_fleet_snapshot()
            if env_snapshot is not None and env_snapshot.include_extensions:
                active_snapshot = env_snapshot
        if active_snapshot is not None:
            listing: Mapping[str, Any] = active_snapshot.listing
        else:
            listing = agents_listing(
                client,
                project=project,
                include_all=False,
                include_unlisted=False,
                refresh=False,
                cwd=cwd or Path.cwd(),
                extensions=resolved_specs,
                extension_rows=True,
            )
            active_snapshot = FleetSnapshot(listing, include_extensions=True)
        rows = tuple(_in_scope(listing.get("rows", [])))
        context = ProducerContext(
            rows=rows,
            client=client,
            now=datetime.now(UTC),
            person=client.account(),
            scope=scope,
            source_settings=config.sources,
            extensions=resolved_specs,
            cwd=cwd or Path.cwd(),
            user_config_dir=user_dir,
        )
        osv_producer = OsvProducer(context=context, cwd=cwd, user_config_dir=user_dir)
        try:
            with active_fleet_snapshot(active_snapshot):
                vulns = osv_producer.detail(signal_id, scope)
        except ProducerError as exc:
            notes.append(exc.note)

    return {
        "schema": "signal-detail/v1",
        "signal_id": signal_id,
        "vulnerabilities": [item.to_dict() for item in vulns],
        "notes": notes,
    }


signals_group.add_lazy_command(
    "show",
    "google.agents.cli.hub.cmd_signal_show:signal_show_command",
    "Show details and vulnerabilities for one signal.",
)


def _in_scope(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The rows of agents in ACC: no unlisted registry entries, no other services."""
    return [
        r
        for r in rows
        if isinstance(r, Mapping)
        and not is_unlisted_row(r)
        and not r.get("other_service")
    ]
