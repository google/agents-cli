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

"""agents-cli hub fleet-metrics."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli.hub.cmd_agents_list import agents_listing
from google.agents.cli.hub.fleet_metrics import (
    DEFAULT_RANGE,
    MAX_AGENTS,
    RANGES,
    default_readers,
    default_turn_cache,
    read_fleet_metrics,
    scope_from_rows,
)
from google.agents.cli.hub.fleet_snapshot import (
    FleetSnapshot,
    active_fleet_snapshot,
    read_env_fleet_snapshot,
)


@click.command("fleet-metrics")
@directory_option(
    help="Workspace directory to scan for local agents (defaults to current directory)."
)
@click.option(
    "--range",
    "range_id",
    type=click.Choice(RANGES),
    default=DEFAULT_RANGE,
    show_default=True,
    help="The window every metric covers, trended against the window before it.",
)
@click.option(
    "--agent",
    "agents",
    multiple=True,
    help="Only this agent. Repeat for several (at most 200); default: every listed agent.",
)
@click.option(
    "--project",
    default=None,
    help="Also read this project's Agent Registry when listing agents. "
    "Defaults to projects in hub.yaml; ignores GOOGLE_CLOUD_PROJECT so CLI scope matches the hub.",
)
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project to resolve deployments from.",
)
@click.option(
    "--turns/--no-turns",
    "include_turns",
    default=True,
    show_default=True,
    help="Also read each deployment's turns from its trace source. Cloud Trace "
    "reads use the project's trace read quota.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_fleet_metrics(
    *,
    directory: Path | None = None,
    range_id: str,
    agents: tuple[str, ...],
    project: str | None,
    catalog_project: str | None,
    include_turns: bool,
    as_json: bool,
) -> None:
    """Show fleet metrics rolled up by kind, as fleet-metrics/v1.

    \b
    Lists your agents as `hub agents list` does, then reads each serving core
    deployment: requests, error rate and p95 latency from Cloud Monitoring, and
    turns, turn error rate, turn p95 latency and tokens from its trace source.
    Counts and flows sum; ratios divide summed numerators by summed
    denominators; percentiles come from one merged distribution; Active
    deployments is as of now. Every value names its basis, and every fleet
    value how many agents it measured. A failed read is an `unread` entry,
    never an error. GET /api/v1/fleet/metrics runs this.

    \b
    Examples:
      agents-cli hub fleet-metrics
      agents-cli hub fleet-metrics --range 1d --agent weather --agent support --json
    """
    document = fleet_metrics_document(
        GcpClient(),
        range_id=range_id,
        agents=agents,
        project=project,
        catalog_project=catalog_project,
        include_turns=include_turns,
        cwd=directory,
    )
    if as_json:
        # Strict JSON: a browser can't read NaN or Infinity.
        click.echo(json.dumps(document, allow_nan=False))
        return
    for metric in document["metrics"]:
        click.echo(_line(metric))
    for entry in document.get("unread", []):
        click.echo(f"Unread: {entry['source']} for {entry['label']}: {entry['reason']}")
    for note in document["notes"]:
        click.echo(f"Note: {note}")


def fleet_metrics_document(
    client: GcpClient,
    *,
    range_id: str = DEFAULT_RANGE,
    agents: Sequence[str] = (),
    project: str | None = None,
    catalog_project: str | None = None,
    include_turns: bool = True,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    snapshot: FleetSnapshot | None = None,
    read_serving: Callable[..., Any] | None = None,
    summarize_evals: Callable[[Sequence[str]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build `fleet-metrics/v1`, consuming `snapshot` (or a hub-seeded snapshot) when provided."""
    if len(set(agents)) > MAX_AGENTS:
        raise click.UsageError(f"Pass at most {MAX_AGENTS} agents.")
    active_snapshot = snapshot if snapshot is not None else read_env_fleet_snapshot()
    if active_snapshot is None:
        listing = agents_listing(
            client,
            project=project,
            include_all=False,
            include_unlisted=False,
            refresh=False,
            cwd=cwd or Path.cwd(),
            extensions=(),
            extension_rows=False,
        )
        active_snapshot = FleetSnapshot(listing, include_extensions=False)
    core_listing = active_snapshot.core_listing()
    scope, notes = scope_from_rows(core_listing.get("rows") or [], agents)
    with active_fleet_snapshot(active_snapshot):
        kwargs: dict[str, Any] = {}
        if read_serving is not None:
            kwargs["read_serving"] = read_serving
        return read_fleet_metrics(
            scope,
            range_id=range_id,
            readers=default_readers(
                client,
                catalog_project=catalog_project,
                include_turns=include_turns,
                cwd=cwd,
                user_config_dir=user_config_dir,
                snapshot=active_snapshot,
                listing_rows=core_listing.get("rows") or [],
                project=project,
                summarize_evals=summarize_evals,
                include_evals=True,
            ),
            notes=[*(core_listing.get("notes") or []), *notes],
            turn_cache=default_turn_cache(catalog_project=catalog_project),
            **kwargs,
        )


def _line(metric: dict[str, Any]) -> str:
    value = metric["value"]
    if value is None:
        shown = "unmeasured"
    elif metric["unit"] == "ratio":
        shown = f"{value * 100:.2f}%"
    elif metric["unit"] == "ms":
        shown = f"{value:g} ms"
    else:
        shown = f"{value:,}"
    coverage = metric["coverage"]
    return (
        f"{metric['label']}: {shown} ({metric['basis']['label']}; "
        f"{coverage['measured']} of {coverage['in_scope']} agents measured)"
    )
