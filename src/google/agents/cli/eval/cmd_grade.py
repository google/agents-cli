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

"""agents-cli eval grade command — score traces with metrics."""

from __future__ import annotations

import datetime
import glob
import json
import logging
import os
from pathlib import Path

import click

import google.agents.cli._gcp_project as _gcp_project
import google.agents.cli._project as _project
from google.agents.cli import _sdk_compat
from google.agents.cli._agent_platform import AgentPlatformClient
from google.agents.cli._agent_platform_types import types
from google.agents.cli._auto_start import eval_run_link
from google.agents.cli._click import directory_option
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._output import Console
from google.agents.cli.eval import (
    _config,
    _datasets,
    _grade_verdict,
    _local_grader,
    _paths,
    _publish,
)
from google.agents.cli.eval._dataset_catalog import (
    ResolvedDataset,
    resolve_dataset_file,
)
from google.agents.cli.eval.eval_utils import (
    NOT_APPLICABLE_EXPLANATION,
    PreparedMetrics,
    is_no_applicable_rubric_error,
    load_eval_dotenv,
    normalize_not_applicable_results,
    prepare_eval_metrics_full,
    print_results_table,
    resolve_eval_region,
    rewrite_evaluation_artifacts,
    save_evaluation_artifacts,
)

# The SDK paces every metric computation through one limiter sized for the eval
# service, including local metrics that never call it. This rate replaces it:
# enough to keep a judge that reuses its client busy, low enough that one
# building a client per case still completes.
DEFAULT_QPS = 15.0

_GENAI_MODELS_LOGGER = "google_genai.models"
_GENAI_AFC_ADVICE_PREFIX = "Direct use of automatic function calling"


def _validate_fail_under(
    ctx: click.Context, param: click.Parameter, value: tuple[str, ...]
) -> tuple[str, ...]:
    _grade_verdict.parse_fail_under_options(value)
    return value


# Reused by `eval run`, which forwards the flag.
fail_under_option = click.option(
    "--fail-under",
    "fail_under",
    multiple=True,
    metavar="METRIC=SCORE",
    callback=_validate_fail_under,
    help=(
        "Fail (exit 1) when a metric's aggregate mean falls below SCORE. "
        "Pass METRIC=SCORE (repeatable), e.g. 'final_response_quality=0.8'."
    ),
)

# Reused by `eval run`, which forwards the flag.
qps_option = click.option(
    "--qps",
    type=click.FloatRange(min=0, min_open=True),
    default=DEFAULT_QPS,
    show_default=True,
    help=(
        "Requests started per second to each grading backend: judge model calls "
        "and Vertex eval requests. Raise it when your quota allows; lower it when "
        "the judge model or the eval service rate-limits you."
    ),
)


def _load_traces_eval_cases(traces_path: str) -> tuple[list, int]:
    """Load and merge evaluation cases from one or more populated trace JSON files."""
    if os.path.isfile(traces_path):
        json_files = [traces_path]
    else:
        json_files = glob.glob(os.path.join(traces_path, "*.json"))

    if not json_files:
        raise click.ClickException(f"No JSON trace files found at: {traces_path}")

    all_eval_cases = []
    for filepath in json_files:
        try:
            with open(filepath, encoding="utf-8") as f:
                dataset_part = types.EvaluationDataset.model_validate_json(f.read())
                if dataset_part.eval_cases:
                    all_eval_cases.extend(dataset_part.eval_cases)
        except Exception as e:
            raise click.ClickException(f"Failed to parse trace file {filepath}.") from e

    if not all_eval_cases:
        raise click.ClickException("No eval_cases found in the provided trace files.")

    return all_eval_cases, len(json_files)


def _warn_on_dropped_cases(result: types.EvaluationResult) -> None:
    """Name the cases that errored, which the mean and the exit status hide."""
    errored = {
        m.metric_name: m.num_cases_error
        for m in result.summary_metrics or []
        if m.num_cases_error
    }
    if not errored:
        return
    logging.warning(
        "Scores average only the cases that graded, excluding: %s. The saved "
        "results carry each error; if they are rate limits, lower --qps.",
        ", ".join(f"{name} ({count})" for name, count in errored.items()),
    )


_print_results_table = print_results_table
_save_evaluation_artifacts = save_evaluation_artifacts


