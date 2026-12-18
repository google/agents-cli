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

"""Thin ADK `test_config.json` and agents-cli eval config loader.

Supports the core 20% of ADK's `EvalConfig` (`criteria`, `multi_run_config`,
`parallelism`) alongside agents-cli YAML/JSON configs (`metrics_to_run`,
`thresholds`, `multi_trial_config`), and fails fast with exit code 2
(`click.UsageError`) on deferred in-process/simulator/live fields so users
never get silent partial behavior.
"""

from __future__ import annotations

import ast
import json
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import click
import yaml

from google.agents.cli._output import configure_logging

logger = logging.getLogger(__name__)

_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

log_level_option = click.option(
    "--log-level",
    "log_level",
    type=click.Choice(_VALID_LOG_LEVELS, case_sensitive=False),
    default=None,
    help="Set CLI log verbosity (DEBUG, INFO, WARNING, ERROR, CRITICAL).",
)


def apply_log_level(log_level: str | None) -> None:
    """Apply an explicit `--log-level` override to CLI logging."""
    if not log_level:
        return
    level = getattr(logging, log_level.upper(), None)
    if isinstance(level, int):
        configure_logging(level)


ConfigFormat = Literal["adk_eval_config", "agents_cli_config"]

_TRIAL_COUNT_KEYS = ("num_runs", "numRuns", "trials_per_case", "trialsPerCase")

# Canonical repo eval config search order: Python (`tests/eval`), Go (`eval`),
# then repo root (`eval_config.yaml`).
DEFAULT_EVAL_CONFIGS: tuple[str, ...] = (
    "tests/eval/eval_config.yaml",
    "eval/eval_config.yaml",
    "eval_config.yaml",
)


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        fval = float(value)
        if math.isfinite(fval):
            return fval
    return None


@dataclass(frozen=True)
class LoadedEvalConfig:
    """Normalized eval configuration for Run Bundle inference and grading."""

    metrics: dict[str, dict[str, Any] | None] | None
    multi_trial_config: dict[str, Any] | None
    trials: int | None
    concurrency: int | None
    source_format: ConfigFormat
    custom_metrics: dict[str, dict[str, Any]] = field(default_factory=dict)
    config_path: Path | None = None
    thresholds: dict[str, float] = field(default_factory=dict)
    metrics_to_run: tuple[str, ...] = ()
    user_simulator_config: dict[str, Any] | None = None


