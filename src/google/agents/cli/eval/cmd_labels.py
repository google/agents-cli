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

"""`agents-cli eval labels` command group."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import LazyGroup, directory_option_with_legacy_path
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._output import Console

_COMMENT_PREVIEW_LIMIT = 200


def _truncate(text: str, limit: int = _COMMENT_PREVIEW_LIMIT) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 3)] + "..."


def _origin_badge(sources: Sequence[str]) -> str | None:
    has_local = any(s.startswith("local:") for s in sources)
    has_remote = any(not s.startswith("local:") for s in sources)
    if has_local and has_remote:
        return "[local+remote]"
    if has_local:
        return "[local]"
    if has_remote:
        return "[remote]"
    return None


def _print_labels_list(doc: dict[str, Any], *, include_superseded: bool) -> None:
    console = Console()
    labels = doc["labels"]
    label_sources = doc.get("label_sources") or {}
    superseded_ids = set(doc["superseded_ids"])
    run_id = doc["run_id"]
    if not labels:
        console.print(f"No trajectory labels found for {run_id}.", markup=False)
    else:
        console.print(
            f"Trajectory labels for {run_id} "
            f"({doc['active_count']} active, {doc['total_count']} total):",
            markup=False,
        )
        for label in labels:
            aid = label["annotation_id"]
            traj = label["trajectory_id"]
            producer = label["producer"]
            ptype = producer["type"]
            pid = producer["identifier"]
            bits = [f"  {aid}", traj, f"key={label['key']}", f"{ptype}:{pid}"]
            if "verdict" in label:
                bits.append(f"verdict={label['verdict']}")
            if "score" in label:
                bits.append(f"score={label['score']}")
            if "step_number" in label:
                step = str(label["step_number"])
                if "step_number_end" in label:
                    step = f"{step}..{label['step_number_end']}"
                bits.append(f"step={step}")
            if "action_id" in label:
                bits.append(f"action={label['action_id']}")
            origin = _origin_badge(label_sources.get(aid) or ())
            if origin:
                bits.append(origin)
            if include_superseded and aid in superseded_ids:
                bits.append("[SUPERSEDED]")
            console.print("  ".join(bits), markup=False)
            comment = label.get("comment")
            if isinstance(comment, str) and comment.strip():
                console.print(f"    {_truncate(comment)}", markup=False)
    for note in doc.get("notes") or ():
        console.print(f"Note: {note}", markup=False)


@click.group("labels", cls=LazyGroup)
def labels_group() -> None:
    """Inspect human and external trajectory labels."""


@click.command("list")
@json_output
@click.argument("run_ref", metavar="RUN")
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@click.option("--agent", default=None, help="Agent name to inspect.")
@click.option(
    "--case",
    "case_id",
    default=None,
    help="Filter labels to a specific case ID.",
)
@click.option(
    "--trial",
    "trial_index",
    type=int,
    default=None,
    help="Filter labels to a specific 0-based trial index.",
)
@click.option(
    "--include-superseded",
    is_flag=True,
    default=False,
    help="Include labels superseded by later revisions.",
)
@click.option(
    "--project",
    default=None,
    help="GCP billing/quota project for GCS reads.",
)
@click.option(
    "--catalog-project",
    "catalog_project",
    default=None,
    help="Catalog home project hosting gs://<home>-agents-cli.",
)
def cmd_labels_list(
    run_ref: str,
    *,
    repo_path: Path | None,
    agent: str | None,
    case_id: str | None,
    trial_index: int | None,
    include_superseded: bool,
    project: str | None,
    catalog_project: str | None,
) -> None:
    """List merged local and GCS trajectory labels for a run."""
    from google.agents.cli.eval._annotations import (
        list_run_labels,
        resolve_run_for_list,
    )

    discovery_notes: list[str] = []
    run_id, repo_root, eff_agent, cfg, run_traj_ids = resolve_run_for_list(
        run_ref,
        repo_path=repo_path,
        agent=agent,
        notes=discovery_notes,
    )
    doc = list_run_labels(
        run_id,
        repo_root=repo_root,
        agent_name=eff_agent,
        config=cfg,
        case_id=case_id,
        trial_index=trial_index,
        include_superseded=include_superseded,
        project=project,
        catalog_project=catalog_project,
        run_trajectory_ids=run_traj_ids,
        initial_notes=discovery_notes,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return
    _print_labels_list(doc, include_superseded=include_superseded)


labels_group.add_lazy_command(
    "list",
    "google.agents.cli.eval.cmd_labels:cmd_labels_list",
    "List merged local and GCS trajectory labels for a run.",
)
