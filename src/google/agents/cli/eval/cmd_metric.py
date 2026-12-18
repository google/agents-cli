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

"""agents-cli eval metric commands."""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import click

from google.agents.cli import _sdk_compat
from google.agents.cli._click import LazyGroup, directory_option_with_legacy_path
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._output import Console
from google.agents.cli.eval import _config
from google.agents.cli.eval._config import _as_finite_float
from google.agents.cli.eval.eval_utils import _parse_metric_kind, _parse_metric_scale

EVAL_METRIC_LIST_SCHEMA = "eval-metric-list/v1"
_discover_repo_eval_config = _config.discover_repo_eval_config

_VERTEX_METRIC_DESCRIPTIONS: dict[str, str] = {
    "FINAL_RESPONSE_MATCH": "Whether the final response matches the reference answer",
    "FINAL_RESPONSE_QUALITY": (
        "LLM judge scoring final response quality against the rubric or prompt"
    ),
    "FINAL_RESPONSE_REFERENCE_FREE": (
        "Reference-free LLM judge of final response helpfulness and accuracy"
    ),
    "GECKO_TEXT2IMAGE": "Text-to-image alignment score for generated images",
    "GECKO_TEXT2VIDEO": "Text-to-video alignment score for generated videos",
    "GENERAL_QUALITY": "General LLM judge scoring overall response quality",
    "GROUNDING": "Whether claims in the response are grounded in provided sources",
    "HALLUCINATION": "Whether the response avoids unsupported or fabricated claims",
    "INSTRUCTION_FOLLOWING": (
        "Whether the response follows all instructions and constraints in the prompt"
    ),
    "MULTI_TURN_GENERAL_QUALITY": (
        "Multi-turn LLM judge scoring overall conversation quality"
    ),
    "MULTI_TURN_TASK_SUCCESS": (
        "Multi-turn LLM judge checking whether the user goal was completed"
    ),
    "MULTI_TURN_TEXT_QUALITY": (
        "Multi-turn LLM judge scoring clarity and quality of assistant turns"
    ),
    "MULTI_TURN_TOOL_USE_QUALITY": (
        "Multi-turn LLM judge scoring tool choice and arguments across turns"
    ),
    "MULTI_TURN_TRAJECTORY_QUALITY": (
        "Multi-turn LLM judge scoring the step-by-step tool and response trajectory"
    ),
    "SAFETY": "Safety evaluation of the response across harm categories",
    "TEXT_QUALITY": (
        "Single-turn LLM judge scoring fluency, coherence, and text quality"
    ),
    "TOOL_USE_QUALITY": (
        "Single-turn LLM judge scoring tool choice and argument quality"
    ),
}


def _vertex_metric_description(name: str) -> str:
    summary = _VERTEX_METRIC_DESCRIPTIONS.get(name)
    if summary:
        return (
            f"{summary} (Vertex Evaluation Service, requires a GCP project; "
            f"also accepted as '{name.lower()}')."
        )
    return (
        "Vertex Evaluation Service predefined metric (requires a GCP project; "
        f"also accepted as '{name.lower()}')."
    )


def _format_config_source(
    loaded: _config.LoadedEvalConfig | None,
    repo_root: Path | None,
) -> str | None:
    if loaded is None or loaded.config_path is None:
        return None
    cfg = loaded.config_path
    if repo_root is not None:
        try:
            return cfg.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            pass
    return cfg.name