def _get(mapping: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def peek_is_adk_eval_config(path: Path) -> bool:
    """Best-effort check whether `path` is an ADK `test_config.json`."""
    if not path.is_file() or path.suffix.lower() != ".json":
        return False
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(parsed, Mapping):
        return False
    return any(
        key in parsed
        for key in (
            "criteria",
            "multi_run_config",
            "multiRunConfig",
            "user_simulator_config",
            "userSimulatorConfig",
            "live_model_config",
            "liveModelConfig",
        )
    )


def discover_repo_eval_config(workspace_root: Path) -> Path | None:
    """Locate a repo eval config file under `workspace_root` using `DEFAULT_EVAL_CONFIGS`."""
    for rel in DEFAULT_EVAL_CONFIGS:
        candidate = workspace_root / rel
        if candidate.is_file():
            return candidate
    return None


def discover_eval_config(
    dataset_paths: Sequence[Path],
    workspace_root: Path,
    *,
    has_explicit_metrics: bool = False,
) -> Path | None:
    """Auto-discover a sibling `test_config.json` or repo `eval_config.yaml`.

    Checks sibling `test_config.json` next to each dataset first (matching ADK's
    eval layout), then falls back to `DEFAULT_EVAL_CONFIGS` under `workspace_root`.
    For ADK `*.evalset.json` datasets without explicit `--metrics`, repo YAML
    configs with legacy `custom_metrics` are skipped so bare ADK evalsets keep
    ADK's default metrics.
    """
    from google.agents.cli.eval._dataset_catalog import peek_is_adk_evalset

    seen_dirs: set[Path] = set()
    for ds_path in dataset_paths:
        parent = ds_path.resolve().parent
        if parent in seen_dirs:
            continue
        seen_dirs.add(parent)
        sibling = parent / "test_config.json"
        if peek_is_adk_eval_config(sibling):
            return sibling

    has_adk_evalset = any(peek_is_adk_evalset(ds_path) for ds_path in dataset_paths)
    for rel in DEFAULT_EVAL_CONFIGS:
        candidate = workspace_root / rel
        if not candidate.is_file():
            continue
        if (
            has_adk_evalset
            and not has_explicit_metrics
            and _yaml_has_legacy_custom_metrics(candidate)
        ):
            continue
        return candidate

    return None


def _yaml_has_legacy_custom_metrics(path: Path) -> bool:
    try:
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return False
    if not isinstance(parsed, Mapping):
        return False
    custom = parsed.get("custom_metrics") or parsed.get("customMetrics")
    return bool(custom)


def _reject_deferred_adk_fields(doc: Mapping[str, Any], config_path: Path) -> None:
    if _get(doc, "live_model_config", "liveModelConfig") is not None:
        raise click.UsageError(
            f"{config_path}: 'live_model_config' is not supported in Run Bundle "
            "HTTP replay mode yet. Use `--mode adk_live --format legacy` or "
            "`adk eval --in-process` for live agents."
        )
    custom = _get(doc, "custom_metrics", "customMetrics")
    if isinstance(custom, Mapping) and custom:
        raise click.UsageError(
            f"{config_path}: ADK Python dotted-path 'custom_metrics' require "
            "in-process execution and are not yet supported in HTTP replay mode."
        )


def detect_python_reset_data_hook(agent_dir: Path | None) -> Path | None:
    """Detect a top-level `reset_data` hook in a Python ADK agent folder via AST.

    Inspects `agent.py` (and `__init__.py` when present) without importing or
    executing user code. Returns the file defining `reset_data`, or `None`.
    """
    if agent_dir is None or not agent_dir.is_dir():
        return None
    for filename in ("agent.py", "__init__.py"):
        candidate = agent_dir / filename
        if not candidate.is_file() or candidate.is_symlink():
            continue
        try:
            source = candidate.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(candidate))
        except (OSError, SyntaxError, ValueError):
            continue
        if _module_defines_reset_data(tree):
            return candidate
    return None


def _module_defines_reset_data(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "reset_data":
                return True
        elif isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Constant) and node.value.value is None:
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "reset_data":
                    return True
        elif isinstance(node, ast.AnnAssign):
            if (
                node.value is not None
                and not (
                    isinstance(node.value, ast.Constant) and node.value.value is None
                )
                and isinstance(node.target, ast.Name)
                and node.target.id == "reset_data"
            ):
                return True
        elif isinstance(node, (ast.ImportFrom, ast.Import)):
            for alias in node.names:
                bound = alias.asname or alias.name
                if bound == "reset_data":
                    return True
    return False


def reject_python_reset_data_hook(agent_dir: Path | None) -> None:
    """Fail fast when a local Python agent defines a `reset_data()` hook."""
    hook_file = detect_python_reset_data_hook(agent_dir)
    if hook_file is not None:
        raise click.UsageError(
            f"Detected a `reset_data()` hook in {hook_file}. `agents-cli eval` "
            "runs agents over HTTP and cannot invoke Python in-process "
            "`reset_data()` hooks between cases. Run via `adk eval --in-process` "
            "(or `pytest` with `AgentEvaluator`) instead."
        )


