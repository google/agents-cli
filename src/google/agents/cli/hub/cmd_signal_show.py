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

"""agents-cli hub signals show: on-demand vulnerability details for one signal."""

from __future__ import annotations

import json
from pathlib import Path

import click

from google.agents.cli._click import directory_option
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli.hub.cmd_signals import signal_detail_document


@click.command("show")
@click.argument("signal_id")
@directory_option(
    help="Workspace directory to scan for local agents (defaults to current directory)."
)
@click.option("--agent", default=None, help="Agent name associated with the signal.")
@click.option(
    "--project",
    default=None,
    help="Also read this project's Agent Registry for agents.",
)
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project that holds eval results.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def signal_show_command(
    *,
    signal_id: str,
    directory: Path | None = None,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    as_json: bool,
) -> None:
    """Show details and vulnerabilities for one signal.

    Fetches on-demand CVE and package details (`signal-detail/v1`) for an
    Artifact Analysis image signal (`aa:...`) or OSV lockfile signal (`osv:...`).
    GET /api/v1/signals/detail runs this.
    """
    document = signal_detail_document(
        GcpClient(),
        signal_id=signal_id,
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        cwd=directory,
    )
    if as_json:
        click.echo(json.dumps(document, allow_nan=False))
        return
    vulnerabilities = document["vulnerabilities"]
    if not vulnerabilities:
        click.echo("No vulnerability details available for this signal.")
    for item in vulnerabilities:
        installed = item.get("installed_version") or "?"
        fixed = item.get("fixed_version") or "unfixed"
        pkg_type = f" ({item['package_type']})" if item.get("package_type") else ""
        click.echo(
            f"{item['severity']:<8} {item['id']:<18} "
            f"{item['package']} {installed} -> {fixed}{pkg_type}"
        )
    for note in document["notes"]:
        click.echo(f"Note: {note}")
