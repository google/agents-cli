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

"""agents-cli eval run command — chain generate + grade in one step."""

from __future__ import annotations

import contextlib
import datetime
import logging
import signal
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import FrameType
from typing import Any, NoReturn

import click

from google.agents.cli._adk_client import _RUN_SSE_TIMEOUT
from google.agents.cli._auto_start import (
    eval_run_link,
    resolve_hub_url,
    team_eval_run_link,
)
from google.agents.cli._click import directory_option
from google.agents.cli._coding_agent import is_ci
from google.agents.cli._json_output import (
    CommandError,
    OutputMode,
    emit_result,
    json_output,
    output_mode,
    progress,
)
from google.agents.cli._modes import MODE_ADK, MODE_ADK_LIVE
from google.agents.cli._output import Console
from google.agents.cli._project import (
    ProjectConfig,
    find_project_root,
    read_project_config,
    require_agent_directory,
    require_project_root,
)
from google.agents.cli.eval import (
    _bundle_writer,
    _config,
    _dataset_catalog,
    _datasets,
    _evalset_loader,
    _experiments,
    _grade_verdict,
    _local_grader,
    _paths,
    _publish,
)
from google.agents.cli.eval._bundles import (
    load_local_run_bundle,
    normalize_legacy_result_file,
)
from google.agents.cli.eval._labels import (
    parse_label_options,
    update_run_labels_file,
)
from google.agents.cli.eval._run_model import NormalizedBundle
from google.agents.cli.eval.cmd_generate import (
    _DEFAULT_APP_NAME,
    _DEFAULT_LOCAL_CONCURRENCY,
    _DEFAULT_LOCAL_RETRIES,
    _DEFAULT_REMOTE_RETRIES,
    cmd_generate,
    default_concurrency,
    default_retries,
)
from google.agents.cli.eval.cmd_grade import (
    cmd_grade,
    fail_under_option,
    prepare_grade_metrics,
    qps_option,
)
from google.agents.cli.eval.eval_utils import (
    _is_sdk_computed_metric,
    load_eval_dotenv,
)
from google.agents.cli.run._local_server import ensure_server, stop_server

EVAL_RUN_SCHEMA = "eval-run/v1"
SIGINT_EXIT_CODE = 130