def _normalize_user_simulator_config(raw: Any, config_path: Path) -> dict[str, Any]:
    """Validate and normalize ADK `user_simulator_config` / YAML `user_simulator`."""
    if not isinstance(raw, Mapping):
        raise click.UsageError(
            f"{config_path}: 'user_simulator_config' must be an object."
        )
    raw_type = raw.get("type")
    if raw_type is not None and raw_type != "llm_backed":
        if raw_type == "llm_audio":
            raise click.UsageError(
                f"{config_path}: 'user_simulator_config.type' = 'llm_audio' is not "
                "supported in HTTP replay mode (requires bidirectional live audio). "
                "Use 'llm_backed' over HTTP or run via `adk eval --in-process`."
            )
        raise click.UsageError(
            f"{config_path}: unsupported 'user_simulator_config.type' {raw_type!r}. "
            "Expected 'llm_backed'."
        )
    from google.agent_eval import simulation as simulation_lib

    try:
        validated = simulation_lib.UserSimulatorConfig.model_validate(dict(raw))
    except Exception as exc:
        raise click.UsageError(
            f"{config_path}: invalid 'user_simulator_config': {exc}"
        ) from exc
    return validated.model_dump(mode="json", exclude_none=True)


def _normalize_multi_run_config(
    raw: Mapping[str, Any], config_path: Path
) -> tuple[dict[str, Any], int | None]:
    custom_methods = _get(raw, "custom_methods", "customMethods")
    if custom_methods:
        raise click.UsageError(
            f"{config_path}: 'multi_run_config.custom_methods' require in-process "
            "Python execution and are not supported in HTTP replay mode. Run via "
            "`adk eval --in-process` (or `pytest` with `AgentEvaluator`)."
        )

    trials: int | None = None
    raw_num_runs = _get(raw, *_TRIAL_COUNT_KEYS)
    if raw_num_runs is not None:
        if (
            isinstance(raw_num_runs, bool)
            or not isinstance(raw_num_runs, int)
            or raw_num_runs < 1
        ):
            raise click.UsageError(
                f"{config_path}: 'num_runs' / 'trials_per_case' must be an integer >= 1."
            )
        trials = raw_num_runs

    normalized: dict[str, Any] = {}
    if trials is not None:
        normalized["num_runs"] = trials

    scoring = _get(raw, "cross_run_scoring", "crossRunScoring", "scoring")
    if scoring is not None:
        normalized["cross_run_scoring"] = scoring

    by_metric = _get(
        raw,
        "cross_run_scoring_by_metric",
        "crossRunScoringByMetric",
        "scoring_by_metric",
    )
    if isinstance(by_metric, Mapping) and by_metric:
        normalized["cross_run_scoring_by_metric"] = dict(by_metric)

    criteria = _get(raw, "cross_run_criteria", "crossRunCriteria", "criteria")
    if isinstance(criteria, list) and criteria:
        normalized["cross_run_criteria"] = list(criteria)

    max_crashed = _get(
        raw,
        "max_crashed_trials",
        "maxCrashedTrials",
        "max_crashed_runs",
        "maxCrashedRuns",
    )
    if max_crashed is not None:
        if (
            isinstance(max_crashed, bool)
            or not isinstance(max_crashed, int)
            or max_crashed < 0
        ):
            raise click.UsageError(
                f"{config_path}: 'max_crashed_runs' / 'max_crashed_trials' must be an integer >= 0."
            )
        normalized["max_crashed_runs"] = max_crashed

    return normalized, trials


def with_effective_trials(
    multi_trial_config: Mapping[str, Any] | None, *, trials: int
) -> dict[str, Any] | None:
    """Return a copy of ``multi_trial_config`` whose trial count matches ``trials``.

    Preserves ``None`` when no multi-trial config was provided and leaves
    configs without an explicit trial count untouched. Otherwise replaces any
    trial-count alias (``num_runs``, ``numRuns``, ``trials_per_case``,
    ``trialsPerCase``) with ``num_runs=trials`` so ``run.json``'s
    ``grading.samples`` stays aligned with ``inference.trials_per_case``.
    """
    if multi_trial_config is None:
        return None
    updated = dict(multi_trial_config)
    has_count_key = any(key in updated for key in _TRIAL_COUNT_KEYS)
    for key in _TRIAL_COUNT_KEYS:
        updated.pop(key, None)
    if has_count_key:
        updated["num_runs"] = trials
    return updated


