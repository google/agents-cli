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

from __future__ import annotations

import datetime
import enum
import functools
import importlib.util
import itertools
import json
import logging
import math
import os
import re
import statistics
import sys
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, assert_never

import backoff
import click

from google.agents.cli import _sdk_compat
from google.agents.cli._agent_platform_types import types as vertex_types
from google.agents.cli._output import Console
from google.agents.cli._project import (
    DEFAULT_FRAMEWORK,
    ProjectConfig,
    find_nearest_dotenv,
    read_project_config,
)
from google.agents.cli.eval import _config
from google.agents.cli.eval._run_model import is_no_applicable_rubric_message


def require_adk_project(
    command: str,
    *,
    cfg: ProjectConfig | None = None,
    python_only: bool = False,
) -> None:
    """Reject ADK-only eval commands when the resolved project uses another framework."""
    resolved = cfg if cfg is not None else read_project_config()
    if resolved.framework != DEFAULT_FRAMEWORK:
        raise click.ClickException(
            f"`agents-cli {command}` requires a Google ADK project "
            f"(found framework {resolved.framework!r}). Edit datasets under "
            "tests/eval/datasets/ and run `agents-cli eval dataset list|show` or "
            "`agents-cli eval run` instead."
        )
    if python_only and (resolved.language or "").strip().lower() != "python":
        raise click.ClickException(
            f"`agents-cli {command}` requires a Python Google ADK project "
            f"(found language {resolved.language!r})."
        )


class Execution(enum.StrEnum):
    LOCAL = "local"
    REMOTE = "remote"


MetricDirection = Literal["higher", "lower"]
VALID_METRIC_DIRECTIONS: tuple[MetricDirection, ...] = ("higher", "lower")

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


# Explanation stored on a legacy EvalCaseMetricResult when Vertex reports
# that no rubrics applied to the evaluated instance (not an eval error).
NOT_APPLICABLE_EXPLANATION = "Not applicable: no applicable rubrics for this instance."

_NO_RUBRICS_FOUND_TEXT = "no rubrics found for evaluation"
_NO_RUBRIC_APPLIED_TEXT = "no rubric applied to this instance"