@click.command("run")
@json_output(events=True)
@directory_option(help="Agent project directory.")
@click.option(
    "-d",
    "--dataset",
    "datasets",
    multiple=True,
    help=(
        "Path to an ADK `*.evalset.json` or legacy JSON dataset file. Repeatable "
        "for multi-dataset sweeps (shared batch_id). Defaults to the file "
        "scaffolded by `agents-cli scaffold create`."
    ),
)
@click.option(
    "--output",
    "-o",
    "output_path",
    type=click.Path(file_okay=False, dir_okay=True),
    default=None,
    help=(
        "Output directory. For Run Bundles, root under which `<run_id>/` is "
        "written (defaults to `artifacts/runs/`). For legacy runs, grade results "
        "directory (defaults to `artifacts/grade_results/`)."
    ),
)
@click.option(
    "--metrics",
    "metrics_str",
    default=None,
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
    default=None,
    help=("Path to an ADK `test_config.json` or agents-cli YAML/JSON eval config."),
)
@click.option(
    "--case",
    "case_filters",
    multiple=True,
    metavar="ID_OR_GLOB",
    help="Select only cases whose eval ID matches ID_OR_GLOB. Repeatable.",
)
@click.option(
    "--trials",
    type=click.IntRange(min=1),
    default=None,
    help="Number of trials to run per case (overrides config multi_run_config.num_runs).",
)
@click.option(
    "--samples",
    type=click.IntRange(min=1),
    default=None,
    hidden=True,
    help="Deprecated alias of --trials.",
)
@fail_under_option
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["bundle", "legacy"], case_sensitive=False),
    default=None,
    help=(
        "Artifact format: 'bundle' (default) writes RFC-1226 Run Bundles under "
        "`artifacts/runs/<run_id>/`; 'legacy' uses `artifacts/traces/` and "
        "`artifacts/grade_results/`."
    ),
)
@click.option(
    "--project",
    default=None,
    help="GCP project ID for hosted grading. Overrides GOOGLE_CLOUD_PROJECT and ADC.",
)
@click.option(
    "--catalog-project",
    "catalog_project",
    default=None,
    help=(
        "Catalog home project ID for publishing Run Bundles (overrides "
        "AGENTS_CLI_CATALOG_PROJECT and manifest create_params.home_project)."
    ),
)
@click.option(
    "--no-publish",
    "no_publish",
    is_flag=True,
    default=False,
    help="Keep Run Bundles local; skip publishing to the catalog bucket.",
)
@click.option(
    "--print-detailed-results",
    "print_detailed_results",
    is_flag=True,
    default=False,
    help="Print per-case, per-metric, and per-turn invocation details to the console.",
)
@_config.log_level_option
@click.option(
    "--region",
    default=None,
    help=(
        "GCP region for the Eval Service in Gemini platform (grading). Inference reads "
        "GOOGLE_CLOUD_LOCATION from the agent's .env."
    ),
)
@click.option(
    "--url",
    default=None,
    help=(
        "URL of a running ADK agent to run inference against instead of "
        "booting a local server. Forwarded to `eval generate`."
    ),
)
@click.option(
    "--mode",
    type=click.Choice([MODE_ADK, MODE_ADK_LIVE], case_sensitive=False),
    default=MODE_ADK,
    show_default=True,
    help=(
        "Protocol used to evaluate the agent: 'adk' or 'adk_live'. "
        "Forwarded to `eval generate`."
    ),
)
@click.option(
    "--app-name",
    default=_DEFAULT_APP_NAME,
    help=(
        "Agent app name to use in the ADK URL path. When omitted with --url, "
        "auto-resolved from the evalset, local agent directory, or the "
        "server's /list-apps (fallback: 'app'). Forwarded to `eval generate`."
    ),
)
@click.option(
    "--concurrency",
    type=click.IntRange(min=1),
    default=None,
    help=(
        "Number of eval cases dispatched in parallel. Defaults to "
        f"{_DEFAULT_LOCAL_CONCURRENCY} for a local server or min(32, CPU cores) "
        "for a remote --url. Forwarded to `eval generate`."
    ),
)
@click.option(
    "--timeout",
    "turn_timeout",
    type=click.FloatRange(min=1.0),
    default=None,
    help=(
        f"Seconds to wait for each /run_sse event before timing out "
        f"(default: {_RUN_SSE_TIMEOUT}s). Forwarded to `eval generate`."
    ),
)
@click.option(
    "--retries",
    type=click.IntRange(min=0),
    default=None,
    help=(
        "Number of times to retry a trial in a fresh session on /run_sse read "
        f"timeout (default: {_DEFAULT_LOCAL_RETRIES} for a local server, "
        f"{_DEFAULT_REMOTE_RETRIES} for a remote --url; pass --retries 0 to disable). "
        "Forwarded to `eval generate`."
    ),
)
@click.option(
    "--header",
    "-H",
    "custom_headers",
    multiple=True,
    help=(
        "Custom HTTP header (format: 'Key: Value'). Repeatable. Forwarded to `eval generate`."
    ),
)
@click.option(
    "--tag",
    "tags",
    multiple=True,
    metavar="KEY=VALUE",
    help="Attach a custom tag to the run (format: 'KEY=VALUE'). Repeatable.",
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
    help="Attach an HTTPS hyperlink to the run (format: 'NAME=URL'). Repeatable.",
)
@click.option(
    "--experiment",
    "experiment_name",
    default=None,
    metavar="ID",
    help=(
        "Add the resulting Run Bundle to a saved experiment bookmark "
        "(creates or updates artifacts/experiments/<id>.json; does not write "
        "run.json.experiment)."
    ),
)
@click.option(
    "--retry-errors",
    "retry_errors",
    default=None,
    metavar="RUN",
    help=(
        "Retry missing, AGENT_ERROR, or JUDGE_ERROR slots of an existing Run "
        "Bundle in place (never overwrites OK trials or OK scores; refused "
        "once exported to an immutable destination)."
    ),
)
@qps_option
@click.option(
    "--no-fail-exit",
    "no_fail_exit",
    is_flag=True,
    default=False,
    hidden=True,
    help=(
        "Exit 0 when an eval run finishes and writes a Run Bundle even if "
        "metrics fail thresholds or are inconclusive (verdict is still "
        "reported in structured output)."
    ),
)
def cmd_run(
    *,
    directory: Path | None = None,
    datasets: tuple[str, ...] = (),
    output_path: str | None = None,
    metrics_str: str | None = None,
    config_path: str | None = None,
    case_filters: tuple[str, ...] = (),
    trials: int | None = None,
    samples: int | None = None,
    fail_under: tuple[str, ...] | float | None = (),
    output_format: str | None = None,
    project: str | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
    print_detailed_results: bool = False,
    log_level: str | None = None,
    region: str | None = None,
    url: str | None = None,
    mode: str = MODE_ADK,
    app_name: str = _DEFAULT_APP_NAME,
    concurrency: int | None = None,
    turn_timeout: float | None = None,
    retries: int | None = None,
    custom_headers: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
    labels: tuple[str, ...] = (),
    links: tuple[str, ...] = (),
    experiment_name: str | None = None,
    retry_errors: str | None = None,
    qps: float = 15.0,
    no_fail_exit: bool = False,
) -> None:
    """Chain `eval generate` and `eval grade` in one command.

    Thin alias for the common path: runs inference over the dataset to produce
    traces or RFC-1226 Run Bundles, then grades them and writes results.

    Exit codes: 0 when all declared pass criteria pass or when a healthy run
    declares no pass criteria (metric thresholds, pass-count rules, or
    --fail-under); 1 when any declared pass criterion fails or all trials crash
    (state FAILED); 2 on judge/inconclusive or usage errors.

    For custom intermediate locations or re-grading, use the two-step form
    (`eval generate` then `eval grade`) instead.

    \b
    Example:
      agents-cli eval run -C ./my-agent -d tests/basic.evalset.json -c tests/test_config.json --trials 3
      agents-cli eval run --dataset eval_cases.json --metrics final_response_quality
      agents-cli eval run --retry-errors run-20261126-120000-abcd
    """
    out_mode = output_mode()
    jsonl_mode = out_mode is OutputMode.EVENTS
    structured = out_mode is not OutputMode.HUMAN
    project_root: Path | None = None

    with _sigint_guard():
        try:
            _config.apply_log_level(log_level)
            parsed_fail_under = _grade_verdict.parse_fail_under_options(fail_under)
            if trials is not None and samples is not None and trials != samples:
                raise click.UsageError("Pass either --trials or --samples, not both.")
            if experiment_name is not None and (output_format or "").lower() == "legacy":
                raise click.UsageError(
                    "--experiment requires Run Bundle mode (remove --format legacy)."
                )
            effective_cli_trials = trials if trials is not None else samples

            project_root = (
                find_project_root(directory)
                if directory is not None
                else find_project_root()
            )
            if retry_errors is not None:
                final_exit_code = _retry_bundle_pipeline(
                    retry_ref=retry_errors,
                    project_root=project_root,
                    directory=directory,
                    datasets=datasets,
                    output_path=output_path,
                    metrics_str=metrics_str,
                    config_path=config_path,
                    case_filters=case_filters,
                    cli_trials=effective_cli_trials,
                    fail_under=parsed_fail_under.bundle_value,
                    output_format=output_format,
                    project=project,
                    catalog_project=catalog_project,
                    no_publish=no_publish,
                    print_detailed_results=print_detailed_results,
                    region=region,
                    url=url,
                    mode=mode,
                    app_name=app_name,
                    concurrency=concurrency,
                    turn_timeout=turn_timeout,
                    retries=retries,
                    custom_headers=custom_headers,
                    tags=tags,
                    labels=labels,
                    links=links,
                    experiment_name=experiment_name,
                    qps=qps,
                    structured=structured,
                    jsonl_mode=jsonl_mode,
                )
                if final_exit_code != _local_grader.EXIT_PASS and not no_fail_exit:
                    raise click.exceptions.Exit(final_exit_code)
                return

            if labels:
                logging.warning("`--label` is deprecated; use `--tag` instead.")
            user_labels = parse_label_options(labels, links, tags=tags)
            use_bundle = _should_use_run_bundle(output_format=output_format)
            if use_bundle and mode == MODE_ADK_LIVE and output_format is None:
                bundle_only_flags = _live_mode_bundle_only_flags(
                    cli_trials=effective_cli_trials,
                    case_filters=case_filters,
                    tags=tags,
                    labels=labels,
                    links=links,
                    experiment_name=experiment_name,
                    structured=structured,
                    jsonl_mode=jsonl_mode,
                    datasets=datasets,
                )
                if bundle_only_flags:
                    raise click.UsageError(
                        "Run Bundle mode does not support --mode adk_live yet "
                        f"(incompatible with {', '.join(bundle_only_flags)})."
                    )
                logging.info(
                    "Run Bundle mode does not support --mode adk_live yet; "
                    "running in legacy mode."
                )
                use_bundle = False

            if use_bundle:
                final_exit_code = _run_bundle_pipeline(
                    project_root=project_root,
                    directory=directory,
                    datasets=datasets,
                    output_path=output_path,
                    metrics_str=metrics_str,
                    config_path=config_path,
                    case_filters=case_filters,
                    cli_trials=effective_cli_trials,
                    fail_under=parsed_fail_under.bundle_value,
                    project=project,
                    catalog_project=catalog_project,
                    no_publish=no_publish,
                    print_detailed_results=print_detailed_results,
                    region=region,
                    url=url,
                    mode=mode,
                    app_name=app_name,
                    concurrency=concurrency,
                    turn_timeout=turn_timeout,
                    retries=retries,
                    custom_headers=custom_headers,
                    user_labels=user_labels,
                    experiment_name=experiment_name,
                    qps=qps,
                    structured=structured,
                    jsonl_mode=jsonl_mode,
                )
                if final_exit_code != _local_grader.EXIT_PASS and not no_fail_exit:
                    raise click.exceptions.Exit(final_exit_code)
                return

            if not project_root:
                project_root = require_project_root()
            console = Console() if not structured else None
            prepared_metrics = prepare_grade_metrics(
                project_root=project_root,
                config_path=config_path,
                metrics_str=metrics_str,
                console=console,
            )
            single_dataset = datasets[0] if datasets else None
            resolved_dataset = _paths.resolve_input_dataset(project_root, single_dataset)
            if resolved_dataset is not None:
                resolved_dataset = str(
                    _paths.resolve_relative_dataset_path(
                        resolved_dataset, directory=directory, project_root=project_root
                    )
                )
            traces_file = str(_paths.default_traces_path(project_root))
            grade_dir = (
                Path(output_path)
                if output_path
                else _paths.default_grade_results_dir(project_root)
            )
            before_results = _snapshot_grade_results(grade_dir)

            generate_cb = cmd_generate.callback
            grade_cb = cmd_grade.callback
            if generate_cb is None or grade_cb is None:
                raise click.ClickException("Eval callbacks are unavailable.")

            progress(
                "generate",
                "Step 1/2: running eval generate.",
                current=1,
                total=2,
            )
            if console is not None:
                console.rule("[bold]Step 1/2: eval generate[/bold]")

            _invoke_generate_step(
                project_root=project_root,
                generate_cb=generate_cb,
                dataset=resolved_dataset if directory is not None else single_dataset,
                traces_file=traces_file,
                url=url,
                mode=mode,
                app_name=app_name,
                concurrency=concurrency,
                turn_timeout=turn_timeout,
                retries=retries,
                custom_headers=custom_headers,
                directory=directory,
            )

            progress("generate", "Completed eval generate.", current=1, total=2)

            progress(
                "grade",
                "Step 2/2: running eval grade.",
                current=2,
                total=2,
            )
            if console is not None:
                console.rule("[bold]Step 2/2: eval grade[/bold]")

            grade_kwargs: dict[str, Any] = {
                "traces_path": traces_file,
                "dataset_path": resolved_dataset,
                "output_path": output_path,
                "metrics_str": metrics_str,
                "config_path": config_path,
                "fail_under": fail_under,
                "project": project,
                "region": region,
                "qps": qps,
                "no_fail_exit": no_fail_exit,
                "prepared_metrics": prepared_metrics,
            }
            if directory is not None:
                grade_kwargs["directory"] = directory
            grade_cb(**grade_kwargs)

            progress("grade", "Completed eval grade.", current=2, total=2)

            if user_labels:
                _attach_labels_to_new_results(
                    grade_dir=grade_dir,
                    before_results=before_results,
                    user_labels=user_labels,
                )

            # ACC reads runs only from the default folder, so a custom --output gets no link.
            if not structured and console is not None and not output_path:
                _, bundle = _resolve_new_result_bundle(
                    project_root=project_root,
                    grade_dir=grade_dir,
                    before_results=before_results,
                )
                link = bundle and eval_run_link(project_root, bundle.run["run_id"])
                if link:
                    console.print(f"[bold]View this run in ACC:[/bold] {link}")

            if structured:
                result_path, bundle = _resolve_new_result_bundle(
                    project_root=project_root,
                    grade_dir=grade_dir,
                    before_results=before_results,
                )
                emit_result(
                    {
                        "schema": EVAL_RUN_SCHEMA,
                        "status": "completed",
                        "traces_path": traces_file,
                        "result_path": str(result_path) if result_path else None,
                        "run": bundle.run if bundle else None,
                        "cases": bundle.cases if bundle else [],
                        "error": None,
                    }
                )

        except KeyboardInterrupt as exc:
            if project_root is not None:
                with contextlib.suppress(Exception):
                    stop_server(project_root)
            if type(exc) is KeyboardInterrupt:
                raise CommandError(
                    "cancelled",
                    "Evaluation run cancelled by SIGINT.",
                    exit_code=SIGINT_EXIT_CODE,
                ) from None
            raise


