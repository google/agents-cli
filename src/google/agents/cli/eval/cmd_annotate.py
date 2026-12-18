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

"""`agents-cli eval annotate` command."""

from __future__ import annotations

import math
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option_with_legacy_path
from google.agents.cli._json_output import (
    CommandError,
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._output import Console
from google.agents.cli.eval._annotations import (
    VALID_ROLES,
    VALID_VERDICTS,
    RunContext,
    append_human_label,
    extract_trial_preview,
    load_local_run_context,
    resolve_label_key,
    resolve_reviewer,
    validate_reason,
    validate_tags,
)

_VERDICT_SHORTCUTS: dict[str, str] = {
    "p": "POSITIVE",
    "positive": "POSITIVE",
    "n": "NEGATIVE",
    "negative": "NEGATIVE",
    "i": "INFORMATIONAL",
    "informational": "INFORMATIONAL",
    "r": "NEEDS_REVIEW",
    "needs_review": "NEEDS_REVIEW",
    "needs-review": "NEEDS_REVIEW",
}

_PREVIEW_LIMIT = 400


def _truncate(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return f"{clean[: limit - 3]}..."


def _format_label_line(doc: dict[str, Any]) -> str:
    label = doc["label"]
    parts = [
        f"Appended label {label['annotation_id']} -> {doc['labels_file']}",
        f"({label['trajectory_id']}, key={label['key']}",
    ]
    if "verdict" in label:
        parts[-1] += f", verdict={label['verdict']}"
    if "score" in label:
        parts[-1] += f", score={label['score']}"
    if "step_number" in label:
        step = str(label["step_number"])
        if "step_number_end" in label:
            step = f"{step}..{label['step_number_end']}"
        parts[-1] += f", step={step}"
    if "action_id" in label:
        parts[-1] += f", action={label['action_id']}"
    parts[-1] += ")."
    synced_uri = doc.get("synced_uri")
    if isinstance(synced_uri, str) and synced_uri:
        parts.append(f"Mirrored to {synced_uri}.")
    return " ".join(parts)


def _prompt_line(prompt_text: str) -> str | None:
    """Print `prompt_text` and read one line from stdin; return `None` on EOF/Ctrl-C."""
    click.echo(f"{prompt_text}: ", nl=False)
    try:
        line = sys.stdin.readline()
    except KeyboardInterrupt:
        click.echo("")
        return None
    if line == "":
        return None
    return line.rstrip("\r\n")


def _print_interactive_summary(
    console: Console, appended: int, labels_file: str | None
) -> None:
    if appended:
        console.print(
            f"\nAppended {appended} label(s) to {labels_file}.",
            markup=False,
        )
    else:
        console.print("\nNo labels appended.", markup=False)


def _run_interactive_loop(
    ctx: RunContext,
    *,
    metric: str | None,
    key: str | None,
    tags: Sequence[str],
    reviewer: str | None,
    role: str,
    blind: bool,
    project: str | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
) -> None:
    """Step through trials in `ctx` interactively, hiding judge scores when `blind`."""
    # Validate shared options upfront before prompting.
    resolve_label_key(metric=metric, key=key)
    validate_tags(tags)
    resolve_reviewer(reviewer=reviewer, repo_root=ctx.repo_root)
    console = Console()
    total = len(ctx.trials)
    appended = 0
    labels_file: str | None = None
    first_prompt = True
    warn_once_keys: set[str] = set()
    ensured_buckets: dict[str, str] = {}

    for idx, trial in enumerate(ctx.trials, 1):
        preview = extract_trial_preview(ctx, trial)
        console.print(
            f"\n[{idx}/{total}] case={trial.case_id}  trial={trial.trial_index}  "
            f"status={trial.status}  ({trial.trajectory_id})",
            markup=False,
        )
        if preview.prompt:
            console.print(f"  Prompt:   {_truncate(preview.prompt)}", markup=False)
        if preview.tool_calls:
            console.print(
                f"  Tools:    {', '.join(preview.tool_calls[:8])}", markup=False
            )
        if preview.response:
            console.print(f"  Response: {_truncate(preview.response)}", markup=False)
        if blind:
            console.print("  [blind mode: automated scores hidden]", markup=False)
        elif preview.automated_scores:
            for sc in preview.automated_scores:
                s_key = sc.get("key", "metric")
                s_val = sc.get("score")
                s_verdict = sc.get("verdict")
                s_comment = sc.get("comment")
                bits = [f"  Score {s_key}:"]
                if s_val is not None:
                    bits.append(str(s_val))
                if s_verdict:
                    bits.append(f"({s_verdict})")
                if isinstance(s_comment, str) and s_comment.strip():
                    bits.append(f"- {_truncate(s_comment, 160)}")
                console.print(" ".join(bits), markup=False)

        while True:
            raw_choice = _prompt_line(
                "Verdict [p=POSITIVE, n=NEGATIVE, i=INFORMATIONAL, r=NEEDS_REVIEW, s=skip, q=quit]"
            )
            if raw_choice is None:
                if first_prompt and not sys.stdin.isatty():
                    raise CommandError(
                        "bad_param",
                        "--case is required in non-interactive mode.",
                    )
                _print_interactive_summary(console, appended, labels_file)
                return
            first_prompt = False
            choice = raw_choice.strip().lower()
            if choice in ("q", "quit"):
                _print_interactive_summary(console, appended, labels_file)
                return
            if choice in ("s", "skip", ""):
                break
            verdict = _VERDICT_SHORTCUTS.get(choice)
            if verdict is None:
                console.print("Enter p, n, i, r, s (skip), or q (quit).", markup=False)
                continue

            parsed_score: float | None = None
            while True:
                raw_score_line = _prompt_line("Score (optional number, Enter to skip)")
                if raw_score_line is None:
                    _print_interactive_summary(console, appended, labels_file)
                    return
                raw_score = raw_score_line.strip()
                if not raw_score:
                    break
                try:
                    val = float(raw_score)
                    if not math.isfinite(val):
                        raise ValueError("not finite")
                except ValueError:
                    console.print("Score must be a finite number.", markup=False)
                    continue
                parsed_score = val
                break

            reason_val: str | None = None
            while True:
                raw_reason_line = _prompt_line("Reason (optional, Enter to skip)")
                if raw_reason_line is None:
                    _print_interactive_summary(console, appended, labels_file)
                    return
                if not raw_reason_line.strip():
                    break
                try:
                    reason_val = validate_reason(raw_reason_line)
                except CommandError as exc:
                    console.print(exc.message, markup=False)
                    continue
                break

            doc = append_human_label(
                ctx,
                case_id=trial.case_id,
                trial_index=trial.trial_index,
                metric=metric,
                key=key,
                score=parsed_score,
                verdict=verdict,
                reason=reason_val,
                tags=tags,
                reviewer=reviewer,
                role=role,
                blind=blind,
                project=project,
                catalog_project=catalog_project,
                no_publish=no_publish,
                warn_once_keys=warn_once_keys,
                ensured_buckets=ensured_buckets,
            )
            appended += 1
            labels_file = doc["labels_file"]
            console.print(f"  {_format_label_line(doc)}", markup=False)
            break

    _print_interactive_summary(console, appended, labels_file)


@click.command("annotate")
@json_output
@click.argument("run_ref", metavar="RUN")
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@click.option("--agent", default=None, help="Agent name to locate locally.")
@click.option(
    "--case",
    "case_id",
    default=None,
    help="Case ID in RUN to label. Omit for interactive review on a TTY.",
)
@click.option(
    "--trial",
    "trial_index",
    type=int,
    default=None,
    help="0-based trial index when a case has multiple trials.",
)
@click.option(
    "--metric",
    default=None,
    help="Metric name being calibrated (writes key `metric/<name>`).",
)
@click.option(
    "--key",
    default=None,
    help="Explicit annotation key (`metric/...`, `label/...`, or `expected/...`).",
)
@click.option(
    "--score",
    type=float,
    default=None,
    help="Optional numeric human score.",
)
@click.option(
    "--verdict",
    type=click.Choice(VALID_VERDICTS, case_sensitive=False),
    default=None,
    help="Human verdict (`POSITIVE`, `NEGATIVE`, `INFORMATIONAL`, `NEEDS_REVIEW`).",
)
@click.option(
    "--reason",
    default=None,
    help="Free-text rationale or reviewer note.",
)
@click.option(
    "--tag",
    "tags",
    multiple=True,
    help="Optional label tag. Repeat to attach multiple tags.",
)
@click.option(
    "--step",
    "step_number",
    type=int,
    default=None,
    help="Optional 1-based ATIF step number to anchor this label.",
)
@click.option(
    "--step-end",
    "step_number_end",
    type=int,
    default=None,
    help="Optional inclusive 1-based end ATIF step number for a multi-step range.",
)
@click.option(
    "--action",
    "action_id",
    default=None,
    help="Optional ATIF tool call / action ID to anchor this label.",
)
@click.option(
    "--child-trajectory",
    "child_trajectory_id",
    default=None,
    help="Optional child trajectory ID inside a multi-trajectory ATIF v2.0 `.atif.jsonl` (or legacy `.atif-b.json`) bundle.",
)
@click.option(
    "--supersedes",
    default=None,
    help="Prior human `annotation_id` revised by this append-only label.",
)
@click.option(
    "--reviewer",
    default=None,
    help="Reviewer email or identifier (defaults to git user.email or OS user).",
)
@click.option(
    "--role",
    type=click.Choice(VALID_ROLES, case_sensitive=False),
    default="ANNOTATOR",
    show_default=True,
    help="Reviewer role (`ANNOTATOR` or `ADJUDICATOR`).",
)
@click.option(
    "--blind",
    is_flag=True,
    default=False,
    help="Hide automated judge scores during review and record `data.judge_visible: false`.",
)
@click.option(
    "--project",
    default=None,
    help="GCP project for reading remote labels when resolving --supersedes.",
)
@click.option(
    "--catalog-project",
    "catalog_project",
    default=None,
    help=(
        "Catalog home project ID for mirroring labels "
        "(overrides AGENTS_CLI_CATALOG_PROJECT and manifest home_project)."
    ),
)
@click.option(
    "--no-publish",
    "no_publish",
    is_flag=True,
    default=False,
    help="Keep appended human labels local without mirroring to the catalog bucket.",
)
def cmd_annotate(
    run_ref: str,
    *,
    repo_path: Path | None,
    agent: str | None,
    case_id: str | None,
    trial_index: int | None,
    metric: str | None,
    key: str | None,
    score: float | None,
    verdict: str | None,
    reason: str | None,
    tags: tuple[str, ...],
    step_number: int | None,
    step_number_end: int | None,
    action_id: str | None,
    child_trajectory_id: str | None,
    supersedes: str | None,
    reviewer: str | None,
    role: str,
    blind: bool,
    project: str | None,
    catalog_project: str | None,
    no_publish: bool,
) -> None:
    """Append human trajectory labels outside immutable Run Bundles."""
    ctx = load_local_run_context(
        run_ref,
        repo_path=repo_path,
        agent=agent,
    )

    if case_id is None:
        if output_mode() is OutputMode.JSON:
            raise CommandError("bad_param", "--case is required when using --json.")
        trial_only_flags = [
            name
            for name, val in (
                ("--trial", trial_index),
                ("--score", score),
                ("--verdict", verdict),
                ("--reason", reason),
                ("--step", step_number),
                ("--step-end", step_number_end),
                ("--action", action_id),
                ("--child-trajectory", child_trajectory_id),
                ("--supersedes", supersedes),
            )
            if val is not None
        ]
        if trial_only_flags:
            joined = ", ".join(trial_only_flags)
            raise CommandError(
                "bad_param",
                f"{joined} require --case to target a specific trial.",
            )
        _run_interactive_loop(
            ctx,
            metric=metric,
            key=key,
            tags=tags,
            reviewer=reviewer,
            role=role,
            blind=blind,
            project=project,
            catalog_project=catalog_project,
            no_publish=no_publish,
        )
        return

    doc = append_human_label(
        ctx,
        case_id=case_id,
        trial_index=trial_index,
        metric=metric,
        key=key,
        score=score,
        verdict=verdict,
        reason=reason,
        tags=tags,
        step_number=step_number,
        step_number_end=step_number_end,
        action_id=action_id,
        child_trajectory_id=child_trajectory_id,
        supersedes=supersedes,
        reviewer=reviewer,
        role=role,
        blind=blind,
        project=project,
        catalog_project=catalog_project,
        no_publish=no_publish,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    console.print(_format_label_line(doc), markup=False)