def _collect_error_strings(value: Any, out: list[str]) -> None:
    """Recursively collect text fields from an APIError details payload."""
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, Mapping):
        for v in value.values():
            _collect_error_strings(v, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_error_strings(item, out)


def is_no_applicable_rubric_error(exc: BaseException) -> bool:
    """True when an exception is one of Vertex's 'no applicable rubric' responses."""
    code = _status_of(exc)
    if code not in (400, 500):
        return False

    status = getattr(exc, "status", None)
    details = getattr(exc, "details", None)
    if status is None and isinstance(details, Mapping):
        err_obj = details.get("error")
        status = details.get("status") or (
            err_obj.get("status") if isinstance(err_obj, Mapping) else None
        )
    status_upper = status.upper() if isinstance(status, str) else None

    parts: list[str] = []
    msg = getattr(exc, "message", None)
    if isinstance(msg, str):
        parts.append(msg)
    if details is not None:
        _collect_error_strings(details, parts)
    parts.append(str(exc))
    lowered = "\n".join(parts).lower()

    if code == 500 and (status_upper is None or status_upper == "INTERNAL"):
        return _NO_RUBRICS_FOUND_TEXT in lowered
    if code == 400 and (status_upper is None or status_upper == "FAILED_PRECONDITION"):
        return _NO_RUBRIC_APPLIED_TEXT in lowered
    return False


def _is_transient(exc: BaseException | None) -> bool:
    """True for failures worth retrying rather than scoring as an error.

    Both links are walked because google-auth chains the cause while httpcore
    severs it with ``raise ... from None``, leaving it on ``__context__``.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if is_no_applicable_rubric_error(exc):
            return False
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
    return code if isinstance(code, int) and not isinstance(code, bool) else None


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


_CUSTOM_MODULE_COUNTER = itertools.count(1)


def _compile_custom_function(
    source: str,
    metric_name: str,
    *,
    source_path: str | None = None,
):
    """Compiles a custom_function source string into a local Python callable.

    Executes the source in a real `types.ModuleType` registered in `sys.modules`
    before `exec` so `from __future__ import annotations`, Pydantic forward
    references, `typing.get_type_hints`, and dataclasses resolve module globals
    both at load time and lazily inside `evaluate(instance)`.
    """
    safe_name = re.sub(r"[^0-9a-zA-Z_]+", "_", metric_name).strip("_") or "metric"
    module_name = f"_agents_cli_custom_metric_{safe_name}_{next(_CUSTOM_MODULE_COUNTER)}"
    filename = source_path or f"<custom_metric:{metric_name}>"
    module = types.ModuleType(module_name)
    module.__file__ = filename
    sys.modules[module_name] = module
    try:
        exec(compile(source, filename, "exec"), module.__dict__)
    except Exception as e:
        sys.modules.pop(module_name, None)
        raise click.ClickException(
            f"Failed to load custom_function for metric '{metric_name}': {e}"
        ) from e
    evaluate_fn = getattr(module, "evaluate", None)
    if not callable(evaluate_fn):
        sys.modules.pop(module_name, None)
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
    execution: Execution | None = None,
) -> str | None:
    """Resolve a metric's ``custom_function_file`` into ``custom_function``.

    Reads the referenced Python file -- resolved relative to the eval config
    file's directory (absolute paths honored) -- and loads it as a module for
    ``execution: local`` or inlines its source for ``execution: remote`` (or
    when ``execution`` is omitted by a caller that compiles inline). Mutates
    ``m_dict`` and returns the resolved file path (or ``None`` when no file was
    referenced).
    """
    file_ref = m_dict.pop("custom_function_file", None)
    if file_ref is None:
        return None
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
    if execution is Execution.LOCAL:
        m_dict["custom_function"] = _load_custom_function_module(path, metric_name)
    elif execution is Execution.REMOTE or execution is None:
        with open(path, encoding="utf-8") as f:
            m_dict["custom_function"] = f.read()
    else:
        assert_never(execution)
    return path


def _load_custom_function_module(path: str, metric_name: str) -> Callable[[Any], Any]:
    """Import ``path`` as a Python module with its directory on ``sys.path`` and return ``evaluate``."""
    safe_name = re.sub(r"\W+", "_", metric_name).strip("_") or "metric"
    module_name = f"_custom_metric_{safe_name}_{next(_CUSTOM_MODULE_COUNTER)}"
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


def _load_eval_config_full(
    config_path: str,
) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, float]]:
    """Load `metrics_to_run`, `custom_metrics`, and optional top-level `thresholds` via `eval._config`."""
    try:
        loaded = _config.load_eval_config_file(Path(config_path), reject_deferred=False)
    except click.UsageError as exc:
        # Preserve ClickException (exit code 1) for callers.
        raise click.ClickException(exc.message) from exc
    return (
        list(loaded.metrics_to_run),
        dict(loaded.custom_metrics),
        dict(loaded.thresholds),
    )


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


# Run-Bundle-only local efficiency metrics (computed from ATIF trajectories).
# The legacy Vertex Eval Service does not know these names; skip them with a
# notice when grading legacy traces so fresh scaffold configs work in both modes.
_RUN_BUNDLE_ONLY_EFFICIENCY_METRICS: frozenset[str] = frozenset(
    {
        "token_usage",
        "token_usage_v1",
        "token_count",
        "invocation_duration",
        "invocation_duration_v1",
        "duration_seconds",
        "tool_call_count",
        "tool_call_count_v1",
        "inference_call_count",
        "inference_call_count_v1",
        "model_call_count",
    }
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
    # Vertex's `tool_use_quality_v2` spec currently fails template rendering
    # (`Variable tool_usage is required but not provided`) even when `agent_data`
    # carries tool calls, whereas `v1` extracts tool usage cleanly. Keep explicit
    # `tool_use_quality_v2` reachable above and pin bare `TOOL_USE_QUALITY` to v1.
    if lowered == "tool_use_quality" and "tool_use_quality_v1" in supported:
        return "tool_use_quality_v1"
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


def _parse_metric_direction(raw: Any, metric_name: str) -> MetricDirection:
    if raw is None:
        return "higher"
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered == "higher":
            return "higher"
        if lowered == "lower":
            return "lower"
    raise click.ClickException(
        f"Custom metric '{metric_name}': invalid 'direction' value {raw!r}. "
        f"Expected one of {list(VALID_METRIC_DIRECTIONS)}."
    )


def _parse_metric_kind(raw: Any, metric_name: str) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in ("code", "llm_judge"):
            return lowered
    raise click.ClickException(
        f"Custom metric '{metric_name}': invalid 'kind' value {raw!r}. "
        "Expected 'code' or 'llm_judge'."
    )


def _parse_metric_scale(raw: Any, metric_name: str) -> tuple[float, float] | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        lo, hi = raw
        if (
            isinstance(lo, (int, float))
            and not isinstance(lo, bool)
            and isinstance(hi, (int, float))
            and not isinstance(hi, bool)
            and math.isfinite(float(lo))
            and math.isfinite(float(hi))
            and float(hi) > float(lo)
        ):
            return (float(lo), float(hi))
    raise click.ClickException(
        f"Custom metric '{metric_name}': invalid 'scale' value {raw!r}. "
        "Expected a 2-number [min, max] list with max > min."
    )


@dataclass(frozen=True)
class PreparedMetrics:
    """Metrics resolved for one eval run, plus thresholds and grading metadata."""

    metrics: list[Any]
    local_custom_count: int
    remote_custom_count: int
    thresholds: Mapping[str, float]
    grading_metrics: list[dict[str, Any]]


def prepare_eval_metrics(
    config_path: str | None,
    metrics_str: str | None,
    default_config_path: str | None = None,
    default_metrics: list[str] | None = None,
    console: Console | None = None,
    *,
    resolve_builtin_versions: bool = True,
) -> tuple[list[Any], int, int]:
    """Loads configuration and resolves/validates metrics to evaluate.

    Returns:
        A tuple of (metrics, local_custom_count, remote_custom_count).
        ``local_custom_count`` is the number of custom metrics that will
        execute in-process via a compiled ``custom_function``;
        ``remote_custom_count`` is the number that will run server-side
        via ``CodeExecutionMetric``.
    """
    prepared = prepare_eval_metrics_full(
        config_path=config_path,
        metrics_str=metrics_str,
        default_config_path=default_config_path,
        default_metrics=default_metrics,
        console=console,
        resolve_builtin_versions=resolve_builtin_versions,
    )
    return (
        prepared.metrics,
        prepared.local_custom_count,
        prepared.remote_custom_count,
    )


def prepare_eval_metrics_with_grading(
    config_path: str | None,
    metrics_str: str | None,
    default_config_path: str | None = None,
    default_metrics: list[str] | None = None,
    console: Console | None = None,
    *,
    resolve_builtin_versions: bool = True,
) -> tuple[list[Any], int, int, list[dict[str, Any]]]:
    """Loads configuration and resolves metrics plus ordered RFC `grading.metrics[]` metadata."""
    prepared = prepare_eval_metrics_full(
        config_path=config_path,
        metrics_str=metrics_str,
        default_config_path=default_config_path,
        default_metrics=default_metrics,
        console=console,
        resolve_builtin_versions=resolve_builtin_versions,
    )
    return (
        prepared.metrics,
        prepared.local_custom_count,
        prepared.remote_custom_count,
        prepared.grading_metrics,
    )


def prepare_eval_metrics_full(
    config_path: str | None,
    metrics_str: str | None,
    default_config_path: str | None = None,
    default_metrics: list[str] | None = None,
    console: Console | None = None,
    *,
    resolve_builtin_versions: bool = True,
) -> PreparedMetrics:
    """Loads configuration and resolves metrics, thresholds, and RFC grading metadata.

    With ``resolve_builtin_versions`` off, a bare built-in name requested
    without a ``custom_metrics`` entry is passed on as written, and the SDK
    picks its version (v1 for most).
    """
    custom_metrics_pool = {}
    metrics_to_run_list = []
    top_level_thresholds: dict[str, float] = {}

    if config_path and os.path.exists(config_path):
        metrics_to_run_list, custom_metrics_pool, top_level_thresholds = (
            _load_eval_config_full(config_path)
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
    grading_metrics: list[dict[str, Any]] = []
    skipped_bundle_only: list[str] = []
    local_custom_count = 0
    remote_custom_count = 0
    for m_name in requested_metrics:
        if m_name in custom_metrics_pool:
            m_dict = dict(custom_metrics_pool[m_name])
            direction = _parse_metric_direction(m_dict.pop("direction", None), m_name)
            explicit_kind = _parse_metric_kind(m_dict.pop("kind", None), m_name)
            parsed_scale = _parse_metric_scale(m_dict.pop("scale", None), m_name)
            raw_thr = m_dict.pop("threshold", None)
            threshold = (
                float(raw_thr)
                if isinstance(raw_thr, (int, float)) and not isinstance(raw_thr, bool)
                else top_level_thresholds.get(m_name)
            )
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
                source_path = _resolve_custom_function_file(
                    m_dict, m_name, config_path, execution
                )
                if "custom_function" in m_dict:
                    if execution is Execution.LOCAL:
                        fn_value = m_dict["custom_function"]
                        if isinstance(fn_value, str):
                            fn_value = _compile_custom_function(
                                fn_value, m_name, source_path=source_path
                            )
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
                    # Local custom_function entries can be LLM judges (e.g. response_quality.py),
                    # so only tag `kind: code` when executed remotely or explicitly declared.
                    entry: dict[str, Any] = {
                        "name": m_name,
                        "direction": direction,
                    }
                    inferred_kind = explicit_kind or (
                        "code" if execution is Execution.REMOTE else None
                    )
                    if inferred_kind is not None:
                        entry["kind"] = inferred_kind
                else:
                    recorded_name = m_name
                    if resolved_builtin and not _defines_own_metric_body(m_dict):
                        m_dict["name"] = resolved_builtin
                        recorded_name = resolved_builtin
                    metrics.append(vertex_types.LLMMetric.model_validate(m_dict))
                    entry = {
                        "name": recorded_name,
                        "kind": explicit_kind
                        or (
                            "code"
                            if _is_sdk_computed_metric(recorded_name)
                            else "llm_judge"
                        ),
                        "direction": direction,
                    }
                if threshold is not None:
                    entry["threshold"] = threshold
                if parsed_scale is not None:
                    entry["scale"] = [parsed_scale[0], parsed_scale[1]]
                grading_metrics.append(entry)
            except click.ClickException:
                raise
            except Exception as e:
                raise click.ClickException(
                    f"Failed to validate custom metric '{m_name}': {e}"
                ) from e
        else:
            if m_name.lower() in _RUN_BUNDLE_ONLY_EFFICIENCY_METRICS:
                skipped_bundle_only.append(m_name)
                continue
            resolved_name = (
                (_resolve_predefined_metric_name(m_name) or m_name)
                if resolve_builtin_versions
                else m_name
            )
            metrics.append(resolved_name)
            entry = {
                "name": resolved_name,
                "kind": "code" if _is_sdk_computed_metric(resolved_name) else "llm_judge",
                "direction": "higher",
            }
            if m_name in top_level_thresholds:
                entry["threshold"] = top_level_thresholds[m_name]
            elif resolved_name in top_level_thresholds:
                entry["threshold"] = top_level_thresholds[resolved_name]
            grading_metrics.append(entry)

    if skipped_bundle_only:
        skipped_csv = ", ".join(skipped_bundle_only)
        if not metrics:
            raise click.UsageError(
                f"Metric(s) {skipped_csv} are Run Bundle efficiency metrics and "
                "cannot run in legacy mode; omit --format legacy or pass a "
                "legacy-compatible metric."
            )
        msg = (
            f"Skipping Run Bundle efficiency metric(s) in legacy mode: "
            f"{skipped_csv} (omit --format legacy to record them)."
        )
        if console is not None:
            console.print(f"[dim]{msg}[/dim]", markup=True)
        else:
            logging.info("%s", msg)

    # Combine top-level thresholds with any per-metric `threshold:` declared inside custom_metrics.
    effective_thresholds = dict(top_level_thresholds)
    for gm in grading_metrics:
        if "threshold" in gm and gm["name"] not in effective_thresholds:
            effective_thresholds[gm["name"]] = float(gm["threshold"])

    return PreparedMetrics(
        metrics=metrics,
        local_custom_count=local_custom_count,
        remote_custom_count=remote_custom_count,
        thresholds=effective_thresholds,
        grading_metrics=grading_metrics,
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


def _reconcile_grading_metrics(
    grading_metrics: Sequence[Mapping[str, Any]],
    dumpable: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Keep config order in `grading.metrics[]`, matching SDK versioned metric names when emitted."""
    observed: list[str] = []
    seen_obs: set[str] = set()
    for sm in dumpable.get("summary_metrics") or []:
        if isinstance(sm, Mapping):
            nm = sm.get("metric_name")
            if isinstance(nm, str) and nm and nm not in seen_obs:
                seen_obs.add(nm)
                observed.append(nm)
    raw_case_results = dumpable.get("eval_case_results")
    if isinstance(raw_case_results, list):
        for case_res in raw_case_results:
            if not isinstance(case_res, Mapping):
                continue
            for cand in case_res.get("response_candidate_results") or []:
                if not isinstance(cand, Mapping):
                    continue
                m_res = cand.get("metric_results")
                if isinstance(m_res, Mapping):
                    for nm in m_res:
                        if isinstance(nm, str) and nm and nm not in seen_obs:
                            seen_obs.add(nm)
                            observed.append(nm)

    reconciled: list[dict[str, Any]] = []
    emitted: set[str] = set()
    for item in grading_metrics:
        raw_name = item.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            continue
        resolved = raw_name
        if resolved not in seen_obs:
            # Map built-in name (unversioned or differently versioned) to the SDK's observed versioned key.
            base_name = re.sub(r"_v\d+$", "", raw_name, flags=re.IGNORECASE)
            pattern = re.compile(rf"^{re.escape(base_name)}_v\d+$", re.IGNORECASE)
            match = next(
                (obs for obs in observed if obs not in emitted and pattern.match(obs)),
                None,
            )
            if match is not None:
                resolved = match
        if resolved in emitted:
            continue
        emitted.add(resolved)
        entry = dict(item)
        entry["name"] = resolved
        reconciled.append(entry)
    return reconciled


def is_not_applicable_metric_result(metric_result: Any) -> bool:
    """True when a legacy EvalCaseMetricResult (or dumped dict) is not applicable."""
    if isinstance(metric_result, Mapping):
        if metric_result.get("score") is not None:
            return False
        if metric_result.get("not_applicable") is True:
            return True
        err = metric_result.get("error_message")
        if isinstance(err, str) and is_no_applicable_rubric_message(err):
            return True
        expl = metric_result.get("explanation")
        return err is None and expl == NOT_APPLICABLE_EXPLANATION

    if getattr(metric_result, "score", None) is not None:
        return False
    err = getattr(metric_result, "error_message", None)
    if isinstance(err, str) and is_no_applicable_rubric_message(err):
        return True
    expl = getattr(metric_result, "explanation", None)
    return err is None and expl == NOT_APPLICABLE_EXPLANATION


def normalize_not_applicable_results(
    result: vertex_types.EvaluationResult,
) -> vertex_types.EvaluationResult:
    """Record 'no applicable rubric' cases as not applicable rather than errors.

    The SDK's ``_default_aggregate_scores`` counts every ``score is None`` case
    in ``num_cases_error``. This converts matching cases to not-applicable and
    recomputes each affected metric's summary so N/A cases are excluded from
    both ``mean_score`` and ``num_cases_error``.
    """
    case_results = getattr(result, "eval_case_results", None)
    if not isinstance(case_results, (list, tuple)):
        return result

    na_counts: dict[str, int] = {}
    error_counts: dict[str, int] = {}
    valid_scores: dict[str, list[float]] = {}

    for case_res in case_results:
        candidates = getattr(case_res, "response_candidate_results", None)
        if not isinstance(candidates, (list, tuple)):
            continue
        for cand in candidates:
            m_results = getattr(cand, "metric_results", None)
            if not isinstance(m_results, Mapping):
                continue
            for m_name, m_res in m_results.items():
                if not isinstance(m_name, str) or m_res is None:
                    continue
                if is_not_applicable_metric_result(m_res):
                    m_res.score = None
                    m_res.error_message = None
                    m_res.explanation = NOT_APPLICABLE_EXPLANATION
                    na_counts[m_name] = na_counts.get(m_name, 0) + 1
                elif (
                    getattr(m_res, "error_message", None) is None
                    and getattr(m_res, "score", None) is not None
                ):
                    try:
                        valid_scores.setdefault(m_name, []).append(float(m_res.score))
                    except (TypeError, ValueError):
                        error_counts[m_name] = error_counts.get(m_name, 0) + 1
                else:
                    error_counts[m_name] = error_counts.get(m_name, 0) + 1

    if not na_counts:
        return result

    summary_metrics = getattr(result, "summary_metrics", None)
    if not isinstance(summary_metrics, (list, tuple)):
        return result

    for sm in summary_metrics:
        m_name = getattr(sm, "metric_name", None)
        if not isinstance(m_name, str) or m_name not in na_counts:
            continue
        scores = valid_scores.get(m_name, [])
        na = na_counts[m_name]
        errs = error_counts.get(m_name, 0)
        sm.num_cases_valid = len(scores)
        sm.num_cases_error = errs
        sm.num_cases_not_applicable = na  # type: ignore[attr-defined]
        if scores:
            sm.mean_score = statistics.mean(scores)
            sm.stdev_score = statistics.stdev(scores) if len(scores) > 1 else None
            if sm.pass_rate is not None:
                sm.pass_rate = sum(1 for s in scores if s == 1.0) / len(scores)
        else:
            sm.mean_score = None
            sm.stdev_score = None
            sm.pass_rate = None

    return result


def mark_not_applicable_in_dump(dumpable: Mapping[str, Any]) -> None:
    """Tag not-applicable metric entries in a dumped EvaluationResult dict."""
    case_results = dumpable.get("eval_case_results")
    if not isinstance(case_results, list):
        return
    for case_res in case_results:
        if not isinstance(case_res, Mapping):
            continue
        candidates = case_res.get("response_candidate_results")
        if not isinstance(candidates, list):
            continue
        for cand in candidates:
            if not isinstance(cand, Mapping):
                continue
            m_results = cand.get("metric_results")
            if not isinstance(m_results, Mapping):
                continue
            for m_val in m_results.values():
                if isinstance(m_val, dict) and is_not_applicable_metric_result(m_val):
                    m_val["not_applicable"] = True


def save_evaluation_artifacts(
    result: vertex_types.EvaluationResult,
    output_dir: str,
    console: Console,
    *,
    grading_metrics: Sequence[Mapping[str, Any]] | None = None,
    dataset_id: str | None = None,
    dataset_name: str | None = None,
    dataset_version: str | None = None,
) -> Path:
    """Creates the artifacts directory and saves the JSON results; ACC renders them."""
    os.makedirs(output_dir, exist_ok=True)

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = Path(
        os.path.abspath(os.path.join(output_dir, f"results_{timestamp}.json"))
    )
    _write_evaluation_json(
        result,
        json_path,
        grading_metrics=grading_metrics,
        dataset_id=dataset_id,
        dataset_name=dataset_name,
        dataset_version=dataset_version,
    )
    console.print(f"[green]Saved full results to {json_path}[/green]")
    return json_path


def rewrite_evaluation_artifacts(
    result: vertex_types.EvaluationResult,
    json_path: Path,
    *,
    grading_metrics: Sequence[Mapping[str, Any]] | None = None,
    dataset_id: str | None = None,
    dataset_name: str | None = None,
    dataset_version: str | None = None,
) -> Path:
    """Overwrite an earlier saved JSON artifact with an updated result (e.g. filled pass_rates)."""
    _write_evaluation_json(
        result,
        json_path,
        grading_metrics=grading_metrics,
        dataset_id=dataset_id,
        dataset_name=dataset_name,
        dataset_version=dataset_version,
    )
    return json_path


def _write_evaluation_json(
    result: vertex_types.EvaluationResult,
    json_path: Path,
    *,
    grading_metrics: Sequence[Mapping[str, Any]] | None = None,
    dataset_id: str | None = None,
    dataset_name: str | None = None,
    dataset_version: str | None = None,
) -> None:
    dumpable = result.model_dump(mode="json")
    mark_not_applicable_in_dump(dumpable)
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

    # The SDK's case results carry only an index into evaluation_dataset[0]; keep its IDs for readers.
    datasets = result.evaluation_dataset or []
    case_ids = (
        [c.eval_case_id for c in (datasets[0].eval_cases or [])] if datasets else []
    )
    raw_case_results = dumpable.get("eval_case_results")
    if isinstance(raw_case_results, list):
        for case_res in raw_case_results:
            if not isinstance(case_res, dict):
                continue
            idx = case_res.get("eval_case_index")
            if isinstance(idx, int) and 0 <= idx < len(case_ids) and case_ids[idx]:
                case_res["eval_case_id"] = case_ids[idx]

    # Store dataset identity under top-level `grading` (which old and new `eval analyze` drop)
    # rather than `metadata`, whose SDK model forbids extra fields like `dataset_version`.
    grading_block: dict[str, Any] = {}
    if grading_metrics:
        reconciled = _reconcile_grading_metrics(grading_metrics, dumpable)
        if reconciled:
            grading_block["metrics"] = reconciled
    if dataset_id or dataset_name or dataset_version:
        ds_block: dict[str, Any] = {}
        if dataset_id:
            ds_block["id"] = dataset_id
        eff_name = dataset_name or dataset_id
        if eff_name:
            ds_block["name"] = eff_name
        if dataset_version:
            ds_block["version"] = dataset_version
        grading_block["dataset"] = ds_block
    if grading_block:
        dumpable["grading"] = grading_block

    # Dump results to json
    try:
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(dumpable, f, indent=2)
    except Exception as dump_err:
        raise click.ClickException("Failed to dump full results to json.") from dump_err
