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

"""`agents-cli deployments alerts` commands."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import LazyGroup, directory_option
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
    progress,
)
from google.agents.cli._output import Console
from google.agents.cli._targets import USER_TARGETS


def _shared_alert_options(func: Callable[..., Any]) -> Callable[..., Any]:
    options = (
        directory_option(help="Project directory (defaults to current directory)."),
        click.option("--agent", default=None, help="Agent name."),
        click.option(
            "--environment",
            "env",
            default=None,
            help="Catalog environment, e.g. dev, staging, prod.",
        ),
        click.option("--project", default=None, help="GCP project ID."),
        click.option("--region", default=None, help="GCP region."),
        click.option(
            "--target",
            type=click.Choice(USER_TARGETS),
            default=None,
            help="Deployment target.",
        ),
        click.option("--resource", default=None, help="Full or short GCP resource name."),
        click.option(
            "--catalog-project",
            default=None,
            help="Catalog home project hosting gs://<home>-agents-cli.",
        ),
        click.option(
            "--preset",
            type=click.Choice(["error-rate", "latency-p95"]),
            default=None,
            help="Alert preset to filter or manage (default: both presets).",
        ),
    )
    for opt in reversed(options):
        func = opt(func)
    return func


def _print_alerts_doc(doc: dict[str, Any]) -> None:
    console = Console()
    env_label = f" ({doc['env']})" if doc.get("env") else ""
    target_label = f" [{doc['target']}]" if doc.get("target") else ""
    project_label = f" {doc['project']}" if doc.get("project") else ""
    console.print(f"{doc['agent']}{env_label}{target_label}{project_label}", markup=False)
    if not doc["policies"]:
        console.print("No Cloud Monitoring alert policies found.", markup=False)
    for policy in doc["policies"]:
        kind = "managed" if policy["managed"] else "unmanaged"
        state = "enabled" if policy["enabled"] else "disabled"
        preset = policy.get("preset") or "-"
        thresh = (
            f" threshold={policy['threshold']} {policy.get('unit') or ''}".rstrip()
            if policy.get("threshold") is not None
            else ""
        )
        open_str = (
            f" open={policy['open_alerts']}"
            if policy.get("open_alerts") is not None
            else ""
        )
        console.print(
            f"  {policy['display_name']} [{kind}, {state}, preset={preset}{thresh}{open_str}]",
            markup=False,
        )
        if policy.get("console_url"):
            console.print(f"    {policy['console_url']}", markup=False)
    for change in doc.get("changes") or []:
        reason = f" ({change['reason']})" if change.get("reason") else ""
        console.print(
            f"  {change['operation']}: {change['policy_name']}{reason}",
            markup=False,
        )
    if doc.get("console_url"):
        console.print(f"Console: {doc['console_url']}", markup=False)
    for note in doc.get("notes") or []:
        console.print(f"Note: {note}", markup=False)


@click.group("alerts", cls=LazyGroup)
def alerts_group() -> None:
    """List, create and sync Cloud Monitoring alert policies for a deployed agent."""


@click.command("list")
@json_output
@_shared_alert_options
def cmd_alerts_list(
    *,
    directory: Path | None,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    preset: str | None,
) -> None:
    """List Cloud Monitoring alert policies for a deployed agent."""
    from google.agents.cli.deployments._alert_presets import list_deployment_alerts
    from google.agents.cli.deployments._gcp import GcpClient

    doc = list_deployment_alerts(
        GcpClient(),
        agent=agent,
        env=env,
        project=project,
        region=region,
        target=target,
        resource=resource,
        catalog_project=catalog_project,
        preset=preset,
        cwd=directory.resolve() if directory is not None else None,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return
    _print_alerts_doc(doc)


@click.command("create")
@json_output
@_shared_alert_options
def cmd_alerts_create(
    *,
    directory: Path | None,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    preset: str | None,
) -> None:
    """Create managed Cloud Monitoring alert policy presets for a deployed agent."""
    from google.agents.cli.deployments._alert_presets import create_deployment_alerts
    from google.agents.cli.deployments._gcp import GcpClient

    doc = create_deployment_alerts(
        GcpClient(),
        agent=agent,
        env=env,
        project=project,
        region=region,
        target=target,
        resource=resource,
        catalog_project=catalog_project,
        preset=preset,
        cwd=directory.resolve() if directory is not None else None,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return
    _print_alerts_doc(doc)


@click.command("sync")
@json_output(events=True)
@_shared_alert_options
def cmd_alerts_sync(
    *,
    directory: Path | None,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    preset: str | None,
) -> None:
    """Sync managed Cloud Monitoring alert policy presets without touching unmanaged policies."""
    from google.agents.cli.deployments._alert_presets import sync_deployment_alerts
    from google.agents.cli.deployments._gcp import GcpClient

    doc = sync_deployment_alerts(
        GcpClient(),
        agent=agent,
        env=env,
        project=project,
        region=region,
        target=target,
        resource=resource,
        catalog_project=catalog_project,
        preset=preset,
        on_progress=progress,
        cwd=directory.resolve() if directory is not None else None,
    )
    if output_mode() in (OutputMode.JSON, OutputMode.EVENTS):
        emit_result(doc)
        return
    _print_alerts_doc(doc)


alerts_group.add_lazy_command(
    "list",
    "google.agents.cli.deployments.cmd_alerts:cmd_alerts_list",
    "List Cloud Monitoring alert policies for a deployed agent.",
)
alerts_group.add_lazy_command(
    "create",
    "google.agents.cli.deployments.cmd_alerts:cmd_alerts_create",
    "Create managed Cloud Monitoring alert policy presets for a deployed agent.",
)
alerts_group.add_lazy_command(
    "sync",
    "google.agents.cli.deployments.cmd_alerts:cmd_alerts_sync",
    "Sync managed Cloud Monitoring alert policy presets without touching unmanaged policies.",
)
