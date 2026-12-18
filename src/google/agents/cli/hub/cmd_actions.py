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

"""agents-cli hub actions."""

from __future__ import annotations

import click

from google.agents.cli._click import LazyGroup
from google.agents.cli._output import emit
from google.agents.cli.hub._tab_target import load_specs
from google.agents.cli.hub.actions import (
    ActionContext,
    list_actions,
    list_extension_actions,
)


@click.group("actions", cls=LazyGroup, invoke_without_command=True)
@click.option("--agent", default=None, help="Agent name, as hub agents list shows it.")
@click.option(
    "--extension",
    default=None,
    help="List an extension's own local actions (--scope extension) instead of an agent's.",
)
@click.option(
    "--fleet",
    default=None,
    help="The agent's fleet, as its row names it, if not the folder you are in.",
)
@click.option(
    "--target",
    default=None,
    help="The agent's row target, as hub agents list shows it. With an extension's "
    "target, only the extension that owns it is asked, and only it gets --fleet.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
@click.pass_context
def actions_group(
    ctx: click.Context,
    *,
    agent: str | None,
    extension: str | None,
    fleet: str | None,
    target: str | None,
    as_json: bool,
) -> None:
    """List what a person can do to an agent, from its extensions.

    Runs each active extension's hub.<name>.actions hook. The list is for the
    signed-in person: it holds only actions that fit the agent's row now.
    Problems are notes, never errors. On the team instance only the owner of
    the row's extension target is asked, if the admin passes it the person's ID
    token, and only the actions it marks "remote": true are listed.
    GET /api/v1/agents/{agent}/actions runs this.

    \b
    Subcommands:
      finish  Finish an OAuth callback through an opted-in extension on the team instance
      run     Run one of the listed actions

    \b
    Examples:
      agents-cli hub actions --agent ana --json
    """
    if ctx.invoked_subcommand is not None:
        return
    if (agent is None) == (extension is None):
        raise click.UsageError(
            "Pass exactly one of --agent and --extension, or a subcommand such as run."
        )
    if extension is not None and (target is not None or fleet is not None):
        raise click.UsageError("--target and --fleet apply only with --agent.")
    specs = load_specs().extensions
    if extension is not None:
        listed = list_extension_actions(extension, specs, ctx=ActionContext.from_env())
    else:
        listed = list_actions(
            str(agent),
            specs,
            target=target,
            fleet=fleet,
            ctx=ActionContext.from_env(),
        )
    if as_json:
        emit(listed)
        return
    if not listed["actions"]:
        click.echo("No actions.")
    for action in listed["actions"]:
        mark = "  (asks first)" if action["destructive"] else ""
        click.echo(f"{action['extension']}/{action['id']}  {action['title']}{mark}")
    for note in listed["notes"]:
        click.echo(f"Note: {note}")


actions_group.add_lazy_command(
    "finish",
    "google.agents.cli.hub.cmd_actions_finish:cmd_actions_finish",
    "Finish an OAuth callback through an opted-in extension on the team instance.",
)


actions_group.add_lazy_command(
    "run",
    "google.agents.cli.hub.cmd_actions_run:cmd_actions_run",
    "Run one of an agent's listed actions.",
)
