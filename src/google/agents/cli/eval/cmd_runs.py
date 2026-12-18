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

"""`agents-cli eval runs` commands."""

from __future__ import annotations

import logging
from pathlib import Path

import click

from google.agent_eval.verdicts import agent_verdict
from google.agents.cli._click import LazyGroup, directory_option_with_legacy_path
from google.agents.cli._json_output import (
    CommandError,
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._output import Console
from google.agents.cli._project import find_project_root
from google.agents.cli.eval._bundles import (
    list_eval_runs,
    show_eval_run,
    show_eval_trajectory,
    summarize_eval_runs,
)
from google.agents.cli.eval._datasets import resolve_eval_workspace_root
from google.agents.cli.eval._labels import (
    EVAL_RUN_LABELS_SCHEMA,
    find_local_run_file,
    parse_label_options,
    update_run_labels_file,
    validate_remove_keys,
)

# Runs whose cases `eval runs list --cases` prints: the Experiments tab reads 25.
CASES_DEFAULT = 25


@click.group("runs", cls=LazyGroup)
def runs_group() -> None:
    """Inspect evaluation run bundles."""


@click.command("list")
@json_output
@click.option("--agent", default=None, help="Agent name to inspect.")
@click.option(
    "--project",
    default=None,
    help="GCP billing/quota project for GCS reads.",
)
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project hosting gs://<home>-agents-cli.",
)
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@click.option(
    "--harbor-results",
    default=None,
    help="Run bundle directory or gs:// URI (local path or gs://bucket[/prefix]).",
)
@click.option(
    "--cases",
    "cases_limit",
    type=click.IntRange(min=1),
    is_flag=False,
    flag_value=CASES_DEFAULT,
    default=None,
    help="With --json, also print the case results of the newest N runs (default "
    f"{CASES_DEFAULT}), as `eval runs show` does, by run id.",
)
def cmd_runs_list(
    *,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    repo_path: Path | None,
    harbor_results: str | None,
    cases_limit: int | None,
) -> None:
    """List normalized evaluation run bundles."""
    doc = list_eval_runs(
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        repo_path=repo_path,
        harbor_results=harbor_results,
        cases_limit=cases_limit or 0,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    if not doc["runs"]:
        console.print("No evaluation runs found.", markup=False)
    for run in doc["runs"]:
        counts = run["counts"]
        disp = f" ({run['display_name']})" if run.get("display_name") else ""
        flag = "  INCOMPLETE" if run.get("conversion_incomplete") else ""
        source_label = (run.get("labels") or {}).get("source") or run["engine"]
        dataset_id = (run.get("dataset") or {}).get("id")
        ds_label = f"  dataset={dataset_id}" if dataset_id else ""
        # Graded runs have scores, not passes.
        tally = (
            f"scored={counts['scored']}/{counts['total']}"
            if counts.get("scored")
            else f"passed={counts['passed']}/{counts['total']}"
        )
        console.print(
            f"{run['run_id']}{disp}  [{source_label}]{ds_label}  state={run['state']}  "
            f"{tally}{flag}",
            markup=False,
        )
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


@click.command("summary")
@json_output
@click.option(
    "--agent",
    "agents",
    multiple=True,
    required=True,
    help="Agent name to inspect. Repeat for several.",
)
@click.option(
    "--project",
    default=None,
    help="GCP billing/quota project for GCS reads.",
)
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project hosting gs://<home>-agents-cli.",
)
def cmd_runs_summary(
    *,
    agents: tuple[str, ...],
    project: str | None,
    catalog_project: str | None,
) -> None:
    """List eval runs for several agents at once.

    \b
    Each agent gets what `eval runs list --agent AGENT` prints, read in one
    process, so a fleet view needs one command instead of one per agent.

    \b
    Examples:
      agents-cli eval runs summary --agent weather --agent support --json
    """
    doc = summarize_eval_runs(agents, project=project, catalog_project=catalog_project)
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    for listed in doc["agents"]:
        verdict = agent_verdict(listed).verdict
        console.print(
            f"{listed['agent']}: {len(listed['runs'])} runs"
            + (f"  verdict: {verdict}" if verdict else ""),
            markup=False,
        )
    for failure in doc["errors"]:
        console.print(
            f"{failure['agent']}: could not read ({failure['message']})", markup=False
        )
    for entry in doc.get("unread", []):
        where = f" for {entry['fleet']}" if entry.get("fleet") else ""
        console.print(
            f"Extension {entry['source']}{where}: could not read ({entry['reason']})",
            markup=False,
        )


