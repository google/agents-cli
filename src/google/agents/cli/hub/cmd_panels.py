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

"""agents-cli hub panels."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import click

from google.agents.cli._output import emit
from google.agents.cli.extension._hook_dispatch import hook_runner
from google.agents.cli.hub._tab_target import load_specs
from google.agents.cli.hub.panels import (
    list_agent_panels,
    list_extension_panels,
    read_agent_panel,
    read_extension_panel,
)


@click.command("panels")
@click.option("--agent", default=None, help="Agent name, as hub agents list shows it.")
@click.option(
    "--extension",
    default=None,
    help="List an extension's own pages instead (no agent behind them), for its page in ACC.",
)
@click.option(
    "--target",
    default=None,
    help="The agent's row target, as hub agents list shows it. The owner of an "
    "extension target and any user-scope extension binding the agent are asked.",
)
@click.option(
    "--fleet",
    default=None,
    help="The fleet the row names, as hub agents list shows it; passed to the hook.",
)
@click.option(
    "--panel", "panel_id", default=None, help="Print this panel's body, not the list."
)
@click.option(
    "--item",
    default=None,
    help="With --panel and --agent: print the page of this one item of the panel (an id the panel's rows name).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_panels(
    *,
    agent: str | None,
    extension: str | None,
    target: str | None,
    fleet: str | None,
    panel_id: str | None,
    item: str | None,
    as_json: bool,
) -> None:
    """List an agent's extension panels, or print one panel.

    Runs the hub.<name>.panels hook of the extension that owns the row's
    target and any user-scope extension whose hub.<name>.bindings hook binds the
    agent, in user scope, and keeps only panels and blocks that pass
    panels-hook.schema.json. Problems are notes, never errors.
    GET /api/v1/agents/{agent}/panels[/{panel_id}[?item=KEY]] runs this.

    With --extension, lists the builder and manager pages that user-scope
    extension's hook lists for itself (`--scope extension`) instead.
    GET /api/v1/extensions/{extension}/panels[/{panel_id}] runs that.

    \b
    Examples:
      agents-cli hub panels --agent ana --target substrate --fleet P/Z/C/N --json
      agents-cli hub panels --extension agent-channels --json
      agents-cli hub panels --agent ana --target substrate --panel budget
      agents-cli hub panels --agent ana --panel insights --item ins-4c20abee5c8a --json
    """
    if (agent is None) == (extension is None):
        raise click.UsageError("Pass exactly one of --agent and --extension.")
    if extension is not None and (target is not None or fleet is not None):
        raise click.UsageError("--target and --fleet apply only with --agent.")
    if item is not None and (panel_id is None or extension is not None):
        raise click.UsageError("--item needs --agent and --panel.")
    specs = load_specs().extensions
    if extension is not None:
        _run_extension_panels(extension, specs, panel_id=panel_id, as_json=as_json)
        return
    _run_agent_panels(
        str(agent),
        specs,
        target=target,
        fleet=fleet,
        panel_id=panel_id,
        item=item,
        as_json=as_json,
    )


def _run_extension_panels(
    extension: str,
    specs: Sequence[Any],
    *,
    panel_id: str | None,
    as_json: bool,
) -> None:
    run_hook = hook_runner(user_scope=True, id_token=True)
    result = (
        list_extension_panels(extension, specs, run_hook)
        if panel_id is None
        else read_extension_panel(extension, panel_id, specs, run_hook)
    )
    _print_panels(result, panel_id=panel_id, as_json=as_json, default_ext=extension)


def _run_agent_panels(
    agent: str,
    specs: Sequence[Any],
    *,
    target: str | None,
    fleet: str | None,
    panel_id: str | None,
    item: str | None,
    as_json: bool,
) -> None:
    # A row with no fleet gets no ID token on panels; bindings hooks opt in as needed.
    run_hook = hook_runner(
        user_scope=True,
        id_token=lambda args: (
            any(a == "--fleet" or a.startswith("--fleet=") for a in args)
            or (len(args) >= 3 and args[2] == "bindings")
        ),
    )

    result = (
        list_agent_panels(agent, specs, run_hook, target=target, fleet=fleet)
        if panel_id is None
        else read_agent_panel(
            agent, panel_id, specs, run_hook, target=target, fleet=fleet, item=item
        )
    )
    _print_panels(result, panel_id=panel_id, as_json=as_json)


def _print_panels(
    result: Any,
    *,
    panel_id: str | None,
    as_json: bool,
    default_ext: str | None = None,
) -> None:
    if as_json:
        emit(result.document())
        return
    if result.panel is not None:
        panel = result.panel
        ext = panel.get("extension") or default_ext or ""
        click.echo(f"{panel['title']} ({ext}/{panel['id']})")
        for block in panel["blocks"]:
            click.echo(f"  {_summary(block)}")
    elif panel_id is None:
        if not result.panels:
            click.echo("No panels.")
        for entry in result.panels:
            where = "/".join(
                p for p in (entry.placement.mode, entry.placement.group) if p
            )
            click.echo(f"{entry.extension}/{entry.id}  {where}  {entry.title}")
    for note in result.notes:
        click.echo(f"Note: {note}")


def _summary(block: dict[str, Any]) -> str:
    kind = block["type"]
    if kind == "meter":
        unit = f" {block['unit']}" if "unit" in block else ""
        return f"meter: {block['label']} {block['value']:g} of {block['max']:g}{unit}"
    if kind == "notice":
        return f"notice ({block['tone']}): {block['text']}"
    if kind == "table":
        return f"table: {len(block['rows'])} rows of {', '.join(block['columns'])}"
    if kind == "connections":
        return (
            f"connections: {len(block['sources'])} sources, "
            f"{len(block['targets'])} targets"
        )
    if kind == "chart":
        views = block.get("views")
        if isinstance(views, list) and views:
            return f"chart: {len(views)} views"
        series = block.get("series") or []
        return f"chart: {len(series)} series"
    return f"{kind}: {len(block['items'])} items"