def _should_use_run_bundle(*, output_format: str | None) -> bool:
    """Run Bundle is the default format; opt into legacy with `--format legacy`."""
    return (output_format or "").lower() != "legacy"


def _live_mode_bundle_only_flags(
    *,
    cli_trials: int | None,
    case_filters: tuple[str, ...],
    tags: tuple[str, ...],
    labels: tuple[str, ...],
    links: tuple[str, ...],
    experiment_name: str | None,
    structured: bool,
    jsonl_mode: bool,
    datasets: tuple[str, ...],
) -> list[str]:
    """Return any Run-Bundle-only flags supplied alongside `--mode adk_live`."""
    flags: list[str] = []
    if cli_trials is not None:
        flags.append("--trials")
    if case_filters:
        flags.append("--case")
    if tags:
        flags.append("--tag")
    if labels:
        flags.append("--label")
    if links:
        flags.append("--link")
    if experiment_name is not None:
        flags.append("--experiment")
    if jsonl_mode:
        flags.append("--events jsonl")
    elif structured:
        flags.append("--json")
    if len(datasets) > 1:
        flags.append("multiple --dataset")
    return flags


def _prevalidate_scorer_metrics(
    metrics: dict[str, dict[str, Any] | None] | None,
    *,
    custom_metrics: dict[str, dict[str, Any]] | None = None,
    config_path: Path | None = None,
    project: str | None = None,
    check_hosted_project: bool = False,
) -> None:
    """Validate requested metrics against the CLI metric registry before inference."""
    if metrics is None:
        return
    try:
        cli_registry = _local_grader.build_cli_metric_registry(
            custom_metrics=custom_metrics or None,
            config_path=config_path,
            requested_metrics=list(metrics),
        )
    except click.UsageError:
        raise
    except click.ClickException as exc:
        if custom_metrics:
            raise
        if "google-agent-eval" in exc.format_message():
            return
        raise
    hosted_names: list[str] = []
    for name in metrics:
        try:
            spec = cli_registry.get(name)
        except KeyError as exc:
            if _is_sdk_computed_metric(name):
                raise click.UsageError(
                    f"Metric {name!r} is a legacy Evaluation Service computation "
                    "metric and is not supported in Run Bundle mode yet; use "
                    "'rouge_1' or pass --format legacy."
                ) from exc
            valid = ", ".join(cli_registry.names())
            raise click.UsageError(
                f"Unknown metric {name!r}. Valid local/hosted scorer metrics: {valid}."
            ) from exc
        if spec.is_judge and spec.client_kind == "hosted":
            hosted_names.append(name)
    if check_hosted_project and hosted_names:
        _local_grader.require_gcp_project_for_hosted_metrics(
            hosted_names, project=project
        )