def validate_multi_trial_k(
    multi_trial_config: Mapping[str, Any] | None, *, trials: int
) -> None:
    """Fail fast (exit 2) when any `pass_at_k` / `pass_hat_k` sets `k > trials`."""
    if not multi_trial_config:
        return

    def _check_rule(rule: Any, label: str) -> None:
        if not isinstance(rule, Mapping):
            return
        method = rule.get("method")
        k = rule.get("k")
        if method in ("pass_at_k", "pass_hat_k"):
            if not isinstance(k, int) or isinstance(k, bool) or k < 1:
                raise click.UsageError(f"{label}: {method} requires integer k >= 1.")
            if k > trials:
                raise click.UsageError(
                    f"{label}: {method} has k={k}, which exceeds --trials={trials}."
                )

    _check_rule(
        _get(multi_trial_config, "cross_run_scoring", "scoring"),
        "multi_run_config.scoring",
    )
    by_metric = _get(
        multi_trial_config,
        "cross_run_scoring_by_metric",
        "scoring_by_metric",
    )
    if isinstance(by_metric, Mapping):
        for metric_name, rule in by_metric.items():
            _check_rule(rule, f"multi_run_config[{metric_name}]")
    criteria = _get(multi_trial_config, "cross_run_criteria", "criteria")
    if isinstance(criteria, list):
        for idx, rule in enumerate(criteria):
            _check_rule(rule, f"multi_run_config.criteria[{idx}]")


