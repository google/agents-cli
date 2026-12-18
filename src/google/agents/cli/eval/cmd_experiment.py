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

"""`agents-cli eval experiment` commands."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

import click

from google.agents.cli._click import LazyGroup, directory_option_with_legacy_path
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._output import Console
from google.agents.cli._trust import require_confirmation

_F = TypeVar("_F", bound=Callable[..., object])


def _experiment_scope_options(fn: _F) -> _F:
    """Attach shared `--agent`, canonical `-C/--directory`, and hidden `--path`."""
    fn = directory_option_with_legacy_path(
        "repo_path", help="Local agent repository path."
    )(fn)
    fn = click.option("--agent", default=None, help="Agent name to inspect.")(fn)
    return fn


def _experiment_remote_options(fn: _F) -> _F:
    """Attach GCS read options (`--project`, `--catalog-project`) to read commands."""
    fn = click.option(
        "--catalog-project",
        default=None,
        help="Catalog home project hosting gs://<home>-agents-cli.",
    )(fn)
    fn = click.option(
        "--project",
        default=None,
        help="GCP billing/quota project for GCS reads.",
    )(fn)
    return fn


@click.group("experiment", cls=LazyGroup)
def experiment_group() -> None:
    """Manage saved evaluation experiments."""


@click.command("list")
@json_output
@_experiment_scope_options
@_experiment_remote_options
def cmd_experiment_list(
    *,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    repo_path: Path | None,
) -> None:
    """List saved evaluation experiments."""
    from google.agents.cli.eval._experiments import list_eval_experiments

    doc = list_eval_experiments(
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    if not doc["experiments"]:
        console.print("No saved experiments found.", markup=False)
    for exp in doc["experiments"]:
        disp = f" ({exp['display_name']})" if exp.get("display_name") else ""
        base = (
            f"  baseline={exp['baseline_run_id']}" if exp.get("baseline_run_id") else ""
        )
        console.print(
            f"{exp['experiment_id']}{disp}  dataset={exp['dataset_id']}  "
            f"runs={len(exp['run_ids'])}{base}",
            markup=False,
        )
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


@click.command("save")
@json_output
@click.option(
    "--id",
    "experiment_id",
    default=None,
    help="Optional immutable slug ID ([a-z0-9-]{1,64}). Derived from --name when omitted.",
)
@click.option(
    "--name",
    required=True,
    help="Display name for the saved experiment.",
)
@click.option(
    "--description",
    default=None,
    help="Optional description for the saved experiment.",
)
@click.option(
    "--run",
    "run_ids",
    multiple=True,
    required=True,
    help="Run ID to include in the experiment. Repeat for multiple runs.",
)
@click.option(
    "--baseline",
    "baseline_run_id",
    default=None,
    help="Optional baseline run ID (must be included in --run).",
)
@_experiment_scope_options
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Overwrite an existing saved experiment with the same ID.",
)
def cmd_experiment_save(
    *,
    experiment_id: str | None,
    name: str,
    description: str | None,
    run_ids: tuple[str, ...],
    baseline_run_id: str | None,
    agent: str | None,
    repo_path: Path | None,
    force: bool,
) -> None:
    """Save a named evaluation experiment over pinned runs."""
    from google.agents.cli.eval._experiments import save_eval_experiment

    doc = save_eval_experiment(
        display_name=name,
        run_ids=run_ids,
        experiment_id=experiment_id,
        description=description,
        baseline_run_id=baseline_run_id,
        agent=agent,
        repo_path=repo_path,
        force=force,
        include_acc_url=True,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    link = doc.get("acc_url")
    team_link = doc.get("team_url")
    console = Console()
    console.print(
        f"Saved experiment {doc['experiment_id']} ({doc['display_name']}): "
        f"{len(doc['run_ids'])} run(s) on {doc['dataset_id']} ({doc['dataset_version']}).",
        markup=False,
    )
    if link:
        console.print(f"[bold]View this experiment in ACC:[/bold] {link}")
    if team_link:
        from rich.markup import escape

        console.print(
            f"[bold]View this experiment in team ACC:[/bold] {escape(team_link)}"
        )


@click.command("show")
@json_output
@click.argument("experiment_id")
@_experiment_scope_options
@_experiment_remote_options
def cmd_experiment_show(
    experiment_id: str,
    *,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    repo_path: Path | None,
) -> None:
    """Show a saved evaluation experiment."""
    from google.agents.cli.eval._experiments import show_eval_experiment

    doc = show_eval_experiment(
        experiment_id,
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        repo_path=repo_path,
        include_acc_url=True,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    link = doc.get("acc_url")
    team_link = doc.get("team_url")
    console = Console()
    _print_experiment_detail(console, doc)
    if link:
        console.print(f"[bold]View this experiment in ACC:[/bold] {link}")
    if team_link:
        from rich.markup import escape

        console.print(
            f"[bold]View this experiment in team ACC:[/bold] {escape(team_link)}"
        )


@click.command("update")
@json_output
@click.argument("experiment_id")
@click.option(
    "--name",
    default=None,
    help="New display name for the saved experiment.",
)
@click.option(
    "--description",
    default=None,
    help="Set or replace the description for the saved experiment.",
)
@click.option(
    "--clear-description",
    is_flag=True,
    default=False,
    help="Clear the saved experiment description.",
)
@click.option(
    "--run",
    "run_ids",
    multiple=True,
    help="Replace pinned run IDs. Repeat for multiple runs.",
)
@click.option(
    "--baseline",
    "baseline_run_id",
    default=None,
    help="Set the baseline run ID (must be in the pinned runs).",
)
@click.option(
    "--clear-baseline",
    is_flag=True,
    default=False,
    help="Clear the saved baseline run (sets baseline_run_id to null).",
)
@_experiment_scope_options
def cmd_experiment_update(
    experiment_id: str,
    *,
    name: str | None,
    description: str | None,
    clear_description: bool,
    run_ids: tuple[str, ...],
    baseline_run_id: str | None,
    clear_baseline: bool,
    agent: str | None,
    repo_path: Path | None,
) -> None:
    """Update a saved evaluation experiment."""
    from google.agents.cli.eval._experiments import update_eval_experiment

    if clear_description and description is not None:
        raise click.UsageError(
            "Specify either --description or --clear-description, not both."
        )
    if clear_baseline and baseline_run_id is not None:
        raise click.UsageError("Specify either --baseline or --clear-baseline, not both.")
    if (
        name is None
        and description is None
        and not clear_description
        and not run_ids
        and baseline_run_id is None
        and not clear_baseline
    ):
        raise click.UsageError(
            "Specify at least one edit flag (--name, --description, "
            "--clear-description, --run, --baseline, or --clear-baseline)."
        )

    doc = update_eval_experiment(
        experiment_id,
        display_name=name,
        description=description,
        clear_description=clear_description,
        run_ids=run_ids or None,
        baseline_run_id=baseline_run_id,
        clear_baseline=clear_baseline,
        agent=agent,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    ver = f" ({doc['dataset_version']})" if doc.get("dataset_version") else ""
    console.print(
        f"Updated experiment {doc['experiment_id']} ({doc['display_name']}): "
        f"{len(doc['run_ids'])} run(s) on {doc['dataset_id']}{ver}.",
        markup=False,
    )


@click.command("delete")
@json_output
@_experiment_scope_options
@require_confirmation(
    lambda kw: f"Delete saved experiment '{kw['experiment_id']}'? (Run Bundles are kept.)"
)
@click.argument("experiment_id")
def cmd_experiment_delete(
    experiment_id: str,
    *,
    agent: str | None,
    repo_path: Path | None,
    auto_approve: bool,
) -> None:
    """Delete a saved evaluation experiment."""
    from google.agents.cli.eval._experiments import delete_eval_experiment

    del auto_approve
    doc = delete_eval_experiment(
        experiment_id,
        agent=agent,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    console.print(
        f"Deleted experiment {doc['experiment_id']} (Run Bundles were not touched).",
        markup=False,
    )


@click.command("add-run")
@json_output
@click.argument("experiment_id")
@click.argument("run_ids", nargs=-1)
@click.option(
    "--run",
    "run_opts",
    multiple=True,
    help="Run ID to add to the experiment. Repeat for multiple runs.",
)
@_experiment_scope_options
def cmd_experiment_add_run(
    experiment_id: str,
    run_ids: tuple[str, ...],
    *,
    run_opts: tuple[str, ...],
    agent: str | None,
    repo_path: Path | None,
) -> None:
    """Add one or more runs to a saved evaluation experiment."""
    from google.agents.cli.eval._experiments import add_runs_to_experiment

    combined = _combine_run_ids(run_ids, run_opts, action="add")
    doc = add_runs_to_experiment(
        experiment_id,
        combined,
        agent=agent,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    console.print(
        f"Updated experiment {doc['experiment_id']} ({doc['display_name']}): "
        f"{len(doc['run_ids'])} run(s) on {doc['dataset_id']} ({doc['dataset_version']}).",
        markup=False,
    )


@click.command("remove-run")
@json_output
@click.argument("experiment_id")
@click.argument("run_ids", nargs=-1)
@click.option(
    "--run",
    "run_opts",
    multiple=True,
    help="Run ID to remove from the experiment. Repeat for multiple runs.",
)
@_experiment_scope_options
def cmd_experiment_remove_run(
    experiment_id: str,
    run_ids: tuple[str, ...],
    *,
    run_opts: tuple[str, ...],
    agent: str | None,
    repo_path: Path | None,
) -> None:
    """Remove one or more runs from a saved evaluation experiment."""
    from google.agents.cli.eval._experiments import remove_runs_from_experiment

    combined = _combine_run_ids(run_ids, run_opts, action="remove")
    doc = remove_runs_from_experiment(
        experiment_id,
        combined,
        agent=agent,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    base_note = (
        f"  baseline={doc['baseline_run_id']}"
        if doc.get("baseline_run_id")
        else "  baseline=(none)"
    )
    console.print(
        f"Updated experiment {doc['experiment_id']} ({doc['display_name']}): "
        f"{len(doc['run_ids'])} run(s){base_note}.",
        markup=False,
    )


@click.command("set-baseline")
@json_output
@click.argument("experiment_id")
@click.argument("run_id", required=False, default=None)
@click.option(
    "--clear",
    is_flag=True,
    default=False,
    help="Clear the saved baseline run (sets baseline_run_id to null).",
)
@_experiment_scope_options
def cmd_experiment_set_baseline(
    experiment_id: str,
    run_id: str | None,
    *,
    clear: bool,
    agent: str | None,
    repo_path: Path | None,
) -> None:
    """Set or clear the baseline run of a saved evaluation experiment."""
    from google.agents.cli.eval._experiments import set_experiment_baseline

    doc = set_experiment_baseline(
        experiment_id,
        run_id,
        clear=clear,
        agent=agent,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    if doc.get("baseline_run_id"):
        console.print(
            f"Set baseline of {doc['experiment_id']} to {doc['baseline_run_id']}.",
            markup=False,
        )
    else:
        console.print(
            f"Cleared baseline of {doc['experiment_id']}.",
            markup=False,
        )


def _print_experiment_detail(console: Console, doc: dict[str, object]) -> None:
    disp = doc.get("display_name") or doc["experiment_id"]
    ver = doc.get("dataset_version") or "(none)"
    baseline = doc.get("baseline_run_id") or "(none)"
    run_ids = doc.get("run_ids")
    runs_list = list(run_ids) if isinstance(run_ids, list) else []
    console.print(f"Experiment: {doc['experiment_id']} ({disp})", markup=False)
    if doc.get("description"):
        console.print(f"Description: {doc['description']}", markup=False)
    console.print(f"Dataset:    {doc['dataset_id']} ({ver})", markup=False)
    console.print(f"Baseline:   {baseline}", markup=False)
    console.print(f"Runs ({len(runs_list)}):", markup=False)
    for rid in runs_list:
        marker = " [baseline]" if rid == doc.get("baseline_run_id") else ""
        console.print(f"  - {rid}{marker}", markup=False)
    if doc.get("created_at"):
        console.print(f"Created:    {doc['created_at']}", markup=False)
    if doc.get("updated_at"):
        console.print(f"Updated:    {doc['updated_at']}", markup=False)


def _combine_run_ids(
    run_ids: tuple[str, ...], run_opts: tuple[str, ...], *, action: str
) -> tuple[str, ...]:
    combined = (*run_ids, *run_opts)
    if not combined:
        raise click.UsageError(f"Specify at least one run ID to {action}.")
    return combined


experiment_group.add_lazy_command(
    "list",
    "google.agents.cli.eval.cmd_experiment:cmd_experiment_list",
    "List saved evaluation experiments.",
)
experiment_group.add_lazy_command(
    "save",
    "google.agents.cli.eval.cmd_experiment:cmd_experiment_save",
    "Save a named evaluation experiment over pinned runs.",
)
experiment_group.add_lazy_command(
    "create",
    "google.agents.cli.eval.cmd_experiment:cmd_experiment_save",
    "Save a named evaluation experiment over pinned runs.",
    hidden=True,
)
experiment_group.add_lazy_command(
    "show",
    "google.agents.cli.eval.cmd_experiment:cmd_experiment_show",
    "Show a saved evaluation experiment.",
)
experiment_group.add_lazy_command(
    "update",
    "google.agents.cli.eval.cmd_experiment:cmd_experiment_update",
    "Update a saved evaluation experiment.",
)
experiment_group.add_lazy_command(
    "delete",
    "google.agents.cli.eval.cmd_experiment:cmd_experiment_delete",
    "Delete a saved evaluation experiment.",
)
experiment_group.add_lazy_command(
    "add-run",
    "google.agents.cli.eval.cmd_experiment:cmd_experiment_add_run",
    "Add one or more runs to a saved evaluation experiment.",
)
experiment_group.add_lazy_command(
    "remove-run",
    "google.agents.cli.eval.cmd_experiment:cmd_experiment_remove_run",
    "Remove one or more runs from a saved evaluation experiment.",
)
experiment_group.add_lazy_command(
    "set-baseline",
    "google.agents.cli.eval.cmd_experiment:cmd_experiment_set_baseline",
    "Set or clear the baseline run of a saved evaluation experiment.",
)
