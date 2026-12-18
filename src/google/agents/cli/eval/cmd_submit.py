# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import logging
import re
from pathlib import Path

import click
from rich.table import Table

import google.agents.cli._gcp_project as _gcp_project
import google.agents.cli._project as _project
from google.agents.cli._agent_platform import AgentPlatformClient
from google.agents.cli._agent_platform_types import types
from google.agents.cli._click import directory_option
from google.agents.cli._output import Console
from google.agents.cli.deploy._operation import (
    METADATA_FILE,
    read_remote_agent_runtime_id,
)
from google.agents.cli.eval import _paths
from google.agents.cli.eval.eval_utils import (
    prepare_eval_metrics_full,
    print_results_table,
    resolve_eval_region,
    save_evaluation_artifacts,
)

# The label the Eval Service SDK sets on a run when it's given an Agent Runtime
# `agent`, to tie the run to that deployment.
_AGENT_RUNTIME_LABEL = "vertex-ai-evaluation-agent-engine-id"
# A managed Gemini agent, as opposed to Agent Runtime's `.../reasoningEngines/...`.
_GEMINI_AGENT_RESOURCE = re.compile(r"projects/[^/]+/locations/[^/]+/agents/[^/]+")


def _get_eval_client(project: str | None, region: str | None) -> AgentPlatformClient:
    """Resolves GCP project and region, then initializes the Gemini platform client."""
    resolved_project = _gcp_project.resolve_gcp_project(project, required=True)
    return AgentPlatformClient(
        project=resolved_project, location=resolve_eval_region(region)
    )


def _deployed_agent_labels(
    console: Console, directory: Path | None = None
) -> dict[str, str] | None:
    """Labels that tag a run with the agent `agents-cli deploy` last deployed.

    Only the label is set, not the run's `agent`: passing `agent` would make the
    service run inference again instead of grading the dataset as given.
    """
    # `agents-cli deploy` writes the file at the project root; submit doesn't
    # chdir there because --dataset is relative to the cwd.
    project_root = (
        _project.find_project_root(directory)
        if directory is not None
        else _project.find_project_root()
    )
    deployed = read_remote_agent_runtime_id(project_root)
    if not deployed:
        return None
    engine_id = deployed.rsplit("/", 1)[-1]
    console.print(
        f"Tagging the run with Agent Runtime deployment [cyan]{deployed}[/cyan] "
        f"(from {METADATA_FILE})."
    )
    return {_AGENT_RUNTIME_LABEL: engine_id}


@click.command("submit", deprecated=True)
@directory_option(help="Agent project directory (defaults to current directory).")
@click.option(
    "--resource-name",
    help="Resource name of the deployment on Agent Runtime in Gemini platform "
    "(e.g. projects/.../locations/.../reasoningEngines/...). The service runs "
    "inference on this agent. Without it, the dataset is graded as given and "
    f"the run is tagged with the agent recorded in {METADATA_FILE}, if any.",
)
@click.option(
    "--dataset",
    type=click.Path(exists=True, dir_okay=False),
    required=True,
    help="Path to evaluation dataset file (JSON trace etc.).",
)
@click.option(
    "--dest",
    required=True,
    help="GCS output bucket URI prefix staging path (e.g., gs://my-bucket).",
)
@click.option(
    "--metrics",
    "metrics_str",
    help="Comma-separated list of metrics to evaluate (e.g., 'final_response_quality,grounding').",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(dir_okay=False),
    help="Path to a JSON or YAML file containing metrics to run and custom metrics configuration.",
)
@click.option(
    "--project",
    default=None,
    help="GCP project ID. Overrides GOOGLE_CLOUD_PROJECT and ADC.",
)
@click.option(
    "--region",
    default=None,
    help="GCP region for the Eval Service in Gemini platform. Defaults to 'global'.",
)
@click.option(
    "--experiment",
    default=None,
    help="Resource name of an existing evaluation experiment to add the run to "
    "(e.g. projects/.../locations/.../evaluationExperiments/...). Defaults to "
    "a new experiment for each run.",
)
@click.option(
    "--display-name",
    default=None,
    help="Display name for the run, and for the experiment when one is created.",
)
def cmd_submit(
    dataset: str,
    dest: str,
    *,
    directory: Path | None = None,
    resource_name: str | None = None,
    metrics_str: str | None = None,
    config_path: str | None = None,
    project: str | None = None,
    region: str | None = None,
    experiment: str | None = None,
    display_name: str | None = None,
) -> None:
    """Submit an E2E cloud-side evaluation run on the Eval Service in Gemini platform."""
    console = Console()

    # Managed Gemini agents accept only the v1 built-ins, which the SDK picks
    # for most bare names.
    is_gemini_agent = bool(
        resource_name and _GEMINI_AGENT_RESOURCE.fullmatch(resource_name)
    )
    prepared = prepare_eval_metrics_full(
        config_path=config_path,
        metrics_str=metrics_str,
        default_metrics=["final_response_quality"],
        console=console,
        resolve_builtin_versions=not is_gemini_agent,
    )
    client_metrics = prepared.metrics
    if prepared.thresholds:
        logging.warning(
            "`eval submit` ignores 'thresholds' in the eval config; grade with "
            "`eval grade` or `eval run` to gate on scores."
        )

    console.print(f"Loading dataset from [cyan]{dataset}[/cyan]...")
    try:
        with open(dataset, encoding="utf-8") as f:
            data = f.read()
            ds = types.EvaluationDataset.model_validate_json(data)
    except Exception as e:
        raise click.ClickException("Failed to load evaluation dataset.") from e

    # With --resource-name the SDK labels the run itself.
    labels = None if resource_name else _deployed_agent_labels(console, directory)

    console.print(f"Submitting cloud evaluation run to [cyan]{dest}[/cyan]...")
    try:
        client = _get_eval_client(project, region)
        run_res = client.evals.create_evaluation_run(
            dataset=ds,
            dest=dest,
            metrics=client_metrics,
            agent=resource_name,
            labels=labels,
            # When None, the SDK creates an experiment so the run shows in the console.
            evaluation_experiment=experiment,
            display_name=display_name,
        )
        run_name = getattr(run_res, "name", None)
        console.print("\n[green]Evaluation run submitted successfully![/green]")
        if run_name:
            console.print(f"Resource Name: [bold]{run_name}[/bold]")
            console.print(
                f"View results using: [bold]agents-cli eval results --run-id {run_name}[/bold] (deprecated)"
            )
        else:
            console.print("Resource Name: [bold]Unknown[/bold]")
            logging.warning(
                "Could not retrieve the evaluation run resource name. Please check "
                "the Google Cloud Console to track the status of the run."
            )
    except click.ClickException:
        raise
    except Exception as e:
        raise click.ClickException("Failed to submit cloud evaluation run.") from e