def _run_bundle_pipeline(
    *,
    project_root: Path | None,
    directory: Path | None,
    datasets: tuple[str, ...],
    output_path: str | None,
    metrics_str: str | None,
    config_path: str | None,
    case_filters: tuple[str, ...],
    cli_trials: int | None,
    fail_under: float | Mapping[str, float] | None,
    project: str | None,
    catalog_project: str | None = None,
    no_publish: bool = False,
    print_detailed_results: bool = False,
    region: str | None,
    url: str | None,
    mode: str,
    app_name: str,
    concurrency: int | None,
    turn_timeout: float | None = None,
    retries: int | None = None,
    custom_headers: tuple[str, ...],
    user_labels: dict[str, str],
    experiment_name: str | None = None,
    qps: float,
    structured: bool,
    jsonl_mode: bool,
) -> int:
    if mode == MODE_ADK_LIVE:
        raise click.UsageError(
            "Run Bundle mode does not support --mode adk_live yet; pass --format legacy."
        )

    input_base = directory.resolve() if directory is not None else Path.cwd()
    workspace_root = _datasets.resolve_eval_workspace_root(project_root, input_base)
    _emit_publish_startup_warnings(workspace_root, jsonl_mode=jsonl_mode)
    cfg: ProjectConfig | None = None
    if project_root is not None:
        cfg = read_project_config(str(project_root))

    raw_datasets = list(datasets)
    if not raw_datasets:
        default_ds = _paths.resolve_default_bundle_dataset(workspace_root)
        if default_ds:
            raw_datasets = [default_ds]

    repo_catalog = _dataset_catalog.DatasetCatalog.for_repo(workspace_root, cfg=cfg)
    resolved_dataset_paths: list[Path] = [
        _evalset_loader.resolve_dataset_ref(
            raw_ds, directory=directory, catalog=repo_catalog
        )
        for raw_ds in raw_datasets
    ]

    resolved_cfg_path: Path | None = None
    if config_path is not None:
        candidate = Path(config_path)
        if not candidate.is_absolute() and not candidate.exists():
            for base in (directory, workspace_root):
                if base is not None and (base / candidate).exists():
                    candidate = base / candidate
                    break
        resolved_cfg_path = candidate
    else:
        resolved_cfg_path = _config.discover_eval_config(
            resolved_dataset_paths,
            workspace_root,
            has_explicit_metrics=metrics_str is not None,
        )

    loaded_cfg = _config.load_eval_config_file(resolved_cfg_path, metrics_str=metrics_str)
    effective_trials = (
        cli_trials
        if cli_trials is not None
        else (loaded_cfg.trials if loaded_cfg.trials is not None else 1)
    )
    effective_multi_trial_config = _config.with_effective_trials(
        loaded_cfg.multi_trial_config, trials=effective_trials
    )
    load_eval_dotenv(workspace_root)
    _config.validate_multi_trial_k(effective_multi_trial_config, trials=effective_trials)
    _prevalidate_scorer_metrics(
        loaded_cfg.metrics,
        custom_metrics=loaded_cfg.custom_metrics,
        config_path=resolved_cfg_path,
        project=project,
        check_hosted_project=True,
    )

    resolved_default_concurrency = default_concurrency(url)
    if concurrency is not None:
        effective_concurrency = concurrency
    elif loaded_cfg.concurrency is not None:
        effective_concurrency = loaded_cfg.concurrency
    else:
        effective_concurrency = resolved_default_concurrency
    effective_retries = retries if retries is not None else default_retries(url)

    if not resolved_dataset_paths:
        raise click.UsageError(
            "No --dataset specified and default "
            f"({' or '.join(_paths.DEFAULT_INPUT_DATASETS)}) not found. "
            "Specify -d/--dataset PATH."
        )

    loaded_datasets = [
        _evalset_loader.load_dataset(
            ds_path, case_filters=case_filters, catalog=repo_catalog
        )
        for ds_path in resolved_dataset_paths
    ]

    default_runs_root = workspace_root / _paths.ARTIFACTS_DIR / _local_grader.RUNS_SUBDIR
    runs_root = Path(output_path).resolve() if output_path else default_runs_root

    if experiment_name is not None:
        if output_path is not None and runs_root != default_runs_root.resolve():
            raise click.UsageError(
                "--experiment cannot be combined with a custom --output path outside "
                "artifacts/runs/."
            )
        if len(loaded_datasets) > 1:
            raise click.UsageError(
                "--experiment supports a single dataset per saved experiment. "
                "Pass a single -d/--dataset."
            )
        ds0 = loaded_datasets[0]
        try:
            _experiments.prevalidate_experiment_target(
                experiment_name,
                dataset_id=ds0.dataset_id,
                dataset_version=ds0.dataset_version,
                repo_path=workspace_root,
                catalog_project=catalog_project,
                no_publish=no_publish,
            )
        except CommandError as exc:
            _raise_experiment_click_error(exc)

    batch_id: str | None = None
    if len(loaded_datasets) > 1:
        from google.agent_eval import ids as eval_ids

        now_utc = datetime.datetime.now(datetime.UTC)
        seed = "|".join(ds.dataset_id for ds in loaded_datasets)
        batch_id = eval_ids.new_batch_id(now_utc, seed)

    from google.agents.cli.extension._overrides import installed_override

    generate_override = installed_override("eval.generate", project_root=project_root)

    server_info = None
    target_url = url
    target_app_name = app_name
    explicit_app_name = _bundle_writer.explicit_cli_app_name(app_name)
    outcomes: list[_local_grader.GradeOutcome] = []
    last_published_uri: str | None = None
    last_team_url: str | None = None

    # Capture git provenance and code.patch at run start (before booting the
    # server or running inference) so mid-run edits are never mis-attributed.
    initial_source_dir, _ = _bundle_writer.resolve_agent_source_dir(
        project_root=project_root,
        agent_directory=cfg.agent_directory if cfg else None,
        workspace_root=workspace_root,
        url=url,
        app_name=explicit_app_name,
    )
    initial_code_snapshot = _bundle_writer.prepare_code_snapshot(
        initial_source_dir, url=url
    )

    with contextlib.ExitStack() as stack:
        if generate_override is None and not target_url:
            if project_root is not None and cfg is not None:
                require_agent_directory(cfg, project_root)
                if (cfg.language or "python") == "python":
                    _config.reject_python_reset_data_hook(
                        project_root / cfg.agent_directory
                    )
                target_app_name = cfg.app_name
                server_info = ensure_server(
                    project_root,
                    cfg.agent_directory,
                    language=cfg.language,
                    use_in_memory_session=False,
                )
                target_url = f"http://127.0.0.1:{server_info.port}"
                if server_info.started:
                    stack.callback(stop_server, project_root, pid=server_info.pid)
            elif _bundle_writer.is_bare_adk_agent_dir(workspace_root):
                bare = _bundle_writer.resolve_bare_adk_agent(workspace_root)
                if bare is not None:
                    _config.reject_python_reset_data_hook(bare[0] / bare[1])
                target_url, target_app_name = stack.enter_context(
                    _bundle_writer.temporary_adk_api_server(workspace_root)
                )
            else:
                raise click.ClickException(
                    "Could not find project root (no manifest or pyproject.toml "
                    "found) or a standalone ADK agent (agent.py). Pass -C "
                    "<agent_dir> or --url."
                )
        console = Console() if not structured else None
        remote_server_apps: list[str] | None = None
        if generate_override is None and url and explicit_app_name is None:
            remote_server_apps = _bundle_writer.fetch_remote_apps(
                url, custom_headers=custom_headers
            )
        total_steps = len(loaded_datasets) * 2
        step_num = 0
        for ds in loaded_datasets:
            step_num += 1
            progress(
                "generate",
                f"Running inference on {ds.dataset_id}.",
                current=step_num,
                total=total_steps,
            )
            if console is not None:
                console.rule(
                    f"[bold]Step {step_num}/{total_steps}: eval generate ({ds.dataset_id})[/bold]"
                )

            if generate_override is not None:
                override_source_dir, override_source_label = (
                    _bundle_writer.resolve_agent_source_dir(
                        project_root=project_root,
                        agent_directory=cfg.agent_directory if cfg else None,
                        workspace_root=workspace_root,
                        url=url,
                        app_name=app_name,
                    )
                )
                generated = _bundle_writer.run_bundle_inference_via_override(
                    dataset=ds,
                    runs_root=runs_root,
                    override=generate_override,
                    project_root=project_root or workspace_root,
                    trials=effective_trials,
                    url=url,
                    app_name=app_name,
                    concurrency=effective_concurrency,
                    default_concurrency=resolved_default_concurrency,
                    turn_timeout=turn_timeout,
                    retries=retries,
                    custom_headers=custom_headers,
                    agent_name=(
                        cfg.project_name
                        if cfg and cfg.project_name
                        else (cfg.agent_directory if cfg else None)
                    ),
                    framework=(
                        generate_override.extension_name
                        if (
                            cfg is None
                            or not cfg.framework
                            or cfg.framework in ("other", "custom")
                        )
                        else cfg.framework
                    ),
                    language=(cfg.language or "python") if cfg else "python",
                    agent_source_dir=override_source_dir,
                    agent_source_label=override_source_label,
                    code_snapshot=(
                        initial_code_snapshot
                        if override_source_dir == initial_source_dir
                        else None
                    ),
                    batch_id=batch_id,
                    labels=user_labels or None,
                    keep_running=True,
                )
            else:
                ds_app_name = (
                    _bundle_writer.resolve_remote_app_name(
                        base_url=url,
                        explicit_app_name=explicit_app_name,
                        dataset=ds,
                        agent_directory=cfg.agent_directory if cfg else None,
                        workspace_root=workspace_root,
                        custom_headers=custom_headers,
                        server_apps=remote_server_apps,
                    )
                    if url
                    else target_app_name
                )
                source_dir, source_label = _bundle_writer.resolve_agent_source_dir(
                    project_root=project_root,
                    agent_directory=cfg.agent_directory if cfg else None,
                    workspace_root=workspace_root,
                    url=url,
                    app_name=ds_app_name,
                )
                assert target_url is not None
                generated = _bundle_writer.run_bundle_inference(
                    dataset=ds,
                    runs_root=runs_root,
                    base_url=target_url,
                    app_name=ds_app_name,
                    trials=effective_trials,
                    concurrency=effective_concurrency,
                    turn_timeout=turn_timeout,
                    timeout_retries=effective_retries,
                    custom_headers=custom_headers,
                    agent_name=(
                        cfg.project_name if cfg and cfg.project_name else ds_app_name
                    ),
                    framework=(cfg.framework or "adk") if cfg else "adk",
                    language=(cfg.language or "python") if cfg else "python",
                    agent_source_dir=source_dir,
                    agent_source_label=source_label,
                    code_snapshot=(
                        initial_code_snapshot
                        if source_dir == initial_source_dir
                        else None
                    ),
                    batch_id=batch_id,
                    labels=user_labels or None,
                    keep_running=True,
                    user_simulator_config=loaded_cfg.user_simulator_config,
                )

            progress(
                "generate",
                f"Wrote Run Bundle {generated.run_id}.",
                current=step_num,
                total=total_steps,
            )

            step_num += 1
            progress(
                "grade",
                f"Grading Run Bundle {generated.run_id}.",
                current=step_num,
                total=total_steps,
            )
            if console is not None:
                console.rule(
                    f"[bold]Step {step_num}/{total_steps}: eval grade ({generated.run_id})[/bold]"
                )

            try:
                outcome = _local_grader.grade_bundle(
                    generated.run_dir,
                    metrics=loaded_cfg.metrics,
                    multi_trial_config=effective_multi_trial_config,
                    custom_metrics=loaded_cfg.custom_metrics or None,
                    config_path=resolved_cfg_path,
                    fail_under=fail_under,
                    project=project,
                    region=region,
                    qps=qps,
                    progress_console=(
                        console
                        if console is not None
                        else (Console() if jsonl_mode else None)
                    ),
                    allow_running=True,
                )
            except BaseException as exc:
                _bundle_writer.mark_run_stopped(
                    generated.run_dir,
                    error=(
                        None if isinstance(exc, KeyboardInterrupt) else str(exc) or None
                    ),
                )
                raise
            outcomes.append(outcome)

            exp_msg: str | None = None
            if experiment_name is not None:
                try:
                    exp_doc, created = _experiments.append_run_to_experiment(
                        experiment_name,
                        generated.run_id,
                        repo_path=workspace_root,
                        catalog_project=catalog_project,
                        no_publish=no_publish,
                    )
                except CommandError as exc:
                    _raise_experiment_click_error(exc)
                verb = "Saved" if created else "Updated"
                exp_msg = (
                    f"{verb} experiment {exp_doc['experiment_id']} "
                    f"({len(exp_doc['run_ids'])} run(s))."
                )

            progress(
                "grade",
                outcome.verdict_line,
                current=step_num,
                total=total_steps,
            )
            if jsonl_mode and exp_msg is not None:
                logging.info("%s", exp_msg)
            elif console is not None:
                _local_grader.print_grade_outcome(outcome, console)
                if print_detailed_results:
                    _local_grader.print_detailed_grade_outcome(
                        outcome.bundle_dir, console
                    )
                if exp_msg is not None:
                    console.print(exp_msg, markup=False)

            last_published_uri, last_published_agent = _maybe_publish_bundle(
                outcome.bundle_dir,
                outcome=outcome,
                cfg=cfg,
                workspace_root=workspace_root,
                catalog_project=catalog_project,
                no_publish=no_publish,
                console=console,
                jsonl_mode=jsonl_mode,
            )
            last_team_url = _team_url_for_published_run(
                workspace_root=workspace_root,
                agent=last_published_agent,
                run_id=generated.run_id,
                published_uri=last_published_uri,
                jsonl_mode=jsonl_mode,
            )

            if console is not None:
                link = not output_path and eval_run_link(workspace_root, generated.run_id)
                if link:
                    console.print(f"[bold]View this run in ACC:[/bold] {link}")
                if last_team_url:
                    from rich.markup import escape

                    console.print(
                        f"[bold]View this run in team ACC:[/bold] {escape(last_team_url)}"
                    )

    if any(o.exit_code == _local_grader.EXIT_USAGE_OR_INCONCLUSIVE for o in outcomes):
        final_exit_code = _local_grader.EXIT_USAGE_OR_INCONCLUSIVE
    elif any(o.exit_code == _local_grader.EXIT_FAIL for o in outcomes):
        final_exit_code = _local_grader.EXIT_FAIL
    else:
        final_exit_code = _local_grader.EXIT_PASS

    if any(o.status == "FAIL" for o in outcomes):
        overall_verdict: _local_grader.VerdictStatus | None = "FAIL"
    elif any(o.status == "INCONCLUSIVE" for o in outcomes):
        overall_verdict = "INCONCLUSIVE"
    elif any(o.status == "PASS" for o in outcomes):
        overall_verdict = "PASS"
    else:
        overall_verdict = None

    if structured and outcomes:
        _emit_bundle_structured_result(
            bundle_dir=outcomes[-1].bundle_dir,
            overall_verdict=overall_verdict,
            published_uri=last_published_uri,
            team_url=last_team_url,
        )

    return final_exit_code


