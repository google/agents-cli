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

"""agents-cli hub agents path."""

from __future__ import annotations

from pathlib import Path

import click

from google.agents.cli._click import directory_option
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli._output import emit
from google.agents.cli.extension._paths import user_config_root


@click.command("path")
@click.argument("agent")
@directory_option(
    help="Workspace directory to scan for local agents (defaults to current directory)."
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_agents_path(agent: str, as_json: bool, directory: Path | None = None) -> None:
    """Print the local repo of an agent from hub agents list.

    Looks in the same places as hub agents list: the repo in the current
    folder and the repos hub.yaml lists. With --json, prints
    {"agent": ..., "path": ...}, with "path": null when no local repo has that
    name. The hub runs this to start a job in the agent's repo.

    \b
    Examples:
      agents-cli hub agents path support-bot
      agents-cli hub agents path support-bot --json
    """
    found = scan_local_workspace(
        directory if directory is not None else Path.cwd(), user_config_root()
    ).find(agent)
    repo = found.root if found is not None else None
    if as_json:
        emit({"agent": agent, "path": str(repo) if repo else None})
        return
    if repo is None:
        raise click.ClickException(
            f"No local repo for agent {agent}. Run `agents-cli hub agents list` to "
            "see the agents and where they live."
        )
    click.echo(str(repo))
