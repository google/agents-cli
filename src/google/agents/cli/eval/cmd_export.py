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

"""agents-cli eval export command — publish pending local Run Bundles to the catalog bucket."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._output import Console
from google.agents.cli._project import (
    ProjectConfig,
    find_project_root,
    read_project_config,
)
from google.agents.cli.eval import (
    _annotations,
    _datasets,
    _local_grader,
    _paths,
    _publish,
)
from google.agents.cli.hub import records as hub_records

EVAL_EXPORT_SCHEMA = "eval-export/v1"


def _infer_label_agent_name(
    runs_root: Path, *, fallback_agent: str | None
) -> tuple[str | None, list[str]]:
    """Resolve the agent name for pending human labels in `workspace_root`.

    Returns `(agent_name, ambiguous_agents)`. Uses manifest `project_name` when
    present; otherwise, in unmanifested checkouts, infers the unambiguous
    `agent.name` recorded in local Run Bundles so pending labels mirror under
    the same `evals/<agent>/` prefix as `eval annotate` and `publish_run_bundle`.
    When multiple distinct bundle agents exist without a manifest, returns
    `(None, sorted_agents)` so the caller skips mirroring with a diagnostic note
    instead of silently uploading under `workspace_root.name`.
    """
    if fallback_agent:
        return fallback_agent, []
    if runs_root.is_symlink() or not runs_root.is_dir():
        return None, []
    discovered: set[str] = set()
    try:
        entries = sorted(runs_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return None, []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            name = _publish.read_bundle_agent_name(entry, fallback=None)
        except (click.ClickException, OSError):
            continue
        discovered.add(name)
    if len(discovered) > 1:
        return None, sorted(discovered)
    return (next(iter(discovered)) if len(discovered) == 1 else None), []


@click.command("export")
@json_output
@click.option(
    "--pending",
    "pending_only",
    is_flag=True,
    default=False,
    help="Publish every local Run Bundle under artifacts/runs/ with no GCS export receipt.",
)
@directory_option(help="Agent project directory.")
@click.option(
    "--catalog-project",
    "catalog_project",
    default=None,
    help=(
        "Catalog home project ID (overrides AGENTS_CLI_CATALOG_PROJECT and "
        "manifest create_params.home_project)."
    ),
)
def cmd_export(
    *,
    pending_only: bool = False,
    directory: Path | None = None,
    catalog_project: str | None = None,
) -> None:
    """Publish pending local Run Bundles to the home catalog bucket.

    \b
    Example:
      agents-cli eval export --pending
      agents-cli eval export --pending -C ./my-agent --catalog-project my-home-proj
    """
    if not pending_only:
        raise click.UsageError("Pass --pending to publish pending local Run Bundles.")

    structured = output_mode() is not OutputMode.HUMAN
    console = None if structured else Console()

    project_root = (
        find_project_root(directory) if directory is not None else find_project_root()
    )
    workspace_root = _datasets.resolve_eval_workspace_root(
        project_root,
        directory.resolve() if directory is not None else Path.cwd(),
    )
    cfg: ProjectConfig | None = None
    if project_root is not None:
        cfg = read_project_config(str(project_root))

    home = _publish.resolve_eval_home(catalog_project=catalog_project, config=cfg)
    if home is None:
        raise click.ClickException(
            "No catalog home project configured. Pass --catalog-project, set "
            f"{hub_records.HOME_PROJECT_VAR}, or set create_params.home_project "
            "in agents-cli-manifest.yaml."
        )

    runs_root = workspace_root / _paths.ARTIFACTS_DIR / _local_grader.RUNS_SUBDIR
    pending = _publish.find_pending_bundles(runs_root)
    notes: list[str] = list(pending.notes)
    if console is not None:
        for note in pending.notes:
            console.print(f"Note: {note}", markup=False)

    store: hub_records.CatalogStore | None = None
    published: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    fallback_agent = cfg.project_name if cfg and cfg.project_name else None

    if pending.bundles:
        store = hub_records.open_store()
        for bundle_dir in pending.bundles:
            try:
                agent = _publish.read_bundle_agent_name(
                    bundle_dir, fallback=fallback_agent
                )
                res = _publish.publish_run_bundle(
                    bundle_dir,
                    agent=agent,
                    home=home,
                    store=store,
                    repo_dir=workspace_root,
                )
            except Exception as exc:
                msg = exc.message if isinstance(exc, click.ClickException) else str(exc)
                failed.append(
                    {
                        "run_id": bundle_dir.name,
                        "bundle_dir": str(bundle_dir),
                        "error": msg,
                    }
                )
                if not structured:
                    warning = _publish.format_publish_warning(exc, home=home)
                    click.echo(f"Warning: {bundle_dir.name}: {warning}", err=True)
                continue

            published.append(
                {
                    "run_id": res.run_id,
                    "agent": res.agent,
                    "uri": res.uri,
                    "skipped": list(res.skipped),
                    "unpushed_commit": res.unpushed_commit,
                }
            )
            notes.extend(res.notes)
            if console is not None:
                console.print(
                    f"Published {res.run_id} to {res.uri} "
                    f"(readable by members with read access to gs://{res.bucket}).",
                    markup=False,
                )
                if res.unpushed_commit:
                    console.print(
                        f"[yellow]Note:[/yellow] commit {res.unpushed_commit} isn't "
                        "pushed; colleagues can't open the code until you push"
                    )
                for note in res.notes:
                    console.print(f"Note: {note}", markup=False)

    label_agent, ambiguous_agents = _infer_label_agent_name(
        runs_root, fallback_agent=fallback_agent
    )
    if ambiguous_agents:
        labels_synced: list[dict[str, Any]] = []
        labels_failed: list[dict[str, Any]] = []
        label_notes: list[str] = []
        from google.agents.cli.eval import _annotations_gcs
        from google.agents.cli.hub.local_store import is_team_host

        if not is_team_host():
            try:
                human_labels_dir = _annotations_gcs._walk_no_symlink_dir(
                    workspace_root,
                    (
                        _paths.ARTIFACTS_DIR,
                        _paths.LABELS_SUBDIR,
                        _paths.HUMAN_LABELS_SUBDIR,
                    ),
                )
            except click.ClickException as exc:
                label_notes.append(f"Skipped local human labels: {exc.message}")
                human_labels_dir = None
            has_local_labels = False
            if human_labels_dir is not None:
                try:
                    has_local_labels = any(
                        p.name.endswith(".jsonl")
                        for p in human_labels_dir.iterdir()
                        if not p.is_symlink() and p.is_file()
                    )
                except OSError:
                    has_local_labels = False
            if has_local_labels:
                label_notes.append(
                    "Skipped mirroring local human labels: workspace has Run Bundles "
                    f"for multiple agents ({', '.join(ambiguous_agents)}) and no "
                    "agents-cli-manifest.yaml."
                )
    else:
        labels_synced, labels_failed, label_notes = (
            _annotations.sync_pending_human_label_files(
                repo_root=workspace_root,
                agent_name=label_agent,
                config=cfg,
                catalog_project=home,
                store=store,
            )
        )
    notes.extend(label_notes)
    if console is not None:
        for note in label_notes:
            console.print(f"Note: {note}", markup=False)
        for item in labels_synced:
            console.print(
                f"Synced {item['file']} (+{item['appended_count']} label(s)) "
                f"to {item['uri']}.",
                markup=False,
            )
    if not structured:
        for item in labels_failed:
            click.echo(f"Warning: {item['file']}: {item['error']}", err=True)

    if structured:
        emit_result(
            {
                "schema": EVAL_EXPORT_SCHEMA,
                "home_project": home,
                "published": published,
                "failed": failed,
                "labels_synced": labels_synced,
                "labels_failed": labels_failed,
                "notes": notes,
            }
        )
    elif (
        console is not None
        and not published
        and not failed
        and not labels_synced
        and not labels_failed
    ):
        console.print("No pending Run Bundles or human labels to publish.", markup=False)

    if failed or labels_failed:
        raise click.exceptions.Exit(1)
