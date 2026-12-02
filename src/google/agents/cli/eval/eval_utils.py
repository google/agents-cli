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

"""Shared utility functions for agents-cli eval commands."""

import datetime
import enum
import functools
import importlib.util
import json
import logging
import math
import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, assert_never

import backoff
import click
import yaml

from google.agents.cli import _sdk_compat
from google.agents.cli._agent_platform_types import types as vertex_types
from google.agents.cli._output import Console
from google.agents.cli._project import find_nearest_dotenv


class Execution(enum.StrEnum):
    LOCAL = "local"
    REMOTE = "remote"


# The Eval Service in Gemini platform supports only a subset of GCP regions. Default to
# `global` rather than the project deploy region (which may be unsupported);
# the service rejects an unsupported --region.
DEFAULT_EVAL_REGION = "global"


def load_eval_dotenv(start_dir: Path) -> None:
    """Load the nearest ``.env`` at or above ``start_dir`` into ``os.environ``.

    Mirrors the eval runners' ``_load_agent_dotenv``: scoring must see the same
    config the agent uses -- notably the model backend (``GEMINI_API_KEY`` for
    AI Studio, ``GOOGLE_CLOUD_*`` for Gemini platform) needed by local model-calling
    metrics (e.g. an LLM-judge via google-genai). Pre-existing OS env vars win
    (``override=False``), matching ADK's ``load_dotenv_for_agent``.
    """
    from dotenv import load_dotenv

    dotenv_path = find_nearest_dotenv(start_dir)
    if dotenv_path is not None:
        load_dotenv(dotenv_path, override=False)


def resolve_eval_region(region: str | None) -> str:
    """Return the region for Eval Service calls.

    Returns ``region`` if set, otherwise ``global``. The project deploy region
    is not used.
    """
    return region or DEFAULT_EVAL_REGION


# Status codes the eval service's own client retries (_evals_metric_handlers).
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
# How a saturated endpoint surfaces once the wrappers are peeled off. Named
# rather than "any OSError", which would also retry a bad hostname.
_TRANSIENT_ERRORS = (ConnectionError, TimeoutError)
# Attempts are the usual limit; the elapsed budget only catches a metric slow
# enough that retrying it would sit on a pool thread for minutes. Sized so a
# judge taking up to ~20s a call still spends all five attempts, and checked
# between attempts, so a slower one overshoots it by a call.
_METRIC_MAX_TRIES = 5
_METRIC_MAX_ELAPSED_SECONDS = 120.0
# Cap on the sleep between attempts, not on the metric itself.
_RETRY_MAX_WAIT_SECONDS = 8.0


def _is_transient(exc: BaseException | None) -> bool:
    """True for failures worth retrying rather than scoring as an error.

    Both links are walked because google-auth chains the cause while httpcore
    severs it with ``raise ... from None``, leaving it on ``__context__``.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, _TRANSIENT_ERRORS):
            return True
        if _status_of(exc) in _RETRYABLE_STATUS_CODES:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _status_of(exc: BaseException) -> int | None:
    """The HTTP status an exception reports, if it reports one as an int."""
    code = (
        getattr(exc, "code", None)
        or getattr(exc, "status_code", None)
        # requests and httpx keep it on the response they raised for.
        or getattr(getattr(exc, "response", None), "status_code", None)
    )
    return code if isinstance(code, int) else None


def with_transient_retry(fn: Callable[[Any], Any]) -> Callable[[Any], Any]:
    """Retry a local metric's function on transient failures.

    The SDK runs a custom function once and turns any exception into that
    case's result, so a rate-limited judge silently shrinks the scored sample.
    """

    @backoff.on_exception(
        backoff.expo,
        Exception,
        max_value=_RETRY_MAX_WAIT_SECONDS,
        giveup=lambda exc: not _is_transient(exc),
        max_tries=_METRIC_MAX_TRIES,
        max_time=_METRIC_MAX_ELAPSED_SECONDS,
        # Every worker hits the same endpoint, so a fixed schedule re-converges.
        jitter=backoff.full_jitter,
    )
    @functools.wraps(fn)
    def run(instance):
        return fn(instance)

    return run


def _compile_custom_function(source: str, metric_name: str):
    """Compiles a custom_function source string into a local Python callable."""
    namespace: dict = {}
    try:
        exec(compile(source, f"<custom_metric:{metric_name}>", "exec"), namespace)
    except Exception as e:
        raise click.ClickException(
            f"Failed to load custom_function for metric '{metric_name}': {e}"
        ) from e
    evaluate_fn = namespace.get("evaluate")
    if not callable(evaluate_fn):
        raise click.ClickException(
            f"Custom metric '{metric_name}' must define a callable named "
            "'evaluate(instance)' in custom_function."
        )
    return evaluate_fn


def _parse_execution(raw: object, metric_name: str) -> Execution:
    """Validate and return a custom metric's ``execution`` mode."""
    if isinstance(raw, str):
        try:
            return Execution(raw)
        except ValueError:
            pass
    raise click.ClickException(
        f"Custom metric '{metric_name}': invalid 'execution' "
        f"value '{raw}'. Expected one of {[e.value for e in Execution]}."
    )