def _emit_publish_startup_warnings(workspace_root: Path, *, jsonl_mode: bool) -> None:
    for warning in _publish.warn_if_last_publish_failed(workspace_root):
        if jsonl_mode:
            logging.warning("%s", warning)
        else:
            click.echo(f"Warning: {warning}", err=True)


def _maybe_publish_bundle(
    bundle_dir: Path,
    *,
    outcome: _local_grader.GradeOutcome,
    cfg: ProjectConfig | None,
    workspace_root: Path,
    catalog_project: str | None,
    no_publish: bool,
    console: Console | None,
    jsonl_mode: bool,
) -> tuple[str | None, str | None]:
    resolved_home: str | None = None
    try:
        if not _publish.publish_enabled(no_publish=no_publish):
            _publish.record_not_published(
                bundle_dir, reason="no_publish" if no_publish else "env_disabled"
            )
            return None, None

        resolved_home = _publish.resolve_eval_home(
            catalog_project=catalog_project, config=cfg
        )
        if resolved_home is None:
            return None, None

        if outcome.crashed_trials > 0 or outcome.judge_errors > 0:
            skip_note = (
                f"Skipped auto-publish for {outcome.run_id} (run has errored trials); "
                f"retry with `agents-cli eval run --retry-errors {outcome.run_id}`, "
                "or upload as-is with `agents-cli eval export --pending`."
            )
            if jsonl_mode:
                logging.info("%s", skip_note)
            elif console is not None:
                console.print(f"[yellow]Note:[/yellow] {skip_note}")
            return None, None

        agent = _publish.read_bundle_agent_name(
            bundle_dir,
            fallback=cfg.project_name if cfg and cfg.project_name else None,
        )

        if is_ci():
            pub = _publish.publish_run_bundle(
                bundle_dir,
                agent=agent,
                home=resolved_home,
                repo_dir=workspace_root,
            )
            success_line = (
                f"Published Run Bundle to {pub.uri} "
                f"(readable by members with read access to gs://{pub.bucket})."
            )
            unpushed_commit = pub.unpushed_commit
            notes = pub.notes
            published_uri = pub.uri
        else:
            bg = _publish.spawn_background_publish(
                bundle_dir,
                agent=agent,
                home=resolved_home,
                workspace_root=workspace_root,
            )
            success_line = (
                f"Publishing in the background to {bg.uri} "
                f"(members with read access to gs://{bg.bucket})."
            )
            unpushed_commit = bg.unpushed_commit
            notes = ()
            published_uri = bg.uri
    except Exception as exc:
        warning = _publish.format_publish_warning(exc, home=resolved_home)
        if jsonl_mode:
            logging.warning("%s", warning)
        else:
            click.echo(f"Warning: {warning}", err=True)
        return None, None

    unpushed_line = (
        f"commit {unpushed_commit} isn't pushed; "
        "colleagues can't open the code until you push"
        if unpushed_commit
        else None
    )
    if jsonl_mode:
        logging.info("%s", success_line)
        if unpushed_line:
            logging.warning("%s", unpushed_line)
        for note in notes:
            logging.info("%s", note)
    elif console is not None:
        console.print(success_line, markup=False)
        if unpushed_line:
            console.print(f"[yellow]Note:[/yellow] {unpushed_line}")
        for note in notes:
            console.print(f"Note: {note}", markup=False)
    return published_uri, agent


