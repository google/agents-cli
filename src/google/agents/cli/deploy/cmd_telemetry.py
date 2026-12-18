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

"""Transitional `agents-cli telemetry setup` BigQuery provisioning command."""

import click

from google.agents.cli._gcp_project import resolve_gcp_project
from google.agents.cli.deploy._bq_telemetry import (
    BigQueryRest,
    DeployTelemetry,
    dataset_name,
    valid_dataset_id,
)


@click.command("setup")
@click.option("--agent", required=True, help="Deployed agent name (the service name).")
@click.option(
    "--dataset",
    default=None,
    help="Dataset to create. Default: <agent>_telemetry; pass what the agent's "
    "BQ_ANALYTICS_DATASET_ID says when it differs.",
)
@click.option("--project", default=None, help="Google Cloud project of the agent.")
@click.option(
    "--region",
    default="US",
    show_default=True,
    help="BigQuery location for a new dataset.",
)
@click.option(
    "--writer",
    "writers",
    multiple=True,
    help="Identity that writes events: serviceAccount:EMAIL or principal://... Repeatable.",
)
def cmd_telemetry_setup(
    *,
    agent: str,
    dataset: str | None,
    project: str | None,
    region: str,
    writers: tuple[str, ...],
) -> None:
    """Create the BigQuery telemetry objects of an agent.

    Does what `agents-cli deploy` does as the deployer, for someone with BigQuery
    rights when the deployer had none. Safe to run again. Exits 1 if a step fails.
    """
    dataset = dataset or dataset_name(agent)
    if not valid_dataset_id(dataset):
        raise click.BadParameter(
            f"'{dataset}' is not a BigQuery dataset id (letters, digits, underscores)",
            param_hint="--dataset",
        )
    project = resolve_gcp_project(project, required=True)
    step = DeployTelemetry(
        api=BigQueryRest(),
        project=project,
        region=region,
        agent=agent,
        dataset=dataset,
        cluster=True,
    )
    step.prepare()
    failed = False
    for writer in writers or (None,):
        failed |= not step.finish(writer, admin=True).ok
    if failed:
        raise click.exceptions.Exit(1)