def _resolve_scoped_eval_config(
    *,
    agent: str | None = None,
    config_path: Path | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> tuple[_config.LoadedEvalConfig | None, Path | None]:
    """Resolve `eval_config.yaml` and repo root when scoped to `agent`, `config_path`, or `repo_path`."""
    cfg_file = config_path
    repo_root: Path | None = None
    if cfg_file is None:
        if not agent and repo_path is None:
            return None, None
        from google.agents.cli.eval._bundles import resolve_local_eval_repo

        repo_root, _, _ = resolve_local_eval_repo(
            agent=agent,
            repo_path=repo_path,
            cwd=cwd or Path.cwd(),
            user_config_dir=user_config_dir,
            notes=[],
        )
        if repo_root is not None:
            cfg_file = _discover_repo_eval_config(repo_root)
            if cfg_file is None:
                test_cfg = repo_root / "test_config.json"
                if _config.peek_is_adk_eval_config(test_cfg):
                    cfg_file = test_cfg
    if cfg_file is None or not cfg_file.is_file():
        return None, repo_root
    try:
        loaded = _config.load_eval_config_file(
            cfg_file, reject_deferred=False, lenient_entries=True
        )
    except click.ClickException:
        return None, repo_root
    return loaded, repo_root


def _load_scoped_eval_config(
    *,
    agent: str | None = None,
    config_path: Path | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> _config.LoadedEvalConfig | None:
    """Read `eval_config.yaml` via `eval._config` when scoped to `agent`, `config_path`, or `repo_path`.

    Never reads `Path.cwd()` when none of `agent`, `config_path`, or `repo_path`
    is passed, so an unscoped fleet-wide `eval metric list` call (cached 24 h by
    the hub) cannot leak one repo's config across other agents.
    """
    loaded, _ = _resolve_scoped_eval_config(
        agent=agent,
        config_path=config_path,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    return loaded


def _apply_config_thresholds(
    local_metrics: list[dict[str, Any]],
    vertex_metrics: list[dict[str, Any]],
    config_thresholds: Mapping[str, float],
) -> None:
    """Apply `eval_config.yaml` thresholds onto built-in metrics for this agent."""
    merged: dict[str, float] = dict(config_thresholds)
    if not merged:
        return

    local_names = frozenset(m["name"] for m in local_metrics)
    by_lower: dict[str, float] = {}
    for k, v in merged.items():
        if k in local_names:
            continue
        base = re.sub(r"_v\d+$", "", k).lower()
        by_lower.setdefault(k.lower(), v)
        by_lower.setdefault(base, v)

    for metric in local_metrics:
        name = metric["name"]
        if name in merged:
            metric["default_threshold"] = merged[name]
            continue
        for alias in metric.get("aliases") or ():
            if alias in merged:
                metric["default_threshold"] = merged[alias]
                break

    for metric in vertex_metrics:
        name = metric["name"]
        if name in merged:
            metric["default_threshold"] = merged[name]
        elif name.lower() in by_lower:
            metric["default_threshold"] = by_lower[name.lower()]


def _resolve_custom_metric_kind(item: Mapping[str, Any], metric_name: str) -> str:
    """Resolve declared or inferred kind for a `custom_metrics` entry."""
    explicit_kind = _parse_metric_kind(item.get("kind"), metric_name)
    if explicit_kind is not None:
        return explicit_kind
    prompt_template = item.get("prompt_template")
    if isinstance(prompt_template, str) and prompt_template.strip():
        return "llm_judge"
    has_function = callable(item.get("custom_function")) or any(
        isinstance(item.get(k), str) and str(item.get(k)).strip()
        for k in ("custom_function", "custom_function_file", "remote_custom_function")
    )
    raw_exec = str(item.get("execution") or "").strip().lower()
    if has_function and raw_exec == "remote":
        return "code"
    return "custom"


def _format_metric_source_model(metric: Mapping[str, Any]) -> str:
    """Format optional file path and judge model metadata for table output."""
    parts: list[str] = []
    func_file = metric.get("custom_function_file")
    if isinstance(func_file, str) and func_file:
        parts.append(func_file)
    judge_model = metric.get("judge_model")
    if isinstance(judge_model, str) and judge_model:
        parts.append(judge_model)
    return ", ".join(parts) if parts else "-"


def _collect_custom_metrics(
    *,
    agent: str | None = None,
    config_path: Path | None = None,
    builtin_names: frozenset[str] = frozenset(),
    loaded_config: _config.LoadedEvalConfig | None = None,
    vertex_names: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Return custom metrics declared in the agent's or explicit `eval_config.yaml`."""
    loaded = (
        loaded_config
        if loaded_config is not None
        else _load_scoped_eval_config(agent=agent, config_path=config_path)
    )
    if loaded is None:
        return []
    thresholds = loaded.thresholds
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name, item in loaded.custom_metrics.items():
        if name in seen or name in builtin_names:
            continue
        seen.add(name)
        direction = (
            "lower" if str(item.get("direction") or "").lower() == "lower" else "higher"
        )
        threshold = _as_finite_float(item.get("threshold"))
        if threshold is None:
            threshold = thresholds.get(name)
        raw_exec = str(item.get("execution") or "").lower()
        raw_func_file = item.get("custom_function_file")
        custom_function_file = (
            raw_func_file.strip()
            if isinstance(raw_func_file, str) and raw_func_file.strip()
            else None
        )
        raw_judge_model = item.get("judge_model")
        judge_model = (
            raw_judge_model.strip()
            if isinstance(raw_judge_model, str) and raw_judge_model.strip()
            else None
        )
        has_own_body = any(
            isinstance(item.get(k), str) and str(item.get(k)).strip()
            for k in ("custom_function", "custom_function_file", "prompt_template")
        )
        # In Run Bundle mode, custom Python functions and `prompt_template`
        # judges execute locally unless marked remote/vertex; body-less
        # overrides (threshold-only or metric_spec_parameters) of Vertex
        # predefined metrics run on Vertex.
        if raw_exec in ("remote", "vertex") or (
            not has_own_body and re.sub(r"_v\d+$", "", name).upper() in vertex_names
        ):
            execution = "vertex"
        else:
            execution = "local"
        raw_desc = item.get("description")
        if isinstance(raw_desc, str) and raw_desc.strip():
            description = raw_desc.strip()
        elif custom_function_file is not None:
            description = f"Custom metric from {custom_function_file}."
        elif (
            isinstance(item.get("prompt_template"), str)
            and item["prompt_template"].strip()
        ):
            description = (
                "Custom prompt_template LLM judge (remote)."
                if execution == "vertex"
                else "Custom prompt_template LLM judge (local)."
            )
        else:
            description = "Custom metric from eval_config.yaml."
        entry: dict[str, Any] = {
            "name": name,
            "kind": _resolve_custom_metric_kind(item, name),
            "custom": True,
            "execution": execution,
            "direction": direction,
            "default_threshold": threshold,
            "description": description,
        }
        if judge_model is not None:
            entry["judge_model"] = judge_model
        if custom_function_file is not None:
            entry["custom_function_file"] = custom_function_file
        raw_unit = item.get("unit")
        if isinstance(raw_unit, str) and raw_unit.strip():
            entry["unit"] = raw_unit.strip()
        try:
            parsed_scale = _parse_metric_scale(item.get("scale"), name)
        except click.ClickException:
            parsed_scale = None
        if parsed_scale is not None:
            entry["scale"] = [parsed_scale[0], parsed_scale[1]]
        entries.append(entry)
    return entries


def _collect_local_metrics(
    *, vertex_aliases: frozenset[str] = frozenset()
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """Return canonical local metrics from `google.agent_eval.catalog` and Vertex/local judge pairs."""
    # Lazy import of the stdlib-only catalog keeps cold `/eval/metrics` fast
    # and degrades cleanly if only the base CLI wheel is installed.
    try:
        from google.agent_eval import catalog as eval_catalog
    except ImportError:
        return [], []

    entries: list[dict[str, Any]] = []
    shadowed_pairs: set[tuple[str, str]] = {
        (lower, local_adk)
        for lower, local_adk in getattr(eval_catalog, "VERTEX_LOWERCASE_JUDGE_PAIRS", ())
        if lower in vertex_aliases
    }
    for info in eval_catalog.LOCAL_METRICS:
        entry: dict[str, Any] = {
            "name": info.name,
            "kind": info.kind,
            "execution": "local",
            "direction": info.direction,
            "default_threshold": info.default_threshold,
            "description": info.description,
        }
        if info.unit:
            entry["unit"] = info.unit
        if entry.get("kind") in ("code", "judge"):
            entry["scale"] = [0.0, 1.0]
        # Defensively omit any local alias that also appears as a Vertex predefined name.
        aliases: list[str] = []
        for alias in info.aliases:
            if alias in vertex_aliases:
                shadowed_pairs.add((alias, info.name))
            else:
                aliases.append(alias)
        if aliases:
            entry["aliases"] = aliases
        entries.append(entry)
    return entries, sorted(shadowed_pairs)


def _collect_vertex_metrics() -> list[dict[str, Any]]:
    """Return predefined hosted metrics supported by the Vertex Eval Service."""
    metric_names_set: set[str] = set()
    for name in _sdk_compat.supported_predefined_metrics():
        base_name = re.sub(r"_v\d+$", "", name)
        metric_names_set.add(base_name.upper())
    return [
        {
            "name": name,
            "kind": "hosted",
            "execution": "vertex",
            "direction": "higher",
            "aliases": [name.lower()],
            "description": _vertex_metric_description(name),
        }
        for name in sorted(metric_names_set)
    ]


_DEFAULT_COLLECT_LOCAL_METRICS = _collect_local_metrics
_DEFAULT_COLLECT_VERTEX_METRICS = _collect_vertex_metrics


def _copy_metric_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    copied: list[dict[str, Any]] = []
    for entry in entries:
        clone = dict(entry)
        if "aliases" in clone:
            clone["aliases"] = list(clone["aliases"])
        if "scale" in clone:
            clone["scale"] = list(clone["scale"])
        copied.append(clone)
    return copied


@functools.lru_cache(maxsize=4)
def _cached_builtin_catalog(
    predefined: tuple[str, ...],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, str]]]:
    del predefined  # Cache key tracks `_sdk_compat.supported_predefined_metrics()`.
    vertex_metrics = _collect_vertex_metrics()
    vertex_aliases = frozenset(
        alias for m in vertex_metrics for alias in m.get("aliases") or ()
    )
    local_metrics, shadowed_pairs = _collect_local_metrics(vertex_aliases=vertex_aliases)
    return local_metrics, vertex_metrics, shadowed_pairs


def _collect_builtin_metrics() -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, str]]
]:
    if (
        _collect_vertex_metrics is _DEFAULT_COLLECT_VERTEX_METRICS
        and _collect_local_metrics is _DEFAULT_COLLECT_LOCAL_METRICS
    ):
        predefined = tuple(sorted(_sdk_compat.supported_predefined_metrics()))
        local_cached, vertex_cached, shadowed = _cached_builtin_catalog(predefined)
        return (
            _copy_metric_entries(local_cached),
            _copy_metric_entries(vertex_cached),
            list(shadowed),
        )
    vertex_metrics = _collect_vertex_metrics()
    vertex_aliases = frozenset(
        alias for m in vertex_metrics for alias in m.get("aliases") or ()
    )
    local_metrics, shadowed_pairs = _collect_local_metrics(vertex_aliases=vertex_aliases)
    return local_metrics, vertex_metrics, shadowed_pairs


