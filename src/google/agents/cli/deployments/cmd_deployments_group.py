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

"""`agents-cli deployments` lazy command group."""

from __future__ import annotations

import click

from google.agents.cli._click import LazyGroup


@click.group("deployments", cls=LazyGroup)
def deployments_group() -> None:
    """Inspect deployed agents, revisions, traces, and logs."""


deployments_group.add_lazy_command(
    "list",
    "google.agents.cli.deployments.cmd_list:cmd_list",
    "List Agent Runtime and Cloud Run deployments in a GCP project.",
)
deployments_group.add_lazy_command(
    "revisions",
    "google.agents.cli.deployments.cmd_revisions:cmd_revisions",
    "Show live revisions and traffic split for a deployed agent.",
)
deployments_group.add_lazy_command(
    "traces",
    "google.agents.cli.deployments.cmd_traces:cmd_traces",
    "List recent trajectories for a deployed agent.",
)
deployments_group.add_lazy_command(
    "trace",
    "google.agents.cli.deployments.cmd_traces:cmd_trace",
    "Fetch one ATIF trajectory for a deployed agent.",
)
deployments_group.add_lazy_command(
    "trace-series",
    "google.agents.cli.deployments.cmd_trace_series:cmd_trace_series",
    "Count a deployed agent's turns, errors, latency and tokens per time bucket.",
)
deployments_group.add_lazy_command(
    "logs",
    "google.agents.cli.deployments.cmd_logs:cmd_logs",
    "List recent Cloud Logging entries for a deployed agent.",
)
deployments_group.add_lazy_command(
    "metrics",
    "google.agents.cli.deployments.cmd_metrics:cmd_metrics",
    "Read Cloud Monitoring request, error, latency and resource metrics for a deployed agent.",
)
deployments_group.add_lazy_command(
    "alerts",
    "google.agents.cli.deployments.cmd_alerts:alerts_group",
    "List, create and sync Cloud Monitoring alert policies for a deployed agent.",
)
