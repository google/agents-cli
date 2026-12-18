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

"""agents-cli hub projects."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import LazyGroup, directory_option
from google.agents.cli._credentials import LocalCredentials, NotSignedInError
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli._output import emit
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub.projects import DEFAULT_LIMIT, MAX_LIMIT, Search, list_projects


def _session_search(credentials: LocalCredentials) -> Search:
    # Lazy import, as in deployments._gcp: CLI startup never loads requests.
    from google.auth.transport.requests import AuthorizedSession

    session = AuthorizedSession(credentials.unbound())

    def search(url: str, params: dict[str, Any]) -> tuple[int, Any]:
        response = session.get(url, params=params, timeout=30)
        try:
            body = response.json()
        except ValueError:
            body = None
        return int(response.status_code), body

    return search


@click.group("projects", cls=LazyGroup, invoke_without_command=True)
@directory_option(
    help="Workspace directory for project discovery (defaults to current directory)."
)
@click.option(
    "--query", default="", help="Only projects whose id or name holds this text."
)
@click.option(
    "--limit",
    type=click.IntRange(1, MAX_LIMIT),
    default=DEFAULT_LIMIT,
    show_default=True,
    help="Most projects to list.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
@click.pass_context
def cmd_projects(
    ctx: click.Context,
    query: str,
    limit: int,
    as_json: bool,
    directory: Path | None = None,
) -> None:
    """List the Google Cloud projects you can choose, as hub-projects/v1.

    Searches Cloud Resource Manager as you (your Application Default
    Credentials) for active projects you can see, after your active, pinned,
    recent, and workspace-suggested projects. GET /api/v1/projects runs this
    command with --json.

    \b
    Subcommands:
      set  Set active or pinned Google Cloud projects in hub.yaml

    \b
    Examples:
      agents-cli hub projects
      agents-cli hub projects --query my-team --json
    """
    if ctx.invoked_subcommand is not None:
        return
    workspace = scan_local_workspace(
        directory if directory is not None else Path.cwd(), user_config_root()
    )
    notes = list(workspace.config_notes)
    credentials = LocalCredentials()
    search: Search | None
    try:
        search = _session_search(credentials)
    except NotSignedInError as e:
        search, notes = None, [*notes, str(e)]
    doc = list_projects(
        search,
        workspace.config.projects,
        pinned=workspace.config.pinned_projects,
        recent=workspace.config.recent_projects,
        suggested=workspace.suggested_projects,
        query=query,
        limit=limit,
        notes=notes,
    )
    if as_json:
        emit(doc)
        return
    for row in doc["projects"]:
        marks = [
            label
            for flag, label in (
                ("pinned", "pinned"),
                ("saved", "saved"),
                ("recent", "recent"),
                ("suggested", "suggested"),
            )
            if row.get(flag)
        ]
        mark = f" ({', '.join(marks)})" if marks else ""
        name = f"  {row['name']}" if row["name"] != row["project_id"] else ""
        click.echo(f"{row['project_id']}{name}{mark}")
    if not doc["projects"]:
        click.echo("No projects found.")
    if doc["truncated"]:
        click.echo("More projects match: narrow it with --query.")
    for note in doc["notes"]:
        click.echo(f"Note: {note}")


cmd_projects.add_lazy_command(
    "set",
    "google.agents.cli.hub.cmd_projects_set:cmd_projects_set",
    "Set active or pinned Google Cloud projects in hub.yaml.",
)