def _team_url_for_published_run(
    *,
    workspace_root: Path,
    agent: str | None,
    run_id: str,
    published_uri: str | None,
    jsonl_mode: bool,
) -> str | None:
    if not published_uri or not agent:
        return None
    try:
        hub_url = resolve_hub_url(workspace_root)
    except click.ClickException as exc:
        if jsonl_mode:
            logging.warning("%s", exc.message)
        else:
            click.echo(f"Warning: {exc.message}", err=True)
        return None
    if not hub_url:
        return None
    return team_eval_run_link(hub_url, agent, run_id)


def _emit_bundle_structured_result(
    *,
    bundle_dir: Path,
    overall_verdict: _local_grader.VerdictStatus | None,
    published_uri: str | None = None,
    team_url: str | None = None,
) -> None:
    try:
        bundle = load_local_run_bundle(bundle_dir)
    except Exception as exc:
        logging.warning(
            "Could not normalize Run Bundle %s for JSON output: %s", bundle_dir, exc
        )
        bundle = None
    index_str = str(bundle_dir / "trajectories" / "index.jsonl")
    run_json_str = str(bundle_dir / "run.json")
    payload: dict[str, Any] = {
        "schema": EVAL_RUN_SCHEMA,
        "status": "completed",
        "verdict": overall_verdict,
        "traces_path": index_str,
        "result_path": run_json_str,
        "run": bundle.run if bundle else None,
        "cases": bundle.cases if bundle else [],
        "error": None,
    }
    if output_mode() is OutputMode.JSON:
        payload["published_uri"] = published_uri
        if team_url:
            payload["team_url"] = team_url
    emit_result(payload)