@click.command("show")
@json_output
@click.argument("run_id")
@click.option("--agent", default=None, help="Agent name to inspect.")
@click.option(
    "--project",
    default=None,
    help="GCP billing/quota project for GCS reads.",
)
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project hosting gs://<home>-agents-cli.",
)
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@click.option(
    "--harbor-results",
    default=None,
    help="Run bundle directory or gs:// URI (local path or gs://bucket[/prefix]).",
)
def cmd_runs_show(
    run_id: str,
    *,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    repo_path: Path | None,
    harbor_results: str | None,
) -> None:
    """Show a single evaluation run bundle and its case results."""
    doc = show_eval_run(
        run_id,
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        repo_path=repo_path,
        harbor_results=harbor_results,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    run = doc["run"]
    counts = run["counts"]
    console.print(f"Run:     {run['run_id']}", markup=False)
    console.print(f"Engine:  {run['engine']} ({run['state']})", markup=False)
    verdict = run.get("verdict")
    if isinstance(verdict, str) and verdict:
        console.print(f"Verdict: {verdict}", markup=False)
    source_label = (run.get("labels") or {}).get("source")
    if source_label:
        console.print(f"Source:  {source_label}", markup=False)
    if run.get("conversion_incomplete"):
        console.print(
            "Warning: INCOMPLETE conversion; results are partial.",
            markup=False,
        )
        for conv_note in run.get("conversion_notes", []):
            console.print(f"  {conv_note}", markup=False)
    console.print(
        f"Counts:  total={counts['total']} passed={counts['passed']} "
        f"failed={counts['failed']} errored={counts['errored']} "
        f"infra_excluded={counts['infra_excluded']}"
        + (f" scored={counts['scored']}" if counts.get("scored") else ""),
        markup=False,
    )
    for m in run["metrics"]:
        mean_str = f"{m['mean']:.4f}" if m.get("mean") is not None else "n/a"
        console.print(f"Metric {m['name']}: mean={mean_str}", markup=False)
    for case in doc["cases"]:
        console.print(
            f"  [{case['outcome']}] {case['case_id']} -> {case['trajectory_id']}",
            markup=False,
        )
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


@click.command("trajectory")
@json_output
@click.argument("run_id")
@click.argument("trajectory_id")
@click.option("--agent", default=None, help="Agent name to inspect.")
@click.option(
    "--project",
    default=None,
    help="GCP billing/quota project for GCS reads.",
)
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project hosting gs://<home>-agents-cli.",
)
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@click.option(
    "--harbor-results",
    default=None,
    help="Run bundle directory or gs:// URI (local path or gs://bucket[/prefix]).",
)
@click.option(
    "--events",
    is_flag=True,
    default=False,
    help="Also print the trial's ADK events (`adk_events`), when its run bundle "
    "kept them.",
)
def cmd_runs_trajectory(
    run_id: str,
    trajectory_id: str,
    *,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    repo_path: Path | None,
    harbor_results: str | None,
    events: bool,
) -> None:
    """Show one case's trajectory from an evaluation run.

    \b
    TRAJECTORY_ID is a case's `trajectory_id` as `eval runs show` prints it.
    Only that case's files are read, so a large run's trajectory opens fast.

    \b
    Examples:
      agents-cli eval runs trajectory harbor-smoke-1-0f58c7b56e3f harbor:smoke-1:hello__a1b2 --json
    """
    doc = show_eval_trajectory(
        run_id,
        trajectory_id,
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        repo_path=repo_path,
        harbor_results=harbor_results,
        events=events,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    traj = doc.get("trajectory") or {}
    steps = traj.get("steps")
    if not isinstance(steps, list):
        trajs = traj.get("trajectories")
        steps = (
            trajs[0].get("steps")
            if isinstance(trajs, list) and trajs and isinstance(trajs[0], dict)
            else []
        ) or []
    console.print(f"Trajectory: {doc['trajectory_id']}", markup=False)
    console.print(f"Format:     {doc['format'] or 'none'}", markup=False)
    console.print(f"Steps:      {len(steps)}", markup=False)
    if doc.get("adk_events") is not None:
        console.print(f"ADK events: {len(doc['adk_events'])}", markup=False)
    if doc.get("source_path"):
        console.print(f"Read from:  {doc['source_path']}", markup=False)
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


@click.command("tag")
@json_output
@click.argument("run_id")
@click.option(
    "--tag",
    "tags",
    multiple=True,
    metavar="KEY=VALUE",
    help="Set a tag on the run (format: 'KEY=VALUE'). Repeatable.",
)
@click.option(
    "--label",
    "labels",
    multiple=True,
    metavar="KEY=VALUE",
    hidden=True,
    help="Deprecated alias for --tag.",
)
@click.option(
    "--link",
    "links",
    multiple=True,
    metavar="NAME=URL",
    help="Set an HTTPS hyperlink on the run (format: 'NAME=URL'). Repeatable.",
)
@click.option(
    "--remove",
    "removals",
    multiple=True,
    metavar="KEY",
    help="Remove a tag key or 'link.<name>' from the run. Repeatable.",
)
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
def cmd_runs_tag(
    run_id: str,
    *,
    tags: tuple[str, ...],
    labels: tuple[str, ...],
    links: tuple[str, ...],
    removals: tuple[str, ...],
    repo_path: Path | None,
) -> None:
    """Attach, update, or remove tags and hyperlinks on a local evaluation run.

    \b
    Examples:
      agents-cli eval runs tag results_20261103_063000 --tag env_note=nightly --link pr=https://github.com/org/repo/pull/42
      agents-cli eval runs tag results_20261103_063000 --remove link.pr
    """
    ctx = click.get_current_context(silent=True)
    used_label_cmd = ctx is not None and ctx.info_name == "label"
    used_label_flag = bool(labels)
    if used_label_cmd and used_label_flag:
        logging.warning(
            "`eval runs label` and `--label` are deprecated; use `eval runs tag` and `--tag` instead."
        )
    elif used_label_cmd:
        logging.warning("`eval runs label` is deprecated; use `eval runs tag` instead.")
    elif used_label_flag:
        logging.warning("`--label` is deprecated; use `--tag` instead.")

    if not tags and not labels and not links and not removals:
        raise click.UsageError("Specify at least one of --tag, --link, or --remove.")
    set_labels = parse_label_options(labels, links, tags=tags)
    remove_keys = validate_remove_keys(removals)

    start = repo_path if repo_path is not None else Path.cwd()
    root = find_project_root(start)
    if root is None and (start / "artifacts" / "runs").is_dir():
        root = start
    if root is None:
        workspace = resolve_eval_workspace_root(None, start)
        if (workspace / "artifacts" / "runs").is_dir():
            root = workspace
    if root is None and repo_path is not None:
        root = repo_path
    if root is None:
        raise CommandError(
            "not_found", "Not inside an agents-cli project (pass -C/--directory PATH)."
        )

    target = find_local_run_file(root, run_id)
    updated = update_run_labels_file(
        target,
        set_labels=set_labels,
        remove_keys=remove_keys,
        root=root,
    )

    if output_mode() is OutputMode.JSON:
        emit_result(
            {
                "schema": EVAL_RUN_LABELS_SCHEMA,
                "run_id": run_id,
                "labels": updated,
            }
        )
        return

    console = Console()
    console.print(f"Run: {run_id}", markup=False)
    if not updated:
        console.print("  (no labels)", markup=False)
    else:
        for key, value in updated.items():
            console.print(f"  {key}={value}", markup=False)


_RUNS_TAG_SHORT_HELP = (
    "Attach, update, or remove tags and hyperlinks on a local evaluation run."
)

runs_group.add_lazy_command(
    "list",
    "google.agents.cli.eval.cmd_runs:cmd_runs_list",
    "List normalized evaluation run bundles.",
)
runs_group.add_lazy_command(
    "summary",
    "google.agents.cli.eval.cmd_runs:cmd_runs_summary",
    "List eval runs for several agents at once.",
)
runs_group.add_lazy_command(
    "show",
    "google.agents.cli.eval.cmd_runs:cmd_runs_show",
    "Show a single evaluation run bundle and its case results.",
)
runs_group.add_lazy_command(
    "trajectory",
    "google.agents.cli.eval.cmd_runs:cmd_runs_trajectory",
    "Show one case's trajectory from an evaluation run.",
)
runs_group.add_lazy_command(
    "tag",
    "google.agents.cli.eval.cmd_runs:cmd_runs_tag",
    _RUNS_TAG_SHORT_HELP,
)
runs_group.add_lazy_command(
    "label",
    "google.agents.cli.eval.cmd_runs:cmd_runs_tag",
    _RUNS_TAG_SHORT_HELP,
    hidden=True,
)