def _drop_content_less_events(eval_cases: list) -> int:
    """Remove events carrying no content, returning how many were dropped.

    The eval service requires ``content`` on every event and fails the whole
    case with ``400 ... Required field is not set`` otherwise. Inference keeps
    actions-only events (a state delta and nothing else), which any ADK agent
    whose callbacks write state emits on every turn, so they are dropped here
    rather than at generate time: the trace on disk stays faithful.
    """
    dropped = 0
    for case in eval_cases:
        for turn in (case.agent_data.turns if case.agent_data else None) or []:
            events = turn.events or []
            kept = [event for event in events if event.content]
            dropped += len(events) - len(kept)
            turn.events = kept
    return dropped


def _called_from_eval_run() -> bool:
    ctx = click.get_current_context(silent=True)
    return ctx is not None and ctx.info_name == "run"


@click.command("grade")
@json_output
@click.argument("run_ref", required=False, default=None)
@directory_option(
    help="Agent project directory used to locate Run Bundles under artifacts/runs/.",
)
@click.option(
    "--traces",
    "traces_path",
    type=click.Path(file_okay=True, dir_okay=True),
    help=(
        "File or directory of legacy populated traces JSON (for example, "
        "output of `eval generate --format legacy`)."
    ),
)
@click.option(
    "-o",
    "--output",
    "output_path",
    type=click.Path(file_okay=False, dir_okay=True),
    help=(
        "Output directory: new Run Bundle path or run ID in Run Bundle mode "
        "(alias for --output-run), or results directory in legacy --traces mode."
    ),
)
@click.option(
    "--output-run",
    "output_run",
    type=click.Path(file_okay=False, dir_okay=True, path_type=Path),
    default=None,
    help=(
        "Write graded Run Bundle to a new self-contained directory (alias for "
        "-o/--output in Run Bundle mode; default grades in place when ungraded)."
    ),
)
@click.option(
    "--metrics",
    "metrics_str",
    help=(
        "Comma-separated list of metrics to evaluate "
        "(e.g., 'tool_trajectory,rouge_1' or 'final_response_quality,grounding')."
    ),
)
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(dir_okay=False),
    help="Path to a JSON or YAML file containing metrics to run and custom metrics configuration.",
)
@fail_under_option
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
@qps_option
@click.option(
    "--dataset",
    "dataset_path",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help=(
        "Optional path to the source eval dataset file, used to record dataset "
        "identity and version in legacy grade results."
    ),
)
@click.option(
    "--no-publish",
    "no_publish",
    is_flag=True,
    default=False,
    help="Keep the graded Run Bundle local; mark it skipped for `eval export --pending`.",
)
@click.option(
    "--no-fail-exit",
    "no_fail_exit",
    is_flag=True,
    default=False,
    hidden=True,
    help=(
        "Exit 0 when Run Bundle grading completes with a FAIL or INCONCLUSIVE "
        "verdict (used by the local hub so process failure stays distinct from "
        "eval verdict)."
    ),
)
def cmd_grade(
    *,
    run_ref: str | None = None,
    directory: Path | None = None,
    traces_path: str | None = None,
    dataset_path: str | None = None,
    output_path: str | None = None,
    output_run: Path | None = None,
    metrics_str: str | None = None,
    config_path: str | None = None,
    fail_under: tuple[str, ...] | float | None = (),
    project: str | None = None,
    region: str | None = None,
    qps: float = DEFAULT_QPS,
    no_publish: bool = False,
    no_fail_exit: bool = False,
    prepared_metrics: PreparedMetrics | None = None,
) -> None:
    """Score populated agent traces against one or more metrics.

    Exit codes: 0 when all declared pass criteria pass or when a healthy run
    declares no pass criteria (metric thresholds, pass-count rules, or
    --fail-under); 1 when any declared pass criterion fails or all trials crash
    (state FAILED); 2 on judge/inconclusive or usage errors.
    """
    console = Console()
    if output_path is not None and output_run is not None:
        raise click.UsageError("Pass either --output (-o) or --output-run, not both.")
    # The option callback already rejected malformed values, before `eval run`
    # spends an inference step on them.
    parsed_fail_under = _grade_verdict.parse_fail_under_options(fail_under)
    as_json = output_mode() is OutputMode.JSON and not _called_from_eval_run()
    search_start = directory or Path.cwd()
    project_root = (
        _project.find_project_root(directory)
        if directory is not None
        else _project.find_project_root()
    )
    workspace_hint = _datasets.resolve_eval_workspace_root(project_root, search_start)

    bundle_dir: Path | None = None
    auto_selected_bundle = False
    if run_ref is not None:
        if traces_path is not None:
            raise click.UsageError(
                "Pass either a Run Bundle argument or --traces, not both."
            )
        bundle_dir = _local_grader.resolve_run_bundle_dir(
            run_ref, project_root=project_root or directory, cwd=search_start
        )
        if (
            bundle_dir is None
            and directory is not None
            and ("/" in run_ref or "\\" in run_ref)
        ):
            caller_candidate = Path.cwd() / run_ref
            if caller_candidate.exists():
                bundle_dir = _local_grader.resolve_run_bundle_dir(
                    str(caller_candidate), project_root=project_root
                )
        if bundle_dir is None and workspace_hint != search_start.resolve():
            bundle_dir = _local_grader.resolve_run_bundle_dir(
                run_ref, project_root=project_root, cwd=workspace_hint
            )
        if bundle_dir is None:
            raise click.UsageError(f"Run Bundle not found: {run_ref}")
    elif traces_path is not None:
        candidate = Path(traces_path)
        if candidate.is_dir() and (candidate / _local_grader.RUN_FILE).is_file():
            bundle_dir = candidate.resolve()
    elif dataset_path is None:
        default_root = workspace_hint if directory is not None else project_root
        if default_root is not None:
            latest_bundle = _latest_run_bundle_dir(default_root)
            newest_trace_ts = _newest_legacy_trace_mtime(default_root)
            if latest_bundle is not None and (
                newest_trace_ts is None or latest_bundle[1] >= newest_trace_ts
            ):
                bundle_dir = latest_bundle[0]
                auto_selected_bundle = True

    if bundle_dir is not None:
        if dataset_path is not None:
            raise click.UsageError(
                "--dataset applies only to legacy --traces grading; Run Bundles "
                "already record their dataset in run.json."
            )
        if auto_selected_bundle and not as_json:
            console.print(
                f"Grading latest Run Bundle [cyan]{bundle_dir.name}[/cyan] ({bundle_dir})..."
            )
        workspace_root = _bundle_workspace_root(
            bundle_dir, directory=directory, project_root=project_root
        )
        dotenv_dir = workspace_root or directory or project_root
        if dotenv_dir is not None:
            load_eval_dotenv(dotenv_dir)
        resolved_config: Path | None = None
        if config_path:
            resolved_config = _resolve_grade_config_path(
                config_path, directory=directory, workspace_root=workspace_root
            )
            load_eval_dotenv(resolved_config.parent)
        elif workspace_root is not None:
            resolved_config = _config.discover_eval_config(
                _bundle_dataset_paths(bundle_dir),
                workspace_root,
                has_explicit_metrics=metrics_str is not None,
            )
            if resolved_config is not None:
                load_eval_dotenv(resolved_config.parent)
        metrics_map, multi_trial_config = _local_grader.load_bundle_grading_config(
            resolved_config,
            metrics_str=metrics_str,
        )
        custom_metrics = (
            _local_grader.load_bundle_custom_metrics(resolved_config)
            if resolved_config is not None
            else None
        )
        effective_output_run = (
            output_run
            if output_run is not None
            else (Path(output_path) if output_path is not None else None)
        )
        outcome = _local_grader.grade_bundle(
            bundle_dir,
            metrics=metrics_map,
            multi_trial_config=multi_trial_config,
            custom_metrics=custom_metrics or None,
            config_path=resolved_config,
            output_run=effective_output_run,
            fail_under=parsed_fail_under.bundle_value,
            project=project,
            region=region,
            qps=qps,
            progress_console=None if as_json else console,
        )
        if no_publish:
            _publish.record_not_published(outcome.bundle_dir, reason="no_publish")
        if as_json:
            emit_result(outcome.to_json())
        else:
            _local_grader.print_grade_outcome(outcome, console)
            _print_bundle_acc_link(
                outcome=outcome,
                project_root=project_root,
                directory=directory,
                console=console,
            )
        if not no_fail_exit and outcome.exit_code != _local_grader.EXIT_PASS:
            raise click.exceptions.Exit(outcome.exit_code)
        return

    if as_json:
        raise click.UsageError(
            "--json applies only when grading a Run Bundle (pass a Run Bundle "
            "path or run ID)."
        )
    if output_run is not None:
        raise click.UsageError(
            "--output-run applies only when grading a Run Bundle (pass a Run Bundle "
            "path or run ID)."
        )

    # Load the project's .env (same approach as the eval runners) so local,
    # model-calling metrics (e.g. an LLM-judge via google-genai) pick up the
    # configured backend -- GEMINI_API_KEY (AI Studio) or GOOGLE_CLOUD_* (Gemini platform).
    load_eval_dotenv(project_root or directory or Path.cwd())

    if not traces_path or not output_path or not config_path:
        if not project_root:
            raise click.ClickException(
                f"{_project.NO_MANIFEST_FOUND}\n"
                "  Run this command from your project root, or pass --traces, "
                "--output and --config."
            )
        try:
            cfg = _project.read_project_config(str(project_root))
            _project.require_agent_directory(cfg, project_root)
        except Exception as e:
            raise click.ClickException(
                "Must be in a valid agent project directory unless --traces, --output, and --config are specified."
            ) from e

        if not traces_path:
            traces_path = str(_paths.default_traces_dir(project_root))
        if not output_path:
            output_path = str(_paths.default_grade_results_dir(project_root))

    resolved_legacy_config = (
        str(
            _resolve_grade_config_path(
                config_path, directory=directory, workspace_root=project_root
            )
        )
        if config_path
        else None
    )
    prepared = prepared_metrics or prepare_grade_metrics(
        project_root=project_root,
        config_path=resolved_legacy_config,
        metrics_str=metrics_str,
        console=console,
    )
    metrics = prepared.metrics
    local_custom_count = prepared.local_custom_count
    remote_custom_count = prepared.remote_custom_count
    grading_metrics = prepared.grading_metrics

    if local_custom_count:
        console.print(
            f"[yellow]Loaded {local_custom_count} local custom metric(s). "
            "These execute in-process; user-supplied code runs with the "
            "CLI's privileges.[/yellow]"
        )
    if remote_custom_count:
        console.print(
            f"[yellow]Loaded {remote_custom_count} remote custom metric(s) "
            "(CodeExecutionMetric). These run server-side in a sandbox in "
            "Gemini platform and require a configured GCP project + region.[/yellow]"
        )

    console.print(f"Loading trace file(s) from [cyan]{traces_path}[/cyan]...")
    all_eval_cases, file_count = _load_traces_eval_cases(traces_path)
    console.print(
        f"Loaded {len(all_eval_cases)} total eval cases from {file_count} file(s)."
    )

    uses_eval_service = len(metrics) > local_custom_count

    metric_names = [m.name if hasattr(m, "name") else str(m) for m in metrics]
    console.print(
        f"Running evaluation for metrics: [cyan]{', '.join(metric_names)}[/cyan] "
        f"at {qps:g}/s (--qps to change)..."
    )

    dropped = _drop_content_less_events(all_eval_cases)
    if dropped:
        logging.debug(
            "Dropped %d event(s) with no content; the eval service rejects them.",
            dropped,
        )

    merged_dataset = types.EvaluationDataset(eval_cases=all_eval_cases)

    # Resolve dataset identity before the paid evaluation call so a loader error never loses results.
    try:
        ds_identity = _resolve_grade_dataset_identity(
            dataset_path, directory=directory, project_root=project_root
        )
    except Exception as exc:
        logging.warning(
            "Could not resolve dataset identity from %s: %s", dataset_path, exc
        )
        ds_identity = None

    try:
        if uses_eval_service:
            resolved_project = _gcp_project.resolve_gcp_project(project, required=True)
            resolved_region = resolve_eval_region(region)
            client = AgentPlatformClient(
                project=resolved_project, location=resolved_region
            )
        else:
            client = AgentPlatformClient(project=None, location=None)
        # The eval SDK's own model calls trigger google-genai's AFC advice,
        # which users can't act on. Other google-genai records still show.
        logging.getLogger(_GENAI_MODELS_LOGGER).addFilter(_drop_genai_afc_advice)
        _sdk_compat.install_eval_not_applicable_guard(
            client,
            is_not_applicable=is_no_applicable_rubric_error,
            explanation=NOT_APPLICABLE_EXPLANATION,
        )
        result = client.evals.evaluate(
            dataset=merged_dataset,
            metrics=metrics,
            config={"evaluation_service_qps": qps},
        )
        result = normalize_not_applicable_results(result)

        # Saved before judging, so a failure from here on can't lose results
        # that were already paid for.
        saved_path = _save_evaluation_artifacts(
            result,
            output_path,
            console,
            grading_metrics=grading_metrics,
            dataset_id=ds_identity.dataset_id if ds_identity else None,
            dataset_name=ds_identity.display_name if ds_identity else None,
            dataset_version=ds_identity.dataset_version if ds_identity else None,
        )
        verdict = _grade_verdict.judge(
            result,
            prepared.thresholds,
            parsed_fail_under.per_metric,
            default_threshold=parsed_fail_under.scalar,
        )
        if _grade_verdict.fill_pass_rates(result, verdict) and isinstance(
            saved_path, Path
        ):
            rewrite_evaluation_artifacts(
                result,
                saved_path,
                grading_metrics=grading_metrics,
                dataset_id=ds_identity.dataset_id if ds_identity else None,
                dataset_name=ds_identity.display_name if ds_identity else None,
                dataset_version=ds_identity.dataset_version if ds_identity else None,
            )
        _print_results_table(result, console)
        # After saving, so the warning can point at the artifacts it mentions.
        _warn_on_dropped_cases(result)
        _grade_verdict.print_verdict(verdict, str(saved_path or output_path), console)
        if not as_json:
            _print_legacy_acc_link(
                saved_path=saved_path,
                output_path=output_path,
                project_root=project_root,
                console=console,
            )

    except click.ClickException:
        raise
    except Exception as e:
        raise click.ClickException(
            f"Evaluation failed: {str(e) or type(e).__name__}"
        ) from e

    # Outside the try: Exit isn't a ClickException, so the handler above would
    # report it as "Evaluation failed."
    if not no_fail_exit and not verdict.passed:
        raise click.exceptions.Exit(1)


