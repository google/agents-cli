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

"""`agents-cli observability`: manage per-environment customer agent observability."""

from __future__ import annotations

import click

from google.agents.cli._click import LazyGroup


@click.group("observability", cls=LazyGroup)
def observability_group() -> None:
    """Manage per-environment agent observability backends (BigQuery Agent Analytics).

    \b
    Subcommands:
      enable   Enable persistent observability for an environment
      disable  Disable persistent observability for an environment
      status   Report 3-state observability status (off, waiting, on)
    """


observability_group.add_lazy_command(
    "enable",
    "google.agents.cli.observability.cmd_observability:cmd_enable",
    "Enable persistent observability for an environment.",
)
observability_group.add_lazy_command(
    "disable",
    "google.agents.cli.observability.cmd_observability:cmd_disable",
    "Disable persistent observability for an environment.",
)
observability_group.add_lazy_command(
    "status",
    "google.agents.cli.observability.cmd_observability:cmd_status",
    "Report 3-state observability status (off, waiting, on).",
)