@click.command("results", deprecated=True)
@directory_option(help="Agent project directory (defaults to current directory).")
@click.option(
    "--run-id",
    required=True,
    help="Evaluation run resource ID/name.",
)
@click.option(
    "--output",
    "-o",
    "output_path",
    type=click.Path(file_okay=False, dir_okay=True),
    help="Directory to save evaluation results and artifacts.",
)
@click.option(
    "--project",
    default=None,
    help="GCP project ID. Overrides GOOGLE_CLOUD_PROJECT and ADC.",
)
@click.option(
    "--region",
    default=None,
    help="GCP region for the Eval Service in Gemini platform. Defaults to 'global'.",
)
def cmd_results(
    run_id: str,
    output_path: str | None = None,
    project: str | None = None,
    region: str | None = None,
    *,
    directory: Path | None = None,
) -> None:
    """Fetch results from a completed cloud evaluation run (use `eval runs show` for local/GCS Run Bundles)."""
    console = Console()
    console.print(f"Retrieving results for evaluation run [cyan]{run_id}[/cyan]...")
    try:
        client = _get_eval_client(project, region)
        run = client.evals.get_evaluation_run(name=run_id, include_evaluation_items=True)

        table = Table(
            title="Evaluation Run Status",
            show_header=True,
            header_style="bold magenta",
        )
        table.add_column("Property", style="cyan")
        table.add_column("Value", style="green")

        properties = {
            "Name": getattr(run, "name", "N/A"),
            "Display Name": getattr(run, "display_name", "N/A"),
            "State": getattr(run, "state", "N/A"),
        }
        for k, v in properties.items():
            table.add_row(str(k), str(v))

        console.print("\n", table, "\n")

        results_obj = getattr(run, "evaluation_item_results", None)
        if results_obj and hasattr(results_obj, "evaluation_dataset"):
            for ds in getattr(results_obj, "evaluation_dataset", []):
                if hasattr(ds, "eval_dataset_df"):
                    ds.eval_dataset_df = None

        results_obj = getattr(run, "evaluation_item_results", None)
        if results_obj:
            if not output_path:
                project_root = (
                    _project.find_project_root(directory)
                    if directory is not None
                    else _project.find_project_root()
                )
                if not project_root:
                    raise click.ClickException(
                        "Must be in a valid agent project directory unless --output is specified."
                    )
                output_path = str(_paths.default_grade_results_dir(project_root))

            save_evaluation_artifacts(results_obj, output_path, console)
            print_results_table(results_obj, console)
        else:
            state = getattr(run, "state", "UNKNOWN")
            console.print(
                f"[yellow]Run does not have summary metrics yet (current state: {state}).[/yellow]"
            )
            console.print(
                f"If the run is still in progress, check back later using: [bold]agents-cli eval results --run-id {run_id}[/bold] (deprecated)"
            )

    except click.ClickException:
        raise
    except Exception as e:
        raise click.ClickException("Failed to retrieve evaluation run results.") from e
