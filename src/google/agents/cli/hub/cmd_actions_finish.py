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

"""agents-cli hub actions finish."""

from __future__ import annotations

import click

from google.agents.cli._output import emit
from google.agents.cli.hub._action_codec import parse_cli_params
from google.agents.cli.hub.actions import ActionContext, finish_oauth_callback


@click.command("finish")
@click.option("--extension", required=True, help="Extension name.")
@click.option("--fleet", default=None, help="Fleet address, if any.")
@click.option(
    "--param",
    "params",
    multiple=True,
    metavar="NAME=VALUE",
    help="Callback parameter (state, code).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_actions_finish(
    extension: str,
    fleet: str | None,
    params: tuple[str, ...],
    as_json: bool,
) -> None:
    """Finish an OAuth callback through an opted-in extension on the team instance."""
    try:
        parsed = parse_cli_params(params)
    except ValueError as err:
        raise click.UsageError(str(err)) from err
    result = finish_oauth_callback(
        extension,
        parsed,
        ctx=ActionContext.from_env(),
        fleet=fleet,
    )
    if as_json:
        emit(result)
        return
    click.echo(f"{result['outcome']}: {result['message']}")
