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

"""agents-cli hub agents command group."""

import click

from google.agents.cli._click import LazyGroup


@click.group("agents", cls=LazyGroup)
def agents_group():
    """List the agents ACC shows.

    \b
    Subcommands:
      list      List the agents you can see, as agents-list/v1
      path      Print the local repo of an agent from hub agents list
      search    Find agents in ACC by name, description or skill
    """


agents_group.add_lazy_command(
    "list",
    "google.agents.cli.hub.cmd_agents_list:cmd_agents_list",
    "List the agents you can see, as agents-list/v1.",
)


agents_group.add_lazy_command(
    "path",
    "google.agents.cli.hub.cmd_agents_path:cmd_agents_path",
    "Print the local repo of an agent from hub agents list.",
)


agents_group.add_lazy_command(
    "search",
    "google.agents.cli.hub.cmd_agents_search:cmd_agents_search",
    "Find agents in ACC by name, description or skill, as agents-list/v1.",
)