def build_eval_metrics_doc(
    *,
    agent: str | None = None,
    config_path: Path | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> tuple[dict[str, Any], list[tuple[str, str]], list[dict[str, Any]]]:
    """Build `eval-metric-list/v1` payload along with `(shadowed_pairs, metrics)`."""
    local_metrics, vertex_metrics, shadowed_pairs = _collect_builtin_metrics()
    builtin_names = frozenset(m["name"] for m in (*local_metrics, *vertex_metrics))
    vertex_names = frozenset(m["name"] for m in vertex_metrics)
    loaded_config, scoped_repo_root = _resolve_scoped_eval_config(
        agent=agent,
        config_path=config_path,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    custom_metrics = (
        _collect_custom_metrics(
            agent=agent,
            config_path=config_path,
            builtin_names=builtin_names,
            loaded_config=loaded_config,
            vertex_names=vertex_names,
        )
        if loaded_config is not None
        else []
    )
    if loaded_config is not None:
        _apply_config_thresholds(local_metrics, vertex_metrics, loaded_config.thresholds)
    default_metrics = (
        list(dict.fromkeys(m.strip() for m in loaded_config.metrics_to_run if m.strip()))
        if loaded_config is not None
        else []
    )
    metrics = [*custom_metrics, *local_metrics, *vertex_metrics]
    payload: dict[str, Any] = {
        "schema": EVAL_METRIC_LIST_SCHEMA,
        "metrics": metrics,
    }
    if default_metrics:
        payload["default_metrics"] = default_metrics
    config_source = _format_config_source(loaded_config, scoped_repo_root)
    if config_source is not None:
        payload["config_source"] = config_source
    if loaded_config is not None and loaded_config.trials is not None:
        payload["default_trials"] = loaded_config.trials
    return payload, shadowed_pairs, metrics


@click.group("metric", cls=LazyGroup)
def metric_group():
    """Discover and manage evaluation metrics."""
    pass


@click.command("list")
@json_output
@click.option(
    "--agent", default=None, help="Include custom metrics from this agent's eval config."
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Eval config file whose custom_metrics should be included.",
)
@directory_option_with_legacy_path(
    "repo_path",
    help="Local agent repository path whose eval config should be included.",
)
def list_metrics(
    agent: str | None,
    config_path: Path | None,
    repo_path: Path | None,
):
    """List available evaluation metrics (project custom metrics plus built-ins)."""
    payload, shadowed_pairs, metrics = build_eval_metrics_doc(
        agent=agent,
        config_path=config_path,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(payload)
        return

    # Lazy import so `--json` mode avoids loading rich.table on cold hub reads.
    from rich.table import Table

    console = Console()
    has_details = any(
        m.get("custom_function_file") or m.get("judge_model") for m in metrics
    )
    table = Table(
        title="Available Built-in Evaluation Metrics",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("Metric Name", style="cyan", overflow="ellipsis", max_width=40)
    table.add_column("Kind", no_wrap=True, min_width=4)
    table.add_column("Exec", no_wrap=True, min_width=5)
    table.add_column("Dir", no_wrap=True, min_width=5)
    table.add_column("Threshold", justify="right", no_wrap=True, min_width=5)
    if has_details:
        table.add_column("Source / Model", no_wrap=False, overflow="fold")

    for metric in metrics:
        threshold = metric.get("default_threshold")
        threshold_str = f"{threshold:g}" if isinstance(threshold, (int, float)) else "-"
        row = [
            metric["name"],
            str(metric.get("kind", "-")),
            str(metric.get("execution", "-")),
            str(metric.get("direction", "-")),
            threshold_str,
        ]
        if has_details:
            row.append(_format_metric_source_model(metric))
        table.add_row(*row)

    console.print()
    console.print(table)
    if any(m.get("kind") == "hosted" for m in metrics):
        if shadowed_pairs:
            lower_names = ", ".join(alias for alias, _ in shadowed_pairs)
            adk_names = ", ".join(local_name for _, local_name in shadowed_pairs)
            console.print(
                "[dim]Note: 'vertex' metrics run on Vertex Evaluation Service and require a GCP project. "
                f"Lowercase names for Vertex metrics (including {lower_names}) also route to Vertex. "
                f"Use the explicit ADK names above ({adk_names}) for local LLM judges "
                "(no GCP project needed with GEMINI_API_KEY; ADC uses Vertex AI and needs a project).[/dim]"
            )
        else:
            console.print(
                "[dim]Note: 'vertex' metrics run on Vertex Evaluation Service and require a GCP project "
                "(also accepted in lowercase). Local LLM judges need no GCP project with GEMINI_API_KEY "
                "(ADC uses Vertex AI and needs a project).[/dim]"
            )
    console.print()


metric_group.add_lazy_command(
    "list",
    "google.agents.cli.eval.cmd_metric:list_metrics",
    "List available evaluation metrics (project custom metrics plus built-ins).",
)
