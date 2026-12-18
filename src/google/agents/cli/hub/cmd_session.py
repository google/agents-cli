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

"""agents-cli hub session."""

from __future__ import annotations

import click

from google.agents.cli._credentials import LocalCredentials
from google.agents.cli._output import emit
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.hub.session import local_session


@click.command("session")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_session(as_json: bool) -> None:
    """Show who ACC reads Google Cloud as, as hub-session/v1.

    Reads your Application Default Credentials (never a machine identity) and
    the catalog projects in hub.yaml. GET /api/v1/session runs this command
    with --json.

    \b
    Examples:
      agents-cli hub session
      agents-cli hub session --json
    """
    user_root = user_config_root()
    # User scope only, like `hub panels`: the nav entries are the person's installed extensions.
    specs = extension_set(None, user_root).extensions
    session = local_session(LocalCredentials(compare_gcloud=True), user_root, specs)
    if as_json:
        emit(session)
        return
    if session["signed_in"]:
        click.echo(f"Signed in as {session.get('email', '(unknown email)')}")
    else:
        click.echo(f"Not signed in ({session['credential_source']}).")
    projects = ", ".join(session["catalog_projects"]) or "none"
    click.echo(f"Catalog projects: {projects}")
    for note in session["notes"]:
        click.echo(f"Note: {note}")