def _resolve_grade_config_path(
    config_path: str,
    *,
    directory: Path | None,
    workspace_root: Path | None,
) -> Path:
    """Resolve a relative ``--config`` path against ``-C`` before caller CWD."""
    cfg_candidate = Path(config_path)
    if not cfg_candidate.is_absolute() and directory is not None:
        dir_candidate = directory / cfg_candidate
        if dir_candidate.is_file():
            return dir_candidate
        if workspace_root is not None and (workspace_root / cfg_candidate).is_file():
            return workspace_root / cfg_candidate
    return cfg_candidate


def prepare_grade_metrics(
    *,
    project_root: Path | None,
    config_path: str | None,
    metrics_str: str | None,
    console: Console | None = None,
) -> PreparedMetrics:
    """Resolve the default config path and load metric definitions."""
    default_config_path = None
    if not config_path and project_root is not None:
        config_path = str(_paths.default_eval_config(project_root))
        default_config_path = config_path
    return prepare_eval_metrics_full(
        config_path=config_path,
        metrics_str=metrics_str,
        default_config_path=default_config_path,
        console=console,
    )


def _print_bundle_acc_link(
    *,
    outcome: _local_grader.GradeOutcome,
    project_root: Path | None,
    directory: Path | None,
    console: Console,
) -> None:
    """Print the ACC link when the graded Run Bundle lives in the default runs folder."""
    workspace_root = _datasets.resolve_eval_workspace_root(
        project_root,
        directory.resolve() if directory is not None else Path.cwd(),
    )
    default_runs_dir = (
        workspace_root / "artifacts" / _local_grader.RUNS_SUBDIR
    ).resolve()
    bundle_parent = outcome.bundle_dir.resolve().parent
    if bundle_parent == default_runs_dir:
        target_root = workspace_root
    elif (
        project_root is None
        and directory is None
        and bundle_parent.name == _local_grader.RUNS_SUBDIR
        and bundle_parent.parent.name == "artifacts"
    ):
        target_root = bundle_parent.parent.parent
    else:
        return
    link = eval_run_link(target_root, outcome.run_id)
    if link:
        console.print(f"[bold]View this run in ACC:[/bold] {link}")


