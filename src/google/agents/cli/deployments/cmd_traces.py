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

"""`agents-cli deployments traces` and `deployments trace`."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._json_output import CommandError, ErrorCode, json_error_boundary
from google.agents.cli._output import Console, emit
from google.agents.cli._targets import USER_TARGETS
from google.agents.cli.deployments._atif import (
    InvalidStepRangeError,
    InvalidTrajectoryError,
    TrajectoryDocument,
)
from google.agents.cli.deployments._atif2 import is_atif2
from google.agents.cli.deployments._atif_outline import parse_step_range
from google.agents.cli.deployments._gcp import GcpClient
from google.agents.cli.deployments._trajectory_store import (
    ATIF_CHOICES,
    DEFAULT_ATIF,
    DEFAULT_TRACE_LIMIT,
    get_deployment_trace,
    label_atif,
    list_deployment_traces,
)


def shared_trace_options(fn):
    """Click options shared across `traces`, `trace`, and `trace-series` (excluding `--target`)."""
    options = [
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
        click.option("--resource", default=None, help="Full or short GCP resource name."),
        click.option(
            "--catalog-project",
            default=None,
            help="Catalog home project hosting gs://<home>-agents-cli.",
        ),
        click.option(
            "--billing-project",
            default=None,
            help="GCP project billed for BigQuery jobs (defaults to env project).",
        ),
        click.option(
            "--trajectories",
            "trajectories_override",
            default=None,
            help="Explicit gs:// prefix, bq://[project.]dataset, or file:///ABSOLUTE/DIR override.",
        ),
        click.option(
            "--json", "as_json", is_flag=True, default=False, help="Output as JSON."
        ),
    ]
    for opt in reversed(options):
        fn = opt(fn)
    return fn


def _common_trace_options(fn):
    fn = click.option(
        "--target",
        type=click.Choice(USER_TARGETS),
        default=None,
        help="Deployment target.",
    )(fn)
    return shared_trace_options(fn)


def _atif_option(fn):
    return click.option(
        "--atif",
        type=click.Choice(ATIF_CHOICES),
        default=DEFAULT_ATIF,
        show_default=True,
        help="2 (default) serves ATIF 2.0 for BigQuery, local, GCS, file and extension "
        "documents; 1 keeps ATIF 1.8 for legacy readers (a 2.0 document is served as written "
        "either way; Cloud Trace keeps 1.8; schema_version names the version).",
    )(fn)


@click.command("traces")
@_common_trace_options
@_atif_option
@click.option("--since", default=None, help="ISO-8601 start timestamp filter.")
@click.option("--until", default=None, help="ISO-8601 end timestamp filter.")
@click.option(
    "--limit",
    type=click.IntRange(1, 200),
    default=DEFAULT_TRACE_LIMIT,
    show_default=True,
    help="Maximum traces to return.",
)
@click.option("--page-token", default=None, help="Pagination token for older traces.")
@click.option(
    "--search",
    default=None,
    help="Match the opening message, agent, user or session id prefix (BigQuery only).",
)
@click.option(
    "--session",
    default=None,
    help="Filter traces to one session id.",
)
def cmd_traces(
    *,
    directory: Path | None,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    billing_project: str | None,
    trajectories_override: str | None,
    since: str | None,
    until: str | None,
    limit: int,
    page_token: str | None,
    search: str | None,
    session: str | None,
    atif: str,
    as_json: bool,
) -> None:
    """List recent trajectories for a deployed agent."""
    client = GcpClient()
    doc = json_error_boundary(
        as_json,
        lambda: list_deployment_traces(
            client,
            agent=agent,
            env=env,
            project=project,
            region=region,
            target=target,
            resource=resource,
            catalog_project=catalog_project,
            billing_project=billing_project,
            trajectories_override=trajectories_override,
            since=since,
            until=until,
            limit=limit,
            page_token=page_token,
            search=search,
            session=session,
            atif=atif,
            cwd=directory.resolve() if directory is not None else None,
        ),
    )
    label_atif(doc, atif)
    if as_json:
        emit(doc)
        return

    console = Console()
    console.print(
        f"Traces for {doc['agent']} (source={doc['source']}, "
        f"content_captured={doc['content_captured']})",
        markup=False,
    )
    for row in doc["traces"]:
        title = f"  {row['title']}" if row.get("title") else ""
        console.print(
            f"  {row['id']}  {row['start']}  [{row['status']}]{title}",
            markup=False,
        )
    for note in doc.get("notes") or []:
        console.print(f"Note: {note}", markup=False)


@click.command("trace")
@click.argument("trace_id")
@_common_trace_options
@_atif_option
@click.option(
    "--trajectory",
    "trajectory_id",
    default=None,
    help="With --outline or --steps on an ATIF 2.0 bundle: this trajectory, not the root.",
)
@click.option(
    "--refresh",
    is_flag=True,
    default=False,
    help="Read again instead of from the kept trajectory, and keep the new read.",
)
@click.option(
    "--outline",
    is_flag=True,
    default=False,
    help="Print every step with light fields only (trace-outline/v1).",
)
@click.option(
    "--steps",
    "step_range",
    default=None,
    help="Print the full content of steps N or N-M (trace-steps/v1).",
)
def cmd_trace(
    *,
    trace_id: str,
    directory: Path | None,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    billing_project: str | None,
    trajectories_override: str | None,
    as_json: bool,
    refresh: bool,
    outline: bool,
    step_range: str | None,
    atif: str,
    trajectory_id: str | None,
) -> None:
    """Fetch one ATIF trajectory for a deployed agent."""
    if outline and step_range:
        raise click.UsageError("Use --outline or --steps, not both.")
    if (outline or step_range) and not as_json:
        raise click.UsageError("--outline and --steps print JSON: add --json.")

    def _read_trace() -> tuple[dict[str, Any], Any]:
        try:
            wanted = parse_step_range(step_range) if step_range else None
        except InvalidStepRangeError as exc:
            raise CommandError(ErrorCode.BAD_PARAM, str(exc)) from exc
        client = GcpClient()
        doc = get_deployment_trace(
            client,
            trace_id=trace_id,
            agent=agent,
            env=env,
            project=project,
            region=region,
            target=target,
            resource=resource,
            catalog_project=catalog_project,
            billing_project=billing_project,
            trajectories_override=trajectories_override,
            refresh=refresh,
            atif=atif,
            cwd=directory.resolve() if directory is not None else None,
        )
        return doc, wanted

    def _slice_trace(
        doc: dict[str, Any], wanted: Any
    ) -> tuple[TrajectoryDocument, dict[str, Any] | None]:
        try:
            traj = TrajectoryDocument.from_dict(doc)
            if outline:
                return traj, traj.outline(trajectory_id)
            if wanted:
                return traj, traj.steps(wanted, trajectory_id)
        except InvalidStepRangeError as exc:
            raise CommandError(ErrorCode.BAD_PARAM, str(exc)) from exc
        except InvalidTrajectoryError as exc:
            raise click.ClickException(str(exc)) from exc
        return traj, None

    doc, wanted = json_error_boundary(as_json, _read_trace)
    traj, sliced = json_error_boundary(as_json, lambda: _slice_trace(doc, wanted))
    if sliced is not None:
        emit(sliced)
        return
    if as_json:
        emit(doc)
        return

    console = Console()
    if is_atif2(doc):
        try:
            rows = traj.outline(trajectory_id)
        except InvalidTrajectoryError as exc:
            raise click.ClickException(str(exc)) from exc
        console.print(
            f"Trajectory {doc.get('session_id', '(no session id)')} ({doc['schema_version']}, "
            f"{len(rows['trajectories']) if 'trajectories' in rows else 1} trajectory(ies), "
            f"{len(rows['steps'])} step(s) in the first)",
            markup=False,
        )
        for row in rows["steps"]:
            console.print(
                f"  [{row.get('step_id')}] {row.get('source')}: {row['preview']}",
                markup=False,
            )
        return
    console.print(
        f"Trajectory {doc.get('session_id', '(no session id)')} ({doc['schema_version']}, "
        f"{len(doc['steps'])} step(s))",
        markup=False,
    )
    for step in doc["steps"]:
        if not isinstance(step, Mapping):
            continue
        console.print(
            f"  [{step.get('step_id')}] {step.get('source')}: {step.get('message', '')}",
            markup=False,
        )