def _resolve_custom_function_file(
    m_dict: dict,
    metric_name: str,
    config_path: str | None,
    execution: Execution,
) -> None:
    """Resolve a metric's ``custom_function_file`` into ``custom_function``.

    Reads the referenced Python file -- resolved relative to the eval config
    file's directory (absolute paths honored) -- and loads it as a module for
    local execution or inlines its source for ``execution: remote``. Mutates
    ``m_dict``.
    """
    file_ref = m_dict.pop("custom_function_file", None)
    if file_ref is None:
        return
    if "custom_function" in m_dict:
        raise click.ClickException(
            f"Custom metric '{metric_name}': specify either 'custom_function' or "
            "'custom_function_file', not both."
        )
    base_dir = (
        os.path.dirname(os.path.abspath(config_path)) if config_path else os.getcwd()
    )
    path = file_ref if os.path.isabs(file_ref) else os.path.join(base_dir, file_ref)
    if not os.path.isfile(path):
        raise click.ClickException(
            f"Custom metric '{metric_name}': custom_function_file not found: "
            f"{file_ref} (resolved to {path}, relative to the eval config directory)."
        )
    if execution is Execution.REMOTE:
        with open(path, encoding="utf-8") as f:
            m_dict["custom_function"] = f.read()
    elif execution is Execution.LOCAL:
        m_dict["custom_function"] = _load_custom_function_module(path, metric_name)
    else:
        assert_never(execution)


