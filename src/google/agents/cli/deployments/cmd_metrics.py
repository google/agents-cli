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

"""`agents-cli deployments metrics`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._json_output import json_error_boundary
from google.agents.cli._output import Console, emit
from google.agents.cli._targets import USER_TARGETS
from google.agents.cli.deployments._cloud_monitoring import (
    DEFAULT_METRICS_RANGE,
    METRICS_RANGES,
    fetch_deployment_metrics,
)
from google.agents.cli.deployments._gcp import GcpClient


def _format_summary_value(summary: dict[str, Any]) -> str:
    val = summary.get("value")
    if val is None:
        return "n/a"
    unit = summary.get("unit")
    if unit == "ms":
        num = float(val)
        return f"{num / 1000:.1f} s" if num >= 1000 else f"{round(num)} ms"
    if isinstance(val, int) or (isinstance(val, float) and val.is_integer()):
        return f"{int(val):,}"
    return f"{val:.2f}"


@click.command("metrics")
@directory_option(help="Project directory (defaults to current directory).")
@click.option("--agent", default=None, help="Agent name.")
@click.option(
    "--environment",
    "env",
    default=None,
    help="Catalog environment, e.g. dev, staging, prod.",
)
@click.option("--project", default=None, help="GCP project ID.")
@click.option("--region", default=None, help="GCP region.")
@click.option(
    "--target",
    type=click.Choice(USER_TARGETS),
    default=None,
    help="Deployment target.",
)
@click.option("--resource", default=None, help="Full or short GCP resource name.")
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project hosting gs://<home>-agents-cli.",
)
@click.option(
    "--range",
    "range_id",
    type=click.Choice(tuple(METRICS_RANGES)),
    default=DEFAULT_METRICS_RANGE,
    show_default=True,
    help="Metrics time window (1h, 6h, 1d, 7d, 30d).",
)
@click.option("--revision", default=None, help="Cloud Run revision filter.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_metrics(
    *,
    directory: Path | None,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    range_id: str,
    revision: str | None,
    as_json: bool,
) -> None:
    """Read Cloud Monitoring request, error, latency and resource metrics for a deployed agent."""
    client = GcpClient()
    doc = json_error_boundary(
        as_json,
        lambda: fetch_deployment_metrics(
            client,
            agent=agent,
            env=env,
            project=project,
            region=region,
            target=target,
            resource=resource,
            catalog_project=catalog_project,
            range_id=range_id,
            revision=revision,
            cwd=directory.resolve() if directory is not None else None,
        ),
    )
    if as_json:
        emit(doc)
        return

    console = Console()
    env_label = f" ({doc['env']})" if doc.get("env") else ""
    if doc.get("resource"):
        console.print(
            f"{doc['agent']}{env_label} [{doc['target']}] {doc['resource']}",
            markup=False,
        )
    else:
        console.print(
            f"{doc['agent']}{env_label}: no Cloud Monitoring metrics", markup=False
        )
    console.print(
        f"Range: {doc['range']} ({doc['start']} to {doc['end']}, "
        f"{doc['bucket_seconds']}s buckets)",
        markup=False,
    )
    for item in doc["summaries"]:
        detail = f" ({item['detail']})" if item.get("detail") else ""
        console.print(
            f"  {item['label']}: {_format_summary_value(item)}{detail}",
            markup=False,
        )
    if doc.get("console_url"):
        console.print(f"Console: {doc['console_url']}", markup=False)
    for note in doc.get("notes") or []:
        console.print(f"Note: {note}", markup=False)