def _retry_bundle_pipeline(
    *,
    retry_ref: str,
    project_root: Path | None,
    directory: Path | None,
    datasets: tuple[str, ...],
    output_path: str | None,
    metrics_str: str | None,
    config_path: str | None,
    case_filters: tuple[str, ...],
    cli_trials: int | None,
    fail_under: float | Mapping[str, float] | None,
    output_format: str | None,
    project: str | None,
    catalog_project: str | None = None,
    no_publish: bool = False,
    print_detailed_results: bool = False,
    region: str | None,
    url: str | None,
    mode: str,
    app_name: str,
    concurrency: int | None,
    turn_timeout: float | None = None,
    retries: int | None = None,
    custom_headers: tuple[str, ...],
    tags: tuple[str, ...],
    labels: tuple[str, ...],
    links: tuple[str, ...],
    experiment_name: str | None,
    qps: float,
    structured: bool,
    jsonl_mode: bool,
) -> int:
    if (output_format or "").lower() == "legacy":
        raise click.UsageError(
            "--retry-errors requires a Run Bundle (remove --format legacy)."
        )
    if mode == MODE_ADK_LIVE:
        raise click.UsageError("--retry-errors does not support --mode adk_live.")
    if output_path is not None:
        raise click.UsageError(
            "--retry-errors updates the target Run Bundle in place; do not pass --output."
        )
    if datasets:
        raise click.UsageError(
            "--retry-errors reuses the target Run Bundle's dataset; do not pass --dataset."
        )
    if cli_trials is not None:
        raise click.UsageError(
            "--retry-errors reuses the target Run Bundle's trials_per_case; "
            "do not pass --trials (adding trials is dropped from v1 per #1730)."
        )
    if case_filters:
        raise click.UsageError(
            "--retry-errors retries failed or missing slots of the target Run "
            "Bundle; do not pass --case."
        )
    if tags or labels or links:
        raise click.UsageError(
            "Use `agents-cli eval runs tag <RUN>` to attach tags or links to an "
            "existing run."
        )
    if experiment_name is not None:
        raise click.UsageError(
            "Use `agents-cli eval experiment add-run <EXP> <RUN>` to add an "
            "existing run to an experiment."
        )

    search_start = directory.resolve() if directory is not None else Path.cwd()
    workspace_root = _datasets.resolve_eval_workspace_root(project_root, search_start)
    _emit_publish_startup_warnings(workspace_root, jsonl_mode=jsonl_mode)
    bundle_dir = _local_grader.resolve_run_bundle_dir(
        retry_ref,
        project_root=project_root,
        cwd=search_start,
    )
    if bundle_dir is None and workspace_root != search_start:
        bundle_dir = _local_grader.resolve_run_bundle_dir(
            retry_ref,
            project_root=project_root,
            cwd=workspace_root,
        )
    if bundle_dir is None:
        raise click.UsageError(f"Run Bundle not found: {retry_ref}")

    console = Console() if not structured else None
    with _local_grader.bundle_write_lock(bundle_dir, operation="eval run --retry-errors"):
        loaded_retry = load_local_run_bundle(bundle_dir)
        if (
            loaded_retry is not None
            and str(loaded_retry.run.get("state") or "").upper() == "RUNNING"
        ):
            raise click.UsageError(
                f"Run Bundle {retry_ref!r} is still RUNNING; wait for it to finish before retrying errors."
            )

        bundle_io, _, _, _, _ = _local_grader._import_scorer()
        bundle = bundle_io.Bundle(bundle_dir)
        source_run = bundle.run()
        if bundle.has_immutable_export():
            raise click.UsageError(
                f"Run Bundle {source_run.run_id!r} was published (immutable export "
                f"recorded in {bundle_io.EXPORTS_FILE}) and cannot be retried in place; "
                "start a new `eval run`, or pass `--no-publish` on runs you plan to retry."
            )

        already_graded = source_run.grading is not None and bool(
            source_run.grading.metrics
        )
        if already_graded and (metrics_str is not None or config_path is not None):
            raise click.UsageError(
                "--retry-errors reuses the run's existing grading configuration; "
                "use `agents-cli eval grade <RUN>` to grade with different metrics or config."
            )

        grading_metrics: dict[str, dict[str, Any] | None] | None = None
        effective_multi_trial_config: dict[str, Any] | None = None
        resolved_cfg_path: Path | None = None
        resolved_custom_metrics: dict[str, dict[str, Any]] | None = None
        loaded_cfg_concurrency: int | None = None
        dataset_paths = (
            [Path(source_run.dataset.uri)]
            if source_run.dataset is not None and source_run.dataset.uri
            else []
        )
        if not already_graded:
            if config_path is not None:
                candidate = Path(config_path)
                if (
                    not candidate.is_absolute()
                    and directory is not None
                    and not candidate.exists()
                ):
                    candidate = directory / candidate
                resolved_cfg_path = candidate
            else:
                resolved_cfg_path = _config.discover_eval_config(
                    dataset_paths,
                    workspace_root,
                    has_explicit_metrics=metrics_str is not None,
                )
            loaded_cfg = _config.load_eval_config_file(
                resolved_cfg_path, metrics_str=metrics_str
            )
            recorded_trials = (
                (source_run.inference.trials_per_case or source_run.inference.samples)
                if source_run.inference is not None
                else None
            )
            effective_trials = recorded_trials or 1
            effective_multi_trial_config = _config.with_effective_trials(
                loaded_cfg.multi_trial_config, trials=effective_trials
            )
            load_eval_dotenv(workspace_root)
            _config.validate_multi_trial_k(
                effective_multi_trial_config, trials=effective_trials
            )
            _prevalidate_scorer_metrics(
                loaded_cfg.metrics,
                custom_metrics=loaded_cfg.custom_metrics,
                config_path=resolved_cfg_path,
                project=project,
                check_hosted_project=True,
            )
            grading_metrics = loaded_cfg.metrics
            resolved_custom_metrics = loaded_cfg.custom_metrics or None
            loaded_cfg_concurrency = loaded_cfg.concurrency
        elif source_run.grading is not None and source_run.grading.metrics:
            base_registry = _local_grader.build_cli_metric_registry(
                requested_metrics=[m.name for m in source_run.grading.metrics]
            )
            known_names = set(base_registry.names())
            if any(m.name not in known_names for m in source_run.grading.metrics):
                discovered_cfg = _config.discover_eval_config(
                    dataset_paths,
                    workspace_root,
                    has_explicit_metrics=False,
                )
                if discovered_cfg is not None:
                    resolved_cfg_path = discovered_cfg
                    resolved_custom_metrics = (
                        _local_grader.load_bundle_custom_metrics(discovered_cfg) or None
                    )

        resolved_default_concurrency = default_concurrency(url)
        if concurrency is not None:
            effective_concurrency = concurrency
        elif loaded_cfg_concurrency is not None:
            effective_concurrency = loaded_cfg_concurrency
        else:
            effective_concurrency = resolved_default_concurrency
        effective_retries = retries if retries is not None else default_retries(url)

        inference_plan = _bundle_writer.plan_bundle_inference_retry(bundle_dir)
        can_retry_inference = source_run.kind != "grade"
        needs_inference = can_retry_inference and inference_plan.has_work
        if needs_inference and inference_plan.unresolvable_case_ids:
            missing = ", ".join(inference_plan.unresolvable_case_ids)
            raise click.ClickException(
                f"Cannot retry inference for case(s) {missing}: not found in "
                f"{bundle_io.GRADED_CASES_FILE} or dataset.uri."
            )

        score_plan = _local_grader.plan_retry_bundle_grading(
            bundle_dir,
            metrics=grading_metrics,
            custom_metrics=resolved_custom_metrics,
            config_path=resolved_cfg_path,
            fail_under=fail_under,
        )
        if (
            not can_retry_inference
            and not score_plan.has_work
            and inference_plan.has_work
        ):
            source_hint = (
                source_run.source_run_ids[0]
                if source_run.source_run_ids
                else "<source_run_id>"
            )
            raise click.UsageError(
                f"Run Bundle {source_run.run_id!r} has kind='grade' and cannot retry "
                "agent inference errors; run "
                f"`agents-cli eval run --retry-errors {source_hint}` on the source run instead."
            )

        if not needs_inference and not score_plan.has_work:
            outcome = _local_grader.summarize_existing_bundle_outcome(
                bundle_dir, fail_under=fail_under
            )
            no_op_msg = (
                f"No missing, AGENT_ERROR, or JUDGE_ERROR slots to retry in "
                f"{source_run.run_id}; bundle left unchanged."
            )
            if jsonl_mode:
                logging.info("%s", no_op_msg)
            elif console is not None:
                console.print(no_op_msg, markup=False)
                _local_grader.print_grade_outcome(outcome, console)
                if print_detailed_results:
                    _local_grader.print_detailed_grade_outcome(
                        outcome.bundle_dir, console
                    )
            if structured:
                _emit_bundle_structured_result(
                    bundle_dir=outcome.bundle_dir,
                    overall_verdict=outcome.status,
                )
            return outcome.exit_code

        load_eval_dotenv(workspace_root)
        hosted_retry_names = list(
            dict.fromkeys(
                m.name
                for ms in (
                    *score_plan.slots_to_grade.values(),
                    *score_plan.agent_error_slots.values(),
                )
                for m in ms
                if m.spec.is_judge and m.spec.client_kind == "hosted"
            )
        )
        if hosted_retry_names:
            _local_grader.require_gcp_project_for_hosted_metrics(
                hosted_retry_names, project=project
            )
        cfg: ProjectConfig | None = (
            read_project_config(str(project_root)) if project_root is not None else None
        )
        target_revision = (source_run.revision or 1) + 1
        target_n_retries = (source_run.n_retries or 0) + 1
        total_steps = (1 if needs_inference else 0) + 1
        step_num = 0
        retried_trajectory_ids: tuple[str, ...] = ()

        if needs_inference:
            explicit_app_name = _bundle_writer.explicit_cli_app_name(app_name)
            target_url = url
            target_app_name = app_name
            with contextlib.ExitStack() as stack:
                if not target_url:
                    if project_root is not None and cfg is not None:
                        require_agent_directory(cfg, project_root)
                        if (cfg.language or "python") == "python":
                            _config.reject_python_reset_data_hook(
                                project_root / cfg.agent_directory
                            )
                        target_app_name = cfg.app_name
                        server_info = ensure_server(
                            project_root,
                            cfg.agent_directory,
                            language=cfg.language,
                            use_in_memory_session=False,
                        )
                        target_url = f"http://127.0.0.1:{server_info.port}"
                        if server_info.started:
                            stack.callback(stop_server, project_root, pid=server_info.pid)
                    elif _bundle_writer.is_bare_adk_agent_dir(workspace_root):
                        bare = _bundle_writer.resolve_bare_adk_agent(workspace_root)
                        if bare is not None:
                            _config.reject_python_reset_data_hook(bare[0] / bare[1])
                        target_url, target_app_name = stack.enter_context(
                            _bundle_writer.temporary_adk_api_server(workspace_root)
                        )
                    else:
                        raise click.ClickException(
                            "Could not find project root (no manifest or pyproject.toml "
                            "found) or a standalone ADK agent (agent.py). Pass -C "
                            "<agent_dir> or --url."
                        )
                ds_app_name = (
                    _bundle_writer.resolve_remote_app_name(
                        base_url=url,
                        explicit_app_name=explicit_app_name,
                        test_cases=inference_plan.test_case_file.test_cases,
                        agent_directory=cfg.app_name if cfg else None,
                        workspace_root=workspace_root,
                        custom_headers=custom_headers,
                    )
                    if url
                    else target_app_name
                )
                step_num += 1
                slot_count = len(inference_plan.slots_to_retry)
                progress(
                    "generate",
                    f"Retrying {slot_count} failed/missing trial(s) in {source_run.run_id}.",
                    current=step_num,
                    total=total_steps,
                )
                if console is not None:
                    console.rule(
                        f"[bold]Step {step_num}/{total_steps}: retry inference "
                        f"({source_run.run_id}, {slot_count} slot(s))[/bold]"
                    )

                retried = _bundle_writer.retry_bundle_inference(
                    bundle_dir=bundle_dir,
                    plan=inference_plan,
                    base_url=target_url,
                    app_name=ds_app_name,
                    concurrency=effective_concurrency,
                    turn_timeout=turn_timeout,
                    timeout_retries=effective_retries,
                    custom_headers=custom_headers,
                    target_revision=target_revision,
                    target_n_retries=target_n_retries,
                )
                retried_trajectory_ids = retried.retried_trajectory_ids

                progress(
                    "generate",
                    (
                        f"Recovered {retried.recovered_trials}/{retried.retried_slots} "
                        f"trial(s) in {source_run.run_id}."
                    ),
                    current=step_num,
                    total=total_steps,
                )

        step_num += 1
        progress(
            "grade",
            f"Grading retried/errored slots in {source_run.run_id}.",
            current=step_num,
            total=total_steps,
        )
        if console is not None:
            console.rule(
                f"[bold]Step {step_num}/{total_steps}: retry grade ({source_run.run_id})[/bold]"
            )

        outcome = _local_grader.retry_grade_bundle(
            bundle_dir,
            metrics=grading_metrics,
            multi_trial_config=effective_multi_trial_config,
            custom_metrics=resolved_custom_metrics,
            config_path=resolved_cfg_path,
            fail_under=fail_under,
            project=project,
            region=region,
            qps=qps,
            retried_trajectory_ids=retried_trajectory_ids,
            target_revision=target_revision,
            target_n_retries=target_n_retries,
        )

    progress(
        "grade",
        outcome.verdict_line,
        current=step_num,
        total=total_steps,
    )
    retry_cfg: ProjectConfig | None = None
    if project_root is not None:
        retry_cfg = read_project_config(str(project_root))

    if console is not None:
        _local_grader.print_grade_outcome(outcome, console)
        if print_detailed_results:
            _local_grader.print_detailed_grade_outcome(outcome.bundle_dir, console)

    retry_pub_uri, retry_pub_agent = _maybe_publish_bundle(
        outcome.bundle_dir,
        outcome=outcome,
        cfg=retry_cfg,
        workspace_root=workspace_root,
        catalog_project=catalog_project,
        no_publish=no_publish,
        console=console,
        jsonl_mode=jsonl_mode,
    )
    retry_team_url = _team_url_for_published_run(
        workspace_root=workspace_root,
        agent=retry_pub_agent,
        run_id=outcome.run_id,
        published_uri=retry_pub_uri,
        jsonl_mode=jsonl_mode,
    )

    if console is not None:
        default_runs_root = (
            workspace_root / _paths.ARTIFACTS_DIR / _local_grader.RUNS_SUBDIR
        ).resolve()
        link = outcome.bundle_dir.parent == default_runs_root and eval_run_link(
            workspace_root, outcome.run_id
        )
        if link:
            console.print(f"[bold]View this run in ACC:[/bold] {link}")
        if retry_team_url:
            from rich.markup import escape

            console.print(
                f"[bold]View this run in team ACC:[/bold] {escape(retry_team_url)}"
            )

    if structured:
        _emit_bundle_structured_result(
            bundle_dir=outcome.bundle_dir,
            overall_verdict=outcome.status,
            published_uri=retry_pub_uri,
            team_url=retry_team_url,
        )

    return outcome.exit_code


