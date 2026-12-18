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

"""agents-cli hub status."""

from __future__ import annotations

import click

from google.agents.cli._output import emit
from google.agents.cli.extension._hook_dispatch import hook_runner
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.hub import ensure
from google.agents.cli.hub.runner import ParamError, name_param, text_param
from google.agents.cli.hub.status import read_extension_status


def _hub_status(as_json: bool) -> None:
    hub = ensure.find_hub()
    # A hub that answers without a record still runs; a busy foreign port does not.
    running = hub.url is not None
    log_path = str(ensure.hub_log_path())
    if as_json:
        emit(
            {
                "running": running,
                "url": hub.url,
                "version": hub.version,
                "pid": hub.pid,
                "log_path": log_path,
            }
        )
    elif running:
        click.echo(f"Hub running at {hub.url} (v{hub.version}, pid {hub.pid}).")
        click.echo(f"Log: {log_path}")
    else:
        click.echo(hub.message or "No hub is running. Start it: `agents-cli hub start`.")
    if not running:
        raise SystemExit(1)


@click.command("status")
@click.option(
    "--extension",
    default=None,
    help="Extension name, as extension list shows it. Without it, report the hub itself.",
)
@click.option(
    "--fleet",
    default=None,
    help="Fleet address, passed to the hook to scope or filter status items.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_status(extension: str | None, fleet: str | None, as_json: bool) -> None:
    """Show whether the hub runs; with --extension, an extension's toolbar status.

    Without --extension it probes the hub's port and prints `running`, `url`,
    `version`, `pid` and `log_path` (--json); it starts nothing and exits 1
    when no hub runs.

    With --extension, as extension-status/v1.

    Runs the user-scope extension's hub.<name>.status hook and validates items
    and notes against extension-status/v1. Problems are notes, never errors.
    GET /api/v1/extensions/{extension}/status runs this.

    \b
    Examples:
      agents-cli hub status --extension my-ext
      agents-cli hub status --extension my-ext --fleet p/r/f --json
    """
    if extension is None:
        if fleet is not None:
            raise click.UsageError("--fleet needs --extension.")
        _hub_status(as_json)
        return
    try:
        extension = name_param(extension, "extension")
        if fleet is not None:
            fleet = text_param(fleet, "fleet")
    except ParamError as err:
        raise click.UsageError(str(err)) from err

    # Status hooks run in user scope only, never from a repo manifest.
    specs = extension_set(None, user_config_root()).extensions
    result = read_extension_status(
        extension,
        specs,
        hook_runner(user_scope=True, id_token=True),
        fleet=fleet,
    )
    if as_json:
        emit(result.document())
        return
    if not result.items:
        click.echo("No status items.")
    for item in result.items:
        fleet_part = f"  [{item.fleet}]" if item.fleet else ""
        badge_part = f"  ({item.badge})" if item.badge else ""
        click.echo(
            f"[{item.level}] {item.label}{fleet_part}: {item.headline}{badge_part}"
        )
    for note in result.notes:
        click.echo(f"Note: {note}")
