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

"""agents-cli hub agents search."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli._output import emit
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub import registry
from google.agents.cli.hub.catalog import search_agents
from google.agents.cli.hub.remote import (
    PROCESS_PROJECT_IDS,
    ProjectIdCache,
    RemoteReader,
    read_with_known_ids,
)

# Longer text only narrows a search that already takes its first 10 words.
MAX_QUERY = 200


@click.command("search")
@click.argument("query")
@directory_option(
    help="Workspace directory to scan for local agents (defaults to current directory)."
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_agents_search(query: str, as_json: bool, directory: Path | None = None) -> None:
    """Find agents in ACC by name, description or skill, as agents-list/v1.

    Searches Agent Registry in each home project, in the regions your repos and
    records name plus global (names,
    descriptions and skills, one page of up to 100 matches per region) and
    keeps the entries that carry the ACC marker, joined with their records;
    adds the local repos whose name contains QUERY. GET
    /api/v1/agents/search?q= runs this command with --json.

    \b
    Examples:
      agents-cli hub agents search refunds
      agents-cli hub agents search "voice assistant" --json
    """
    if len(query) > MAX_QUERY:
        raise click.UsageError(f"QUERY is longer than {MAX_QUERY} characters.")
    found = agents_search(
        GcpClient(),
        query=query,
        cwd=directory if directory is not None else Path.cwd(),
    )
    if as_json:
        emit(found)
        return
    if not found["rows"]:
        click.echo("No agents match.")
    for row in found["rows"]:
        env = f" ({row['env']})" if row.get("env") else ""
        click.echo(
            f"{row['agent']}{env}  {row['target']}  {row['state']}  {row['where']}"
        )
    for note in found["notes"]:
        click.echo(f"Note: {note}")


def agents_search(
    client: GcpClient,
    *,
    query: str,
    cwd: Path,
    project_ids: ProjectIdCache | None = None,
) -> dict[str, Any]:
    """The search's `agents-list/v1` document; the hub calls it in process."""
    config_dir = user_config_root()
    id_cache = project_ids if project_ids is not None else PROCESS_PROJECT_IDS
    reader = RemoteReader(
        client=client,
        live_project=None,
        extensions=(),
        cwd=cwd,
        user_config_dir=config_dir,
        project_ids=id_cache,
    )
    words = registry.search_string(query).split()
    return read_with_known_ids(
        id_cache,
        lambda: search_agents(cwd, config_dir, words, reader.search(query)),
    )