def _load_custom_function_module(path: str, metric_name: str) -> Callable[[Any], Any]:
    """Import ``path`` as a Python module with its directory on ``sys.path`` and return ``evaluate``."""
    safe_name = re.sub(r"\W+", "_", metric_name).strip("_")
    module_name = f"_custom_metric_{safe_name}"
    module_dir = os.path.dirname(path)
    if module_dir not in sys.path:
        sys.path.insert(0, module_dir)
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load module spec from {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    except Exception as e:
        sys.modules.pop(module_name, None)
        raise click.ClickException(
            f"Failed to load custom_function_file for metric '{metric_name}': {e}"
        ) from e
    evaluate_fn = getattr(module, "evaluate", None)
    if not callable(evaluate_fn):
        sys.modules.pop(module_name, None)
        raise click.ClickException(
            f"Custom metric '{metric_name}' must define a callable named "
            "'evaluate(instance)' in custom_function_file."
        )
    return evaluate_fn


def load_eval_config(config_path: str) -> tuple[list[str], dict, dict[str, float]]:
    """Helper to load and validate eval configuration from a JSON/YAML file.

    Returns:
        A tuple of (metrics_to_run, dictionary of custom metric definitions
        mapped by name, per-metric pass thresholds mapped by metric name).
    """
    try:
        with open(config_path, encoding="utf-8") as f:
            content_str = f.read()

        file_extension = os.path.splitext(config_path)[1].lower()
        if file_extension in [".yaml", ".yml"]:
            data = yaml.safe_load(content_str)
        elif file_extension == ".json":
            data = json.loads(content_str)
        else:
            raise click.ClickException(
                f"Unsupported file extension: {file_extension}. Must be .yaml, .yml, or .json"
            )

        if not isinstance(data, dict):
            raise click.ClickException(
                "Configuration file must be a JSON/YAML mapping containing 'custom_metrics' and/or 'metrics_to_run' keys."
            )

        metrics_to_run = data.get("metrics_to_run", [])
        if not isinstance(metrics_to_run, list):
            raise click.ClickException("'metrics_to_run' must be a list of strings.")

        custom_metrics_pool = {}
        raw_custom_list = data.get("custom_metrics", [])
        if not isinstance(raw_custom_list, list):
            raise click.ClickException(
                "'custom_metrics' must be a list of metric objects."
            )

        for m in raw_custom_list:
            if not isinstance(m, dict):
                raise click.ClickException(
                    f"Found non-object item in 'custom_metrics': {m}"
                )
            name = m.get("name")
            if name:
                custom_metrics_pool[name] = m

        thresholds = _parse_thresholds(data.get("thresholds", {}))

        return metrics_to_run, custom_metrics_pool, thresholds

    except click.ClickException:
        raise
    except Exception as e:
        raise click.ClickException(
            f"Failed to load eval configuration from {config_path}"
        ) from e


def _parse_thresholds(raw: object) -> dict[str, float]:
    """Validate the config's ``thresholds`` mapping of metric name to minimum mean score."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise click.ClickException(
            "'thresholds' must map metric names to numbers, e.g. "
            "'thresholds: {final_response_quality: 0.8}'."
        )
    thresholds = {}
    for name, value in raw.items():
        # bool is an int subclass, but `true` is never a meant threshold. NaN
        # compares false to everything, so the metric could never fail.
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            raise click.ClickException(
                f"Threshold for metric '{name}' must be a finite number, got {value!r}."
            )
        thresholds[str(name)] = float(value)
    return thresholds


def _defines_own_metric_body(custom_metric: dict[str, Any]) -> bool:
    """True when a `custom_metrics` entry defines its own judge prompt or function.

    An entry that defines neither is a parameterization of the built-in metric it
    names, not a metric of its own.
    """
    return any(
        key in custom_metric
        for key in (
            "prompt_template",
            "custom_function",
            "custom_function_file",
            "remote_custom_function",
        )
    )


def _is_sdk_computed_metric(name: str) -> bool:
    """True for the computation-based metrics the SDK dispatches on the name itself.

    `_transformers.t_metrics` special-cases `exact_match`, `bleu` and `rouge*`
    ahead of the predefined branch, so they work while being absent from
    `_sdk_compat.supported_predefined_metrics()`.
    """
    lowered = name.lower()
    return lowered in ("exact_match", "bleu") or lowered.startswith("rouge")


def _resolve_predefined_metric_name(name: str) -> str | None:
    """Resolves a built-in metric name to the version the service registers.

    Every predefined name carries a version suffix, so the exact match only fires
    when the caller already wrote one (`final_response_quality_v1`); otherwise the
    bare name is matched against each registered version.
    """
    lowered = name.lower()
    supported = _sdk_compat.supported_predefined_metrics()
    if lowered in supported:
        return lowered
    matches = [
        match
        for match in (
            re.fullmatch(rf"{re.escape(lowered)}_v(\d+)", candidate)
            for candidate in supported
        )
        if match
    ]
    if not matches:
        return None
    # Candidates are already lowercase, so the match is the registered name.
    return max(matches, key=lambda m: int(m.group(1))).group(0)


@dataclass(frozen=True)
class PreparedMetrics:
    """Metrics resolved for one eval run, plus the config's pass thresholds.

    ``local_custom_count`` is the number of custom metrics that will execute
    in-process via a compiled ``custom_function``; ``remote_custom_count`` is
    the number that will run server-side via ``CodeExecutionMetric``.
    """

    metrics: list[Any]
    local_custom_count: int
    remote_custom_count: int
    thresholds: Mapping[str, float]


def prepare_eval_metrics(
    config_path: str | None,
    metrics_str: str | None,
    default_config_path: str | None = None,
    default_metrics: list[str] | None = None,
    console: Console | None = None,
    *,
    resolve_builtin_versions: bool = True,
) -> PreparedMetrics:
    """Loads configuration and resolves/validates metrics to evaluate.

    With ``resolve_builtin_versions`` off, a bare built-in name requested
    without a ``custom_metrics`` entry is passed on as written, and the SDK
    picks its version (v1 for most).
    """
    custom_metrics_pool = {}
    metrics_to_run_list = []
    thresholds: dict[str, float] = {}

    if config_path and os.path.exists(config_path):
        metrics_to_run_list, custom_metrics_pool, thresholds = load_eval_config(
            config_path
        )
    elif config_path and default_config_path and (config_path != default_config_path):
        raise click.ClickException(f"Configuration file not found at {config_path}.")
    elif config_path and not default_config_path:
        raise click.ClickException(f"Configuration file not found at {config_path}.")

    if custom_metrics_pool and console:
        supported = _sdk_compat.supported_predefined_metrics()
        predefined_names = set(supported)
        for p_name in supported:
            base = re.sub(r"_v\d+$", "", p_name)
            predefined_names.add(base)
        overlapping = {
            name
            for name in set(custom_metrics_pool.keys()) & predefined_names
            if _defines_own_metric_body(custom_metrics_pool[name])
            and name.lower() not in supported
        }
        if overlapping:
            logging.warning(
                "Custom metric %s shares name with a built-in evaluation metric. "
                "The custom definition will override the built-in metric.",
                ", ".join(sorted(overlapping)),
            )

    requested_metrics = []
    if metrics_str:
        requested_metrics = [m.strip() for m in metrics_str.split(",") if m.strip()]
    elif metrics_to_run_list:
        requested_metrics = metrics_to_run_list
    elif default_metrics is not None:
        requested_metrics = default_metrics
    else:
        raise click.ClickException(
            "No metrics specified via --metrics, and 'metrics_to_run' is empty or missing from the configuration file."
        )

    metrics = []
    local_custom_count = 0
    remote_custom_count = 0
    for m_name in requested_metrics:
        if m_name in custom_metrics_pool:
            m_dict = dict(custom_metrics_pool[m_name])
            if "rubric_group_name" in m_dict:
                raise click.ClickException(
                    f"Custom metric '{m_name}': 'rubric_group_name' is not "
                    "supported. To grade a case's 'rubric_groups', use a managed "
                    "rubric metric (e.g. 'final_response_quality') and select the "
                    "group with 'metric_spec_parameters.rubric_group_key'. To "
                    "judge with your own 'prompt_template', drop "
                    "'rubric_group_name'."
                )
            resolved_builtin = _resolve_predefined_metric_name(m_name)
            if _defines_own_metric_body(m_dict):
                if m_name.lower() == resolved_builtin:
                    raise click.ClickException(
                        f"Custom metric '{m_name}': that name is reserved by the "
                        "eval service, which would ignore your definition. Rename "
                        f"the metric (e.g. 'my_{m_name}')."
                    )
            elif resolved_builtin is None and not _is_sdk_computed_metric(m_name):
                raise click.ClickException(
                    f"Custom metric '{m_name}': needs a 'prompt_template' or "
                    "'custom_function', unless the name is a built-in metric being "
                    "parameterized. Run 'agents-cli eval metric list' for built-in "
                    "names."
                )
            try:
                execution = _parse_execution(m_dict.pop("execution", "local"), m_name)
                _resolve_custom_function_file(m_dict, m_name, config_path, execution)
                if "custom_function" in m_dict:
                    if execution is Execution.LOCAL:
                        fn_value = m_dict["custom_function"]
                        if isinstance(fn_value, str):
                            fn_value = _compile_custom_function(fn_value, m_name)
                        metrics.append(
                            vertex_types.Metric(
                                name=m_name,
                                custom_function=with_transient_retry(fn_value),
                            )
                        )
                        local_custom_count += 1
                    elif execution is Execution.REMOTE:
                        metrics.append(
                            vertex_types.CodeExecutionMetric.model_validate(m_dict)
                        )
                        remote_custom_count += 1
                    else:
                        assert_never(execution)
                else:
                    if resolved_builtin and not _defines_own_metric_body(m_dict):
                        m_dict["name"] = resolved_builtin
                    metrics.append(vertex_types.LLMMetric.model_validate(m_dict))
            except click.ClickException:
                raise
            except Exception as e:
                raise click.ClickException(
                    f"Failed to validate custom metric '{m_name}': {e}"
                ) from e
        elif resolve_builtin_versions:
            # The SDK pins a bare built-in name to an older version (v1 for
            # most); the versioned name the service registers gets the latest.
            metrics.append(_resolve_predefined_metric_name(m_name) or m_name)
        else:
            metrics.append(m_name)

    return PreparedMetrics(
        metrics=metrics,
        local_custom_count=local_custom_count,
        remote_custom_count=remote_custom_count,
        thresholds=thresholds,
    )


def print_results_table(result: vertex_types.EvaluationResult, console: Console) -> None:
    """Print the evaluation summary as plain, LLM-friendly key/value text.

    Renders one ``metric:`` block per metric with indented ``property: value``
    lines (no box-drawing) so the output is easy for both humans and coding
    agents to parse from captured CLI output.
    """
    console.print("\n[bold]Evaluation Summary[/bold]")

    metrics_list = getattr(result, "summary_metrics", None)
    if not metrics_list:
        console.print("  (no summary metrics returned)\n")
        return

    if not isinstance(metrics_list, list):
        metrics_list = [metrics_list]

    for metric_result in metrics_list:
        if not metric_result:
            continue

        m_dict = metric_result.model_dump()
        metric_name = m_dict.pop("metric_name", "Unknown")
        console.print(f"\n{metric_name}:", markup=False)

        for key, value in m_dict.items():
            if value is None:
                continue
            formatted_value = f"{value:.4f}" if isinstance(value, float) else str(value)
            console.print(f"  {key}: {formatted_value}", markup=False)

    console.print("")


@dataclass(frozen=True)
class SavedArtifacts:
    """Absolute paths of the results one save wrote."""

    json_path: str
    # None when the HTML report could not be written.
    html_path: str | None

    @property
    def report_path(self) -> str:
        """The report to open: the HTML file, or the JSON file without one."""
        return self.html_path or self.json_path


def save_evaluation_artifacts(
    result: vertex_types.EvaluationResult, output_dir: str, console: Console
) -> SavedArtifacts:
    """Creates the artifacts directory and saves JSON/HTML results."""
    os.makedirs(output_dir, exist_ok=True)

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = os.path.abspath(os.path.join(output_dir, f"results_{timestamp}"))
    saved = _write_artifacts(result, f"{stem}.json", f"{stem}.html")
    console.print(f"[green]Saved full results to {saved.json_path}[/green]")
    if saved.html_path:
        console.print(f"[green]Saved HTML results to {saved.html_path}[/green]")
    return saved


def rewrite_evaluation_artifacts(
    result: vertex_types.EvaluationResult, saved: SavedArtifacts
) -> SavedArtifacts:
    """Overwrite the files of an earlier save with an updated result."""
    stem = os.path.splitext(saved.json_path)[0]
    return _write_artifacts(result, saved.json_path, f"{stem}.html")


def _write_artifacts(
    result: vertex_types.EvaluationResult, json_path: str, html_path: str
) -> SavedArtifacts:
    dumpable = result.model_dump(mode="json")
    metadata_dataset = []
    try:
        for evaluation_dataset in result.evaluation_dataset or []:
            rows = _sdk_compat.dataset_rows(evaluation_dataset)
            metadata_dataset.extend(rows)
    except Exception as e:
        logging.warning("Could not extract dataset metadata: %s", e)

    if not dumpable.get("metadata"):
        dumpable["metadata"] = {}
    dumpable["metadata"]["dataset"] = metadata_dataset

    # Dump results to json
    try:
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(dumpable, f, indent=2)
    except Exception as dump_err:
        raise click.ClickException("Failed to dump full results to json.") from dump_err

    # Dump HTML results
    try:
        html_content = _sdk_compat.evaluation_html(json.dumps(dumpable))

        if html_content:
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(str(html_content))
            return SavedArtifacts(json_path=json_path, html_path=html_path)
        logging.warning("Could not generate HTML results (JSON results were saved).")
    except Exception as e:
        logging.warning("Failed to save HTML results: %s (JSON results were saved).", e)
    return SavedArtifacts(json_path=json_path, html_path=None)
