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

"""agents-cli hub projects set."""

from __future__ import annotations

import click

from google.agents.cli._credentials import LocalCredentials
from google.agents.cli._local_repos import set_active_projects, set_pinned_projects
from google.agents.cli._output import emit
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.hub.record_check import PROJECT_ID
from google.agents.cli.hub.session import local_session


def _validate_projects(projects: tuple[str, ...]) -> None:
    for project in projects:
        if not PROJECT_ID.fullmatch(project):
            raise click.UsageError(
                f"Invalid Google Cloud project id {project!r}: must match {PROJECT_ID.pattern}."
            )


@click.command("set")
@click.option(
    "--project",
    "projects",
    multiple=True,
    help="Active Google Cloud project id (repeatable).",
)
@click.option(
    "--pinned",
    "pinned",
    multiple=True,
    help="Pinned Google Cloud project id (repeatable).",
)
@click.option(
    "--clear-pinned",
    is_flag=True,
    default=False,
    help="Clear all pinned Google Cloud projects.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_projects_set(
    projects: tuple[str, ...],
    pinned: tuple[str, ...],
    clear_pinned: bool,
    as_json: bool,
) -> None:
    """Set active or pinned Google Cloud projects in hub.yaml.

    Updates `projects:` and/or `pinned_projects:` in your user `hub.yaml`.
    PUT /api/v1/settings/projects runs this command with --json.

    \b
    Examples:
      agents-cli hub projects set --project my-project
      agents-cli hub projects set --pinned proj-a --pinned proj-b --json
    """
    if not projects and not pinned and not clear_pinned:
        raise click.UsageError("Pass --project, --pinned, or --clear-pinned.")
    if pinned and clear_pinned:
        raise click.UsageError("Pass either --pinned or --clear-pinned, not both.")
    _validate_projects(projects)
    _validate_projects(pinned)

    user_root = user_config_root()
    if projects:
        set_active_projects(user_root, projects)
    if clear_pinned or pinned:
        set_pinned_projects(user_root, () if clear_pinned else pinned)

    specs = extension_set(None, user_root).extensions
    session = local_session(LocalCredentials(compare_gcloud=True), user_root, specs)
    if as_json:
        emit(session)
        return
    active = ", ".join(session["catalog_projects"]) or "none"
    click.echo(f"Active projects: {active}")
    if session.get("pinned_projects"):
        click.echo(f"Pinned projects: {', '.join(session['pinned_projects'])}")
