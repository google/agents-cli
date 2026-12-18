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

"""agents-cli hub metrics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli.extension._hook_dispatch import hook_runner
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub._tab_target import load_specs
from google.agents.cli.hub.metrics import WINDOWS, collect_metrics
from google.agents.cli.hub.remote import extension_fleet_records


@click.command("metrics")
@directory_option(
    help="Workspace directory for catalog project discovery (defaults to current directory)."
)
@click.option(
    "--window",
    type=click.Choice(WINDOWS),
    default="7d",
    show_default=True,
    help="The window sum and avg metrics cover.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_metrics(window: str, as_json: bool, directory: Path | None = None) -> None:
    """Show your fleet's metrics from extensions, as metrics/v1.

    Runs the hub.<name>.metrics hook of every user-scope extension that
    declares it, as you: an extension that owns a target once per fleet the
    catalog names, any other once. Keeps only metrics, rows and totals that
    pass metrics-hook.schema.json, and merges metrics that share an id, unit
    and aggregate. Problems are notes, never errors. GET /api/v1/metrics runs
    this.

    \b
    Examples:
      agents-cli hub metrics
      agents-cli hub metrics --window 24h --json
    """
    effective_cwd = directory if directory is not None else Path.cwd()
    specs = (
        load_specs(cwd=directory).extensions
        if directory is not None
        else load_specs().extensions
    )
    notes: list[str] = []
    homes = list(scan_local_workspace(effective_cwd, user_config_root()).projects)
    records = extension_fleet_records(GcpClient(), homes, specs, notes)

    # A call without a fleet gets no ID token, as a panels read of a fleetless row.
    run_hook = hook_runner(user_scope=True, id_token=lambda args: "--fleet" in args)

    document = collect_metrics(window, specs, records, run_hook)
    document["notes"] = notes + document["notes"]
    if as_json:
        # Strict JSON: a browser can't read NaN or Infinity, and core never keeps one.
        click.echo(json.dumps(document, allow_nan=False))
        return
    if not document["metrics"]:
        click.echo("No metrics.")
    for metric in document["metrics"]:
        click.echo(_line(metric, window))
    for note in document["notes"]:
        click.echo(f"Note: {note}")


def _line(metric: dict[str, Any], window: str) -> str:
    label = metric["label"]
    if metric["aggregate"] != "latest":
        label = f"{label} ({window})"
    total = "unknown" if metric["total"] is None else f"{metric['total']:g}"
    parts = ", ".join(
        f"{s['extension']} {'unknown' if s['total'] is None else format(s['total'], 'g')}"
        for s in metric["sources"]
    )
    return f"{label}: {total} {metric['unit']} ({parts})"
