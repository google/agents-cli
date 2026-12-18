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

"""agents-cli hub command group."""

import click

from google.agents.cli._click import LazyGroup
from google.agents.cli._internal_loader import load_internal
from google.agents.cli.extension._shared_sets import shared_extension_sets


@click.group("hub", cls=LazyGroup)
@click.pass_context
def hub_group(ctx: click.Context):
    """The background server behind ACC. It starts on its own; you rarely need these.

    \b
    Subcommands:
      actions  List what a person can do to an agent, from its extensions
      add      Register an agent locally or in a remote catalog
      agents   List the agents ACC shows
      fleet-metrics  Show fleet metrics rolled up by kind
      link     Pair a running agent with its repo and write its catalog record
      metrics  Show your fleet's metrics from extensions
      migrate-registry  Move acc-record/v1 records to Agent Registry membership
      panels   List an agent's extension panels, or print one panel
      remove   Delete a stale or mistaken catalog record and its eval summary
      logs     Print the background hub's log; -f follows it
      restart  Stop the hub, then start it
      serve    Run the hub in the foreground (containers and debugging)
      session  Show who ACC reads Google Cloud as
      signals  Show what needs attention across your agents
      start    Start the hub in the background and print its URL
      status   Show whether the hub runs; with --extension, an extension's toolbar status
      stop     Stop the background hub
      tabs     List an agent's extension tabs, with replaces resolved
    """
    # `serve` lives as long as the hub: its server shares a set per request instead.
    if ctx.invoked_subcommand != "serve":
        ctx.with_resource(shared_extension_sets())


hub_group.add_lazy_command(
    "actions",
    "google.agents.cli.hub.cmd_actions:actions_group",
    "List what a person can do to an agent, from its extensions.",
)


hub_group.add_lazy_command(
    "add",
    "google.agents.cli.hub.cmd_add:cmd_add",
    "Register an agent locally or in a remote catalog.",
)


hub_group.add_lazy_command(
    "agents",
    "google.agents.cli.hub.cmd_agents_group:agents_group",
    "List the agents ACC shows.",
)


hub_group.add_lazy_command(
    "fleet-metrics",
    "google.agents.cli.hub.cmd_fleet_metrics:cmd_fleet_metrics",
    "Show fleet metrics rolled up by kind, as fleet-metrics/v1.",
)


hub_group.add_lazy_command(
    "link",
    "google.agents.cli.hub.cmd_link:cmd_link",
    "Pair a running agent with its repo and write its catalog record.",
)


hub_group.add_lazy_command(
    "metrics",
    "google.agents.cli.hub.cmd_metrics:cmd_metrics",
    "Show your fleet's metrics from extensions, as metrics/v1.",
)


hub_group.add_lazy_command(
    "migrate-registry",
    "google.agents.cli.hub.cmd_migrate_registry:cmd_migrate_registry",
    "Move acc-record/v1 records to Agent Registry membership.",
)


hub_group.add_lazy_command(
    "panels",
    "google.agents.cli.hub.cmd_panels:cmd_panels",
    "List an agent's extension panels, or print one panel.",
)


hub_group.add_lazy_command(
    "projects",
    "google.agents.cli.hub.cmd_projects:cmd_projects",
    "List the Google Cloud projects you can choose, as hub-projects/v1.",
)


hub_group.add_lazy_command(
    "remove",
    "google.agents.cli.hub.cmd_remove:cmd_remove",
    "Delete a stale or mistaken catalog record and its eval summary.",
)


hub_group.add_lazy_command(
    "traces",
    "google.agents.cli.hub.cmd_traces:cmd_traces",
    "Traces of an agent that an extension serves, never core's.",
)


hub_group.add_lazy_command(
    "serve",
    "google.agents.cli.hub.cmd_serve:cmd_serve",
    "Run the hub in the foreground (containers and debugging).",
)


hub_group.add_lazy_command(
    "session",
    "google.agents.cli.hub.cmd_session:cmd_session",
    "Show who ACC reads Google Cloud as, as hub-session/v1.",
)


hub_group.add_lazy_command(
    "signals",
    "google.agents.cli.hub.cmd_signals:signals_group",
    "Show signals across your agents, as signals/v1.",
)


hub_group.add_lazy_command(
    "status",
    "google.agents.cli.hub.cmd_status:cmd_status",
    "Show whether the hub runs; with --extension, an extension's toolbar status.",
)


hub_group.add_lazy_command(
    "tabs",
    "google.agents.cli.hub.cmd_tabs:tabs_group",
    "List an agent's extension tabs, with replaces resolved.",
)


for _name, _attr, _help in (
    ("start", "cmd_start", "Start the hub in the background and print its URL."),
    ("stop", "cmd_stop", "Stop the background hub."),
    ("restart", "cmd_restart", "Stop the hub, then start it."),
    ("logs", "cmd_logs", "Print the background hub's log; -f follows it."),
):
    hub_group.add_lazy_command(
        _name, f"google.agents.cli.hub.cmd_lifecycle:{_attr}", _help
    )


if (_internal := load_internal()) is not None:
    _internal.register_hub_commands(hub_group)