def _raise_experiment_click_error(exc: CommandError) -> NoReturn:
    if exc.code == "bad_param":
        raise click.UsageError(exc.message) from exc
    raise exc


def _invoke_generate_step(
    *,
    project_root: Path,
    generate_cb: Any,
    dataset: str | None,
    traces_file: str,
    url: str | None,
    mode: str,
    app_name: str,
    concurrency: int | None,
    turn_timeout: float | None = None,
    retries: int | None = None,
    custom_headers: tuple[str, ...],
    directory: Path | None = None,
) -> None:
    # An extension that overrides `eval generate` (a non-ADK framework, say) only
    # gets a say at Click dispatch, which calling the callback would skip -- so
    # inference would silently run the built-in ADK path against its agent.
    from google.agents.cli.extension._overrides import installed_override, run_override

    override = installed_override("eval.generate", project_root=project_root)
    if override is not None:
        # The override is a separate process, so it cannot fall back to the
        # scaffolded dataset the way the built-in callback does.
        resolved_dataset = _paths.resolve_input_dataset(project_root, dataset)
        if not resolved_dataset:
            raise click.ClickException(
                "No --dataset specified and default "
                f"({' or '.join(_paths.DEFAULT_INPUT_DATASETS)}) not found. "
                "Specify --dataset PATH."
            )
        # run_extension_command forces cwd=project root, so a relative --dataset
        # would resolve differently than it does for the built-in.
        argv = [
            "--dataset",
            str(Path(resolved_dataset).resolve()),
            "--output",
            traces_file,
        ]
        if url:
            argv += ["--url", url]
        if _bundle_writer.explicit_cli_app_name(app_name) is not None:
            argv += ["--app-name", app_name]
        if concurrency is not None:
            argv += ["--concurrency", str(concurrency)]
        argv += _bundle_writer.override_eval_args(
            turn_timeout=turn_timeout,
            retries=retries,
        )
        for header in custom_headers:
            argv += ["--header", header]
        extra_env = _bundle_writer.override_eval_env(
            turn_timeout=turn_timeout,
            retries=retries,
        )
        run_override(
            override,
            argv,
            display_path="eval generate",
            cwd=project_root,
            extra_env=extra_env or None,
        )
    else:
        # generate trusts the agent's own .env for GCP config -- project/region are
        # only meaningful for grading (the Eval Service), forwarded below.
        gen_kwargs: dict[str, Any] = {
            "dataset": dataset,
            "output": traces_file,
            "output_format": "legacy",
            "url": url,
            "mode": mode,
            "app_name": app_name,
            "concurrency": concurrency,
            "turn_timeout": turn_timeout,
            "retries": retries,
            "custom_headers": custom_headers,
        }
        if directory is not None:
            gen_kwargs["directory"] = directory
        generate_cb(**gen_kwargs)


@contextlib.contextmanager
def _sigint_guard() -> Iterator[None]:
    """Ensure `SIGINT` raises `KeyboardInterrupt` even if inherited as `SIG_IGN`."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_sigint(_signum: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    previous = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _on_sigint)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def _snapshot_grade_results(grade_dir: Path) -> dict[Path, int]:
    if not grade_dir.is_dir():
        return {}
    out: dict[Path, int] = {}
    for p in grade_dir.glob("results_*.json"):
        with contextlib.suppress(OSError):
            out[p.resolve()] = p.stat().st_mtime_ns
    return out


def _attach_labels_to_new_results(
    *,
    grade_dir: Path,
    before_results: dict[Path, int],
    user_labels: dict[str, str],
) -> None:
    if not grade_dir.is_dir():
        return
    candidates: list[tuple[int, str, Path]] = []
    for p in grade_dir.glob("results_*.json"):
        if p.is_symlink():
            continue
        try:
            resolved = p.resolve()
            mtime_ns = p.stat().st_mtime_ns
        except OSError:
            continue
        if before_results.get(resolved) != mtime_ns:
            candidates.append((mtime_ns, p.name, p))
    if not candidates:
        return
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    target = candidates[0][2]
    try:
        update_run_labels_file(target, set_labels=user_labels, root=grade_dir)
    except click.ClickException as exc:
        logging.warning("Could not attach labels to %s: %s", target, exc.message)


def _resolve_new_result_bundle(
    *,
    project_root: Path,
    grade_dir: Path,
    before_results: dict[Path, int],
) -> tuple[Path | None, NormalizedBundle | None]:
    if not grade_dir.is_dir():
        return None, None
    candidates: list[tuple[int, str, Path]] = []
    for p in grade_dir.glob("results_*.json"):
        try:
            resolved = p.resolve()
            mtime_ns = p.stat().st_mtime_ns
        except OSError:
            continue
        if before_results.get(resolved) != mtime_ns:
            candidates.append((mtime_ns, p.name, resolved))
    if not candidates:
        return None, None
    _, _, chosen = max(candidates)

    agent_name: str | None = project_root.name
    framework: str | None = None
    with contextlib.suppress(Exception):
        cfg = read_project_config(str(project_root))
        if cfg.project_name:
            agent_name = cfg.project_name
        framework = cfg.framework or None

    try:
        bundle = normalize_legacy_result_file(
            chosen,
            repo_root=project_root,
            agent_name=agent_name,
            framework=framework,
        )
    except click.ClickException:
        return chosen, None
    return chosen, bundle