def load_eval_config_file(
    config_path: Path | None,
    *,
    metrics_str: str | None = None,
    reject_deferred: bool = True,
    lenient_entries: bool = False,
) -> LoadedEvalConfig:
    """Load an ADK `test_config.json` or agents-cli YAML/JSON eval config."""
    config_metrics: dict[str, dict[str, Any] | None] = {}
    custom_metrics_pool: dict[str, dict[str, Any]] = {}
    all_thresholds: dict[str, float] = {}
    metrics_to_run: list[str] = []
    criteria_names: list[str] = []
    multi_trial_config: dict[str, Any] | None = None
    user_simulator_config: dict[str, Any] | None = None
    trials: int | None = None
    concurrency: int | None = None
    source_format: ConfigFormat = "agents_cli_config"

    if config_path is not None:
        if not config_path.is_file():
            raise click.UsageError(f"Configuration file not found: {config_path}")
        try:
            text = config_path.read_text(encoding="utf-8")
            suffix = config_path.suffix.lower()
            if suffix in (".yaml", ".yml"):
                doc = yaml.safe_load(text)
            elif suffix == ".json":
                doc = json.loads(text)
            else:
                raise click.UsageError(
                    f"Unsupported config extension {suffix!r}. Expected .json, .yaml, or .yml."
                )
        except click.ClickException:
            raise
        except Exception as exc:
            raise click.UsageError(
                f"Failed to parse config file {config_path}: {exc}"
            ) from exc

        if not isinstance(doc, Mapping):
            raise click.UsageError(
                f"Config file {config_path} must contain a JSON/YAML object."
            )

        if reject_deferred:
            _reject_deferred_adk_fields(doc, config_path)

        raw_user_sim = _get(
            doc,
            "user_simulator_config",
            "userSimulatorConfig",
            "user_simulator",
        )
        if raw_user_sim is not None:
            user_simulator_config = _normalize_user_simulator_config(
                raw_user_sim, config_path
            )

        raw_parallelism = doc.get("parallelism")
        if raw_parallelism is not None:
            if (
                isinstance(raw_parallelism, bool)
                or not isinstance(raw_parallelism, int)
                or raw_parallelism < 1
            ):
                raise click.UsageError(
                    f"{config_path}: 'parallelism' must be an integer >= 1."
                )
            concurrency = raw_parallelism

        raw_mtc = _get(
            doc,
            "multi_run_config",
            "multiRunConfig",
            "multi_trial_config",
            "multiTrialConfig",
        )
        if raw_mtc is not None:
            if not isinstance(raw_mtc, Mapping):
                raise click.UsageError(
                    f"{config_path}: 'multi_run_config' must be an object."
                )
            multi_trial_config, trials = _normalize_multi_run_config(raw_mtc, config_path)

        has_criteria = "criteria" in doc
        if has_criteria:
            source_format = "adk_eval_config"
            raw_criteria = doc["criteria"]
            if not isinstance(raw_criteria, Mapping):
                raise click.UsageError(f"{config_path}: 'criteria' must be an object.")
            for name, spec in raw_criteria.items():
                key = str(name).strip()
                if not key:
                    continue
                criteria_names.append(key)
                if isinstance(spec, (int, float)) and not isinstance(spec, bool):
                    thr = _as_finite_float(spec)
                    config_metrics[key] = {"threshold": float(spec)}
                    if thr is not None:
                        all_thresholds[key] = thr
                elif isinstance(spec, Mapping):
                    config_metrics[key] = dict(spec)
                    thr = _as_finite_float(spec.get("threshold"))
                    if thr is not None:
                        all_thresholds[key] = thr
                elif spec is None:
                    config_metrics[key] = None
                else:
                    raise click.UsageError(
                        f"{config_path}: invalid criterion for {key!r}: "
                        "expected number, object, or null."
                    )

        top_level_thresholds: dict[str, float] = {}
        raw_thresholds = doc.get("thresholds")
        if raw_thresholds is not None:
            if not isinstance(raw_thresholds, Mapping):
                if not lenient_entries:
                    raise click.UsageError(
                        "'thresholds' must map metric names to numbers, e.g. "
                        "'thresholds: {final_response_quality: 0.8}'."
                    )
            else:
                for k, v in raw_thresholds.items():
                    if isinstance(k, str) and k.strip():
                        thr = _as_finite_float(v)
                        if thr is not None:
                            metric_name = k.strip()
                            top_level_thresholds[metric_name] = thr
                            all_thresholds[metric_name] = thr
                        elif not lenient_entries:
                            raise click.UsageError(
                                f"Threshold for metric '{k.strip()}' must be a finite number, got {v!r}."
                            )

        raw_custom = doc.get("custom_metrics")
        if raw_custom is not None:
            if isinstance(raw_custom, list):
                for item in raw_custom:
                    if not isinstance(item, Mapping):
                        if lenient_entries:
                            logger.warning(
                                "%s: skipping non-object item in 'custom_metrics': %r",
                                config_path,
                                item,
                            )
                            continue
                        raise click.UsageError(
                            f"{config_path}: each item in 'custom_metrics' must be an object."
                        )
                    name = item.get("name")
                    if not isinstance(name, str) or not name.strip():
                        if lenient_entries:
                            logger.warning(
                                "%s: skipping 'custom_metrics' entry without a string 'name'",
                                config_path,
                            )
                            continue
                        raise click.UsageError(
                            f"{config_path}: each item in 'custom_metrics' must define a string 'name'."
                        )
                    name = name.strip()
                    custom_metrics_pool[name] = dict(item)
                    thr = _as_finite_float(item.get("threshold"))
                    if thr is not None:
                        all_thresholds[name] = thr
            elif not has_criteria and not lenient_entries:
                raise click.UsageError(
                    f"{config_path}: 'custom_metrics' must be a list of metric objects."
                )

        raw_list = doc.get("metrics_to_run")
        if raw_list is not None:
            if not isinstance(raw_list, list):
                if not lenient_entries:
                    raise click.UsageError(
                        f"{config_path}: 'metrics_to_run' must be a list of metric names."
                    )
            else:
                for item in raw_list:
                    if isinstance(item, str):
                        name = item.strip()
                        if not name:
                            continue
                        metrics_to_run.append(name)
                    elif isinstance(item, Mapping):
                        raw_name = item.get("name")
                        if not isinstance(raw_name, str) or not raw_name.strip():
                            if lenient_entries:
                                logger.warning(
                                    "%s: skipping 'metrics_to_run' entry without a string 'name'",
                                    config_path,
                                )
                                continue
                            raise click.UsageError(
                                f"{config_path}: each object in 'metrics_to_run' must define a string 'name'."
                            )
                        name = raw_name.strip()
                        metrics_to_run.append(name)
                        thr = _as_finite_float(item.get("threshold"))
                        if thr is not None:
                            all_thresholds[name] = thr
                    else:
                        if lenient_entries:
                            logger.warning(
                                "%s: skipping invalid item in 'metrics_to_run': %r",
                                config_path,
                                item,
                            )
                            continue
                        raise click.UsageError(
                            f"{config_path}: 'metrics_to_run' must be a list of metric names."
                        )
                if not has_criteria:
                    for name in metrics_to_run:
                        config_metrics[name] = (
                            {"threshold": all_thresholds[name]}
                            if name in all_thresholds
                            else None
                        )
        elif has_criteria:
            metrics_to_run = criteria_names
        elif top_level_thresholds:
            metrics_to_run = list(top_level_thresholds)
            for name, threshold in top_level_thresholds.items():
                config_metrics[name] = {"threshold": threshold}

    if metrics_str is not None:
        requested = [item.strip() for item in metrics_str.split(",") if item.strip()]
        if not requested:
            raise click.UsageError("--metrics must name at least one metric.")
        selected = {
            name: (
                config_metrics[name]
                if name in config_metrics
                else (
                    {"threshold": all_thresholds[name]}
                    if name in all_thresholds
                    else None
                )
            )
            for name in requested
        }
        return LoadedEvalConfig(
            metrics=selected,
            multi_trial_config=multi_trial_config,
            trials=trials,
            concurrency=concurrency,
            source_format=source_format,
            custom_metrics=custom_metrics_pool,
            config_path=config_path,
            thresholds=all_thresholds,
            metrics_to_run=tuple(metrics_to_run),
            user_simulator_config=user_simulator_config,
        )

    return LoadedEvalConfig(
        metrics=config_metrics or None,
        multi_trial_config=multi_trial_config,
        trials=trials,
        concurrency=concurrency,
        source_format=source_format,
        custom_metrics=custom_metrics_pool,
        config_path=config_path,
        thresholds=all_thresholds,
        metrics_to_run=tuple(metrics_to_run),
        user_simulator_config=user_simulator_config,
    )