def _print_legacy_acc_link(
    *,
    saved_path: Path | None,
    output_path: str | None,
    project_root: Path | None,
    console: Console,
) -> None:
    """Print the ACC link when a standalone legacy grade writes to the default folder."""
    if saved_path is None or output_path is None or project_root is None:
        return
    # `eval run` calls `cmd_grade.callback` and prints the link itself after tagging.
    ctx = click.get_current_context(silent=True)
    if ctx is not None and ctx.info_name == "run":
        return
    default_dir = _paths.default_grade_results_dir(project_root).resolve()
    if Path(output_path).resolve() != default_dir:
        return
    link = eval_run_link(project_root, saved_path.stem)
    if link:
        console.print(f"[bold]View this run in ACC:[/bold] {link}")


def _resolve_grade_dataset_identity(
    dataset_path: str | None,
    *,
    directory: Path | None,
    project_root: Path | None,
) -> ResolvedDataset | None:
    if not dataset_path:
        return None
    candidate = Path(dataset_path).expanduser()
    if not candidate.is_absolute() and not candidate.is_file():
        for base in (directory, project_root):
            if base is not None and (base / candidate).is_file():
                candidate = base / candidate
                break
    if not candidate.is_file():
        return None
    try:
        resolved = resolve_dataset_file(candidate)
    except (click.ClickException, OSError, ValueError):
        return None
    if not isinstance(resolved.raw, (dict, list)):
        return None
    return resolved


