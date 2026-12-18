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

"""agents-cli hub actions run."""

from __future__ import annotations

import json

import click

from google.agents.cli._output import emit
from google.agents.cli.hub._action_codec import parse_cli_params
from google.agents.cli.hub._tab_target import load_specs
from google.agents.cli.hub.actions import (
    ActionContext,
    run_action,
    run_extension_action,
    run_job_action,
)


@click.command("run")
@click.argument("action")
@click.option("--agent", default=None, help="Agent name, as hub agents list shows it.")
@click.option(
    "--extension",
    default=None,
    help="Run one of an extension's own local actions (--scope extension).",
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
@click.option(
    "--param",
    "params",
    multiple=True,
    metavar="NAME=VALUE",
    help="A parameter the action lists; repeat for more.",
)
@click.option(
    "--confirmed",
    is_flag=True,
    default=False,
    help="The person confirmed a destructive action. The team instance needs it.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
@click.option(
    "--events",
    type=click.Choice(["jsonl"]),
    default=None,
    help="Run a job action (result job) and print its events, one JSON object per line.",
)
def cmd_actions_run(  # noqa: PLR0917
    action: str,
    agent: str | None,
    extension: str | None,
    fleet: str | None,
    target: str | None,
    params: tuple[str, ...],
    confirmed: bool,
    as_json: bool,
    events: str | None,
) -> None:
    """Run one of an agent's listed actions.

    ACTION is an id that `hub actions` lists for the agent; any other id is
    answered as `unknown_action` and no hook runs. Prints agent-action-result/v1;
    the outcome says what happened, and the exit code is 0 for every outcome.
    Destructive actions do not ask: the caller confirms first, and on the team
    instance passes --confirmed. There an action runs only on an extension's own
    agent, when the admin passes that extension the person's ID token and its
    hook marks the action "remote": true; otherwise the outcome is refused. POST /api/v1/agents/{agent}/actions/{action} runs this.

    A job action (result job) runs only with --events jsonl, on the local hub:
    the hook's events stream as it prints them, and the exit code is the hook's.
    POST /api/v1/agents/{agent}/actions/{action}/jobs runs it as a hub job.

    \b
    Examples:
      agents-cli hub actions run suspend --agent ana --json
    """
    if (agent is None) == (extension is None):
        raise click.UsageError("Pass exactly one of --agent and --extension.")
    if extension is not None and (
        target is not None or fleet is not None or events is not None
    ):
        raise click.UsageError("--target, --fleet, and --events apply only with --agent.")
    try:
        parsed = parse_cli_params(params)
    except ValueError as err:
        raise click.UsageError(str(err)) from err
    specs = load_specs().extensions
    if extension is not None:
        result = run_extension_action(
            extension,
            action,
            parsed,
            specs,
            ctx=ActionContext.from_env(),
            confirmed=confirmed,
        )
    elif events:
        code = run_job_action(
            str(agent),
            action,
            parsed,
            specs,
            ctx=ActionContext.from_env(),
            emit=lambda event: click.echo(json.dumps(event)),
            target=target,
            fleet=fleet,
        )
        raise click.exceptions.Exit(code)
    else:
        result = run_action(
            str(agent),
            action,
            parsed,
            specs,
            ctx=ActionContext.from_env(),
            target=target,
            fleet=fleet,
            confirmed=confirmed,
        )
    if as_json:
        emit(result)
        return
    click.echo(f"{result['outcome']}: {result['message']}")
    if result.get("notice"):
        click.echo(result["notice"])