def load_eval_config_thresholds(config_path: Path) -> dict[str, float]:
    """Read only metric thresholds from an eval config file, ignoring invalid unrelated keys."""
    if not config_path.is_file():
        return {}
    try:
        text = config_path.read_text(encoding="utf-8")
        suffix = config_path.suffix.lower()
        if suffix in (".yaml", ".yml"):
            doc = yaml.safe_load(text)
        elif suffix == ".json":
            doc = json.loads(text)
        else:
            return {}
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return {}
    if not isinstance(doc, Mapping):
        return {}

    out: dict[str, float] = {}
    raw_criteria = doc.get("criteria")
    if isinstance(raw_criteria, Mapping):
        for name, spec in raw_criteria.items():
            key = str(name).strip()
            if not key:
                continue
            thr = (
                _as_finite_float(spec.get("threshold"))
                if isinstance(spec, Mapping)
                else _as_finite_float(spec)
            )
            if thr is not None:
                out[key] = thr

    raw_thresholds = doc.get("thresholds")
    if isinstance(raw_thresholds, Mapping):
        for k, v in raw_thresholds.items():
            if isinstance(k, str) and k.strip():
                thr = _as_finite_float(v)
                if thr is not None:
                    out[k.strip()] = thr

    for list_key in ("custom_metrics", "metrics_to_run"):
        raw_list = doc.get(list_key)
        if not isinstance(raw_list, list):
            continue
        for item in raw_list:
            if not isinstance(item, Mapping):
                continue
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                thr = _as_finite_float(item.get("threshold"))
                if thr is not None:
                    out[name.strip()] = thr

    return out