def _parse_run_create_timestamp(run_file: Path) -> float | None:
    """Return `create_time` (UTC epoch seconds) from `run.json`, falling back to mtime."""
    try:
        doc = json.loads(run_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    if isinstance(doc, dict):
        for key in ("create_time", "created_at", "start_time"):
            raw = doc.get(key)
            if isinstance(raw, str) and raw.strip():
                try:
                    dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=datetime.UTC)
                    return dt.timestamp()
                except ValueError:
                    continue
    try:
        return run_file.stat().st_mtime
    except OSError:
        return None


def _latest_run_bundle_dir(workspace_root: Path) -> tuple[Path, float] | None:
    """Return `(bundle_dir, create_epoch)` for the newest Run Bundle under `artifacts/runs/`."""
    runs_dir = workspace_root / _paths.ARTIFACTS_DIR / _local_grader.RUNS_SUBDIR
    if not runs_dir.is_dir():
        return None
    candidates: list[tuple[float, str, Path]] = []
    for child in runs_dir.iterdir():
        run_file = child / _local_grader.RUN_FILE
        if child.is_dir() and run_file.is_file():
            try:
                raw_doc = json.loads(run_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw_doc = None
            if isinstance(raw_doc, dict) and str(raw_doc.get("state") or "").upper() in (
                "RUNNING",
                "STOPPED",
            ):
                continue
            ts = _parse_run_create_timestamp(run_file)
            if ts is not None:
                candidates.append((ts, child.name, child))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2].resolve(), candidates[0][0]


