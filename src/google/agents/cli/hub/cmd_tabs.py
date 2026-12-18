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

"""agents-cli hub tabs."""

from __future__ import annotations

import click

from google.agents.cli._click import LazyGroup
from google.agents.cli._output import emit
from google.agents.cli.extension._hook_dispatch import hook_runner
from google.agents.cli.hub._tab_target import load_specs, target_and_driver
from google.agents.cli.hub.record_check import is_extension_target
from google.agents.cli.hub.tabs import hook_extensions, resolve_agent_tabs


@click.group("tabs", cls=LazyGroup, invoke_without_command=True)
@click.option("--agent", default=None, help="Agent name, as hub agents list shows it.")
@click.option("--target", default=None, help="The agent's catalog target, if not local.")
@click.option(
    "--driver", default=None, help="The agent's driver, if not in its manifest."
)
@click.option(
    "--fleet",
    default=None,
    help="The fleet of a fleet-backed row, as hub agents list shows it; passed to the hooks.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
@click.pass_context
def tabs_group(  # noqa: PLR0917
    ctx: click.Context,
    agent: str | None,
    target: str | None,
    driver: str | None,
    fleet: str | None,
    as_json: bool,
) -> None:
    """List an agent's extension tabs, with replaces resolved.

    Runs each active extension's hub.<name>.tabs hook and resolves replaces:
    only playground can be replaced, only by the extension that serves the
    agent (acc.serves in its manifest), and project scope beats user scope.
    Problems are notes, never errors. GET /api/v1/agents/{agent}/tabs runs this.

    \b
    Subcommands:
      start  Start a tab's local server and print its URL

    \b
    Examples:
      agents-cli hub tabs --agent support-bot
      agents-cli hub tabs --agent support-bot --json
    """
    if ctx.invoked_subcommand is not None:
        return
    if not agent:
        raise click.UsageError("Pass --agent, or a subcommand such as start.")
    target, driver = target_and_driver(agent, target, driver)
    specs = load_specs().extensions
    # The scope of the extension each hook runs for, as resolve_agent_tabs picks it.
    scopes = {spec.name: spec.scope for spec in hook_extensions(specs)}
    ext_target = is_extension_target(target)
    row_fleet = fleet if ext_target else None
    pass_token = bool(fleet) or not ext_target
    result = resolve_agent_tabs(
        agent,
        specs,
        target,
        driver,
        # Only an extension target's owner runs, and only its row has a fleet. A row
        # of an extension target with no fleet (eval sources only) gets no ID token.
        hook_runner(
            user_scope=lambda args: scopes.get(args[1]) == "user",
            id_token=pass_token,
        ),
        fleet=row_fleet,
    )
    if as_json:
        emit(result.document())
        return
    click.echo(f"Served by: {result.serving or 'ACC (ADK)'}")
    if not result.tabs:
        click.echo("No extension tabs.")
    for tab in result.tabs:
        replaces = f"  replaces {tab.replaces}" if tab.replaces else ""
        click.echo(f"{tab.extension}/{tab.id}  {tab.group}  {tab.title}{replaces}")
    for note in result.notes:
        click.echo(f"Note: {note}")


tabs_group.add_lazy_command(
    "start",
    "google.agents.cli.hub.cmd_tabs_start:cmd_tabs_start",
    "Start a tab's local server and print its URL.",
)