def _newest_legacy_trace_mtime(workspace_root: Path) -> float | None:
    """Return the newest mtime across `artifacts/traces/*.json`, or None."""
    traces_dir = _paths.default_traces_dir(workspace_root)
    if not traces_dir.is_dir():
        return None
    newest: float | None = None
    for path in traces_dir.glob("*.json"):
        try:
            mt = path.stat().st_mtime
        except OSError:
            continue
        if newest is None or mt > newest:
            newest = mt
    return newest


def _bundle_dataset_paths(bundle_dir: Path) -> list[Path]:
    """Read local dataset path from `run.json`, if present, for config discovery."""
    run_file = bundle_dir / _local_grader.RUN_FILE
    try:
        doc = json.loads(run_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    dataset = doc.get("dataset") if isinstance(doc, dict) else None
    uri = dataset.get("uri") if isinstance(dataset, dict) else None
    if (
        isinstance(uri, str)
        and uri
        and not uri.startswith(("gs://", "http://", "https://"))
    ):
        candidate = Path(uri)
        if candidate.is_file():
            return [candidate]
    return []


def _bundle_workspace_root(
    bundle_dir: Path, *, directory: Path | None, project_root: Path | None
) -> Path | None:
    """Resolve the caller's project root for config discovery (never from a foreign path)."""
    if directory is not None:
        return _datasets.resolve_eval_workspace_root(project_root, directory.resolve())
    if project_root is not None:
        try:
            bundle_dir.resolve().relative_to(project_root.resolve())
            return project_root.resolve()
        except ValueError:
            pass
    cwd_root = _datasets.resolve_eval_workspace_root(None, Path.cwd())
    for candidate in (cwd_root, Path.cwd().resolve()):
        try:
            # No manifest (bare ADK folder): the caller's workspace is the root holding the bundle.
            bundle_dir.resolve().relative_to(candidate)
            return candidate
        except ValueError:
            pass
    return None


def _drop_genai_afc_advice(record: logging.LogRecord) -> bool:
    return not record.getMessage().startswith(_GENAI_AFC_ADVICE_PREFIX)
