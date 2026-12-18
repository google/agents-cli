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

"""agents-cli eval compare command — thin Click/Rich adapter over `eval/_compare.py`."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from google.agents.cli import _project
from google.agents.cli._auto_start import resolve_hub_url
from google.agents.cli._click import directory_option
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._output import Console
from google.agents.cli.deployments._gcp import configured_catalog_projects
from google.agents.cli.eval import _paths
from google.agents.cli.eval._bundles import (
    load_local_run_bundle,
    normalize_legacy_result_file,
    show_eval_run,
)
from google.agents.cli.eval._compare import (
    AGENT_ERROR_LABEL,
    AGENT_ERROR_METRIC,
    AGENT_ERROR_UNIT,
    NOISE_P,
    BundleComparison,
    compare_bundles,
    diff_dicts,
    diff_run_configs,
    extract_explicit_directions,
)
from google.agents.cli.eval._experiments import (
    build_compare_link_for_runs,
    build_team_compare_link_for_runs,
)
from google.agents.cli.eval._run_model import NormalizedBundle
from google.agents.cli.hub import records as hub_records

_EPSILON = 1e-9
_RUNS_SUBDIR = "runs"


@dataclass(frozen=True)
class _LoadedInput:
    label: str
    raw: dict[str, Any]
    bundle: NormalizedBundle | None
    explicit_directions: dict[str, str]
    repo_root: Path | None = None


@click.command("compare")
@json_output
@click.argument("baseline")
@click.argument("candidate")
@directory_option(
    help="Agent project directory for resolving run IDs (defaults to current directory)."
)
def cmd_compare(
    baseline: str,
    candidate: str,
    *,
    directory: Path | None = None,
) -> None:
    """Compare two eval result JSON files or Run Bundles.

    Reads BASELINE and CANDIDATE (local or catalog-published run IDs, legacy
    `results_*.json` files, RFC-1226 Run Bundle directories, or `run.json`
    files) and prints a direction-aware per-metric delta table plus per-case
    changes. When both runs share scored cases on a metric, `baseline` and
    `candidate` (in both the table and `--json` `metric_comparisons`) are
    per-case-weighted means over those shared cases so `candidate - baseline
    == delta`; otherwise run-level values are reported. Pass `--json` for the
    full recursive JSON diff and `metric_comparisons`.
    """
    project_root = (
        _project.find_project_root(directory) or directory.resolve()
        if directory is not None
        else _project.find_project_root()
    )
    base_input = _resolve_and_load_input(
        baseline, project_root=project_root, directory=directory
    )
    cand_input = _resolve_and_load_input(
        candidate, project_root=project_root, directory=directory
    )
    for item in (base_input, cand_input):
        if (
            item.bundle is not None
            and str(item.bundle.run.get("state") or "").upper() == "RUNNING"
        ):
            raise click.ClickException(
                f"Cannot compare in-progress (RUNNING) eval run {item.label!r}: "
                "wait for it to finish."
            )
    link = _compare_acc_link(base_input, cand_input)
    team_link = _compare_team_link(base_input, cand_input, project_root=project_root)

    comparison: BundleComparison | None = None
    if base_input.bundle is not None and cand_input.bundle is not None:
        merged_dirs = {
            **base_input.explicit_directions,
            **cand_input.explicit_directions,
        }
        comparison = compare_bundles(
            base_input.bundle,
            cand_input.bundle,
            explicit_directions=merged_dirs,
        )

    config_changes: list[dict[str, Any]] = []
    usage_comparison: dict[str, Any] | None = None
    if base_input.bundle is not None and cand_input.bundle is not None:
        config_changes = diff_run_configs(base_input.bundle.run, cand_input.bundle.run)
        usage_comparison = _compare_usage(base_input.bundle.run, cand_input.bundle.run)

    if output_mode() is OutputMode.JSON:
        payload = diff_dicts(base_input.raw, cand_input.raw)
        if config_changes:
            payload["config_changes"] = config_changes
        if comparison is not None:
            payload["metric_comparisons"] = [
                {
                    "name": m.name,
                    "baseline": m.baseline,
                    "candidate": m.candidate,
                    "delta": m.delta,
                    "direction": m.direction,
                    "p_value": m.p_value,
                    "shared_cases": m.shared_cases,
                    "total_cases": m.total_cases,
                    "trials": m.trials,
                    "status": m.status,
                }
                for m in comparison.metrics
            ]
        if usage_comparison is not None:
            payload["usage_comparison"] = usage_comparison
        if link:
            payload["acc_url"] = link
        if team_link:
            payload["team_url"] = team_link
        emit_result(payload)
        return

    console = Console()
    if comparison is not None:
        _render_eval_comparison(
            base_input=base_input,
            cand_input=cand_input,
            comparison=comparison,
            config_changes=config_changes,
            usage_comparison=usage_comparison,
            console=console,
        )
        if link:
            console.print(f"[bold]View this comparison in ACC:[/bold] {link}")
        if team_link:
            from rich.markup import escape

            console.print(
                f"[bold]View this comparison in team ACC:[/bold] {escape(team_link)}"
            )
        return

    _render_generic_diff(base_input, cand_input, console)


def _find_local_compare_path(
    raw: str,
    *,
    project_root: Path | None,
    directory: Path | None = None,
) -> Path | None:
    direct = Path(raw)
    if direct.is_absolute():
        return direct if direct.exists() else None
    from google.agents.cli.eval import _local_grader

    is_path_like = "/" in raw or "\\" in raw
    if directory is not None:
        for base in (directory, project_root):
            if base is not None and (base / direct).exists():
                return (base / direct).resolve()
        bundle_dir = _local_grader.resolve_run_bundle_dir(
            raw, project_root=project_root, cwd=directory
        )
        if bundle_dir is not None:
            return bundle_dir
        if is_path_like and direct.exists():
            return direct.resolve()
    else:
        if direct.exists():
            return direct
        bundle_dir = _local_grader.resolve_run_bundle_dir(raw, project_root=project_root)
        if bundle_dir is not None:
            return bundle_dir
    if raw and raw not in (".", "..") and not is_path_like and "\x00" not in raw:
        candidate_roots = (
            (directory, project_root)
            if directory is not None
            else (project_root, Path.cwd())
        )
        roots: list[Path] = []
        for r in candidate_roots:
            if r is not None and r not in roots:
                roots.append(r)
        for root in roots:
            grade_dir = _paths.default_grade_results_dir(root)
            for name in (raw, f"{raw}.json"):
                candidate = grade_dir / name
                if candidate.is_file():
                    return candidate.resolve()
    return None


def _directions_from_normalized_run(run: Mapping[str, Any]) -> dict[str, str]:
    metrics = run.get("metrics")
    if not isinstance(metrics, list):
        return {}
    directions: dict[str, str] = {}
    for entry in metrics:
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        direction = entry.get("direction")
        if isinstance(name, str) and name and isinstance(direction, str):
            norm = direction.strip().lower()
            if norm in ("higher", "lower"):
                directions[name] = norm
    return directions


def _load_published_compare_input(
    raw: str, *, project_root: Path | None
) -> _LoadedInput | None:
    if (
        project_root is None
        or not hub_records.is_name(raw)
        or not configured_catalog_projects()
    ):
        return None
    try:
        doc = show_eval_run(raw, repo_path=project_root)
    except click.ClickException:
        return None
    run = doc.get("run")
    cases = doc.get("cases")
    if not isinstance(run, Mapping) or not isinstance(cases, list):
        return None
    run_dict = dict(run)
    case_rows = [dict(c) for c in cases if isinstance(c, Mapping)]
    bundle = NormalizedBundle(run=run_dict, cases=case_rows)
    label = str(run_dict.get("run_id") or raw)
    return _LoadedInput(
        label=label,
        raw=run_dict,
        bundle=bundle,
        explicit_directions=_directions_from_normalized_run(run_dict),
        repo_root=project_root,
    )


def _resolve_and_load_input(
    raw: str,
    *,
    project_root: Path | None,
    directory: Path | None = None,
) -> _LoadedInput:
    local_path = _find_local_compare_path(
        raw, project_root=project_root, directory=directory
    )
    if local_path is not None:
        return _load_input(local_path)
    published = _load_published_compare_input(raw, project_root=project_root)
    if published is not None:
        return published
    raise click.BadParameter(f"Path or run ID '{raw}' does not exist.")


def _infer_bundle_repo_root(bundle_dir: Path) -> Path | None:
    resolved = bundle_dir.resolve()
    if (
        resolved.parent.name == _RUNS_SUBDIR
        and resolved.parent.parent.name == _paths.ARTIFACTS_DIR
    ):
        return resolved.parent.parent.parent
    return None


def _infer_legacy_repo_root(result_file: Path) -> Path | None:
    resolved = result_file.resolve()
    if (
        resolved.parent.name == _paths.GRADE_RESULTS_SUBDIR
        and resolved.parent.parent.name == _paths.ARTIFACTS_DIR
    ):
        return resolved.parent.parent.parent
    return None


def _compare_acc_link(base_input: _LoadedInput, cand_input: _LoadedInput) -> str | None:
    if base_input.bundle is None or cand_input.bundle is None:
        return None
    if base_input.repo_root is None or base_input.repo_root != cand_input.repo_root:
        return None
    base_run = base_input.bundle.run
    cand_run = cand_input.bundle.run
    base_rid = base_run.get("run_id")
    return build_compare_link_for_runs(
        base_input.repo_root,
        (base_run, cand_run),
        baseline_run_id=base_rid if isinstance(base_rid, str) else None,
    )


def _compare_team_link(
    base_input: _LoadedInput,
    cand_input: _LoadedInput,
    *,
    project_root: Path | None,
) -> str | None:
    if base_input.bundle is None or cand_input.bundle is None:
        return None
    if (
        base_input.repo_root is not None
        and cand_input.repo_root is not None
        and base_input.repo_root != cand_input.repo_root
    ):
        return None
    eff_repo_root = base_input.repo_root or cand_input.repo_root or project_root
    try:
        hub_url = resolve_hub_url(eff_repo_root)
    except click.ClickException as exc:
        if output_mode() is OutputMode.HUMAN:
            click.echo(f"Warning: {exc.message}", err=True)
        else:
            logging.warning("%s", exc.message)
        return None
    if not hub_url:
        return None
    base_run = base_input.bundle.run
    cand_run = cand_input.bundle.run
    base_rid = base_run.get("run_id")
    return build_team_compare_link_for_runs(
        eff_repo_root,
        (base_run, cand_run),
        hub_url=hub_url,
        baseline_run_id=base_rid if isinstance(base_rid, str) else None,
    )


def _load_input(path: Path) -> _LoadedInput:
    if path.is_dir():
        run_json = path / "run.json"
        if not run_json.is_file():
            raise click.ClickException(
                f"Directory '{path}' is not an eval Run Bundle (missing run.json)."
            )
        raw = _read_json_object(run_json)
        summary_path = path / "multirun_summary.json"
        if summary_path.is_file() and "multirun_summary" not in raw:
            try:
                raw = {
                    **raw,
                    "multirun_summary": json.loads(
                        summary_path.read_text(encoding="utf-8")
                    ),
                }
            except (OSError, ValueError):
                pass
        bundle = load_local_run_bundle(path)
        if bundle is None:
            raise click.ClickException(f"Could not parse Run Bundle at '{path}'.")
        label = str(bundle.run.get("run_id") or path.name)
        return _LoadedInput(
            label=label,
            raw=raw,
            bundle=bundle,
            explicit_directions=extract_explicit_directions(raw),
            repo_root=_infer_bundle_repo_root(path),
        )

    raw = _read_json_object(path)
    if path.name == "run.json" and isinstance(raw.get("run_id"), str):
        bundle = load_local_run_bundle(path.parent)
        if bundle is None:
            raise click.ClickException(f"Could not parse Run Bundle at '{path.parent}'.")
        label = str(bundle.run.get("run_id") or path.parent.name)
        return _LoadedInput(
            label=label,
            raw=raw,
            bundle=bundle,
            explicit_directions=extract_explicit_directions(raw),
            repo_root=_infer_bundle_repo_root(path.parent),
        )

    if "summary_metrics" in raw or "eval_case_results" in raw:
        repo_root = _infer_legacy_repo_root(path)
        bundle = normalize_legacy_result_file(
            path,
            repo_root=repo_root,
            agent_name=None,
            framework=None,
            parsed=raw,
        )
        return _LoadedInput(
            label=path.name,
            raw=raw,
            bundle=bundle,
            explicit_directions=extract_explicit_directions(raw),
            repo_root=repo_root,
        )

    return _LoadedInput(
        label=path.name,
        raw=raw,
        bundle=None,
        explicit_directions={},
    )


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"Failed to read JSON from '{path}': {exc}") from exc
    if not isinstance(parsed, dict):
        raise click.ClickException(f"Expected a JSON object in '{path}'.")
    return parsed


def _fmt_score(value: float | None) -> str:
    return f"{value:.4f}" if value is not None else "-"


def _fmt_delta(delta: float | None) -> str:
    if delta is None:
        return "-"
    if abs(delta) < _EPSILON:
        return "0.0000"
    return f"{delta:+.4f}"


def _fmt_p(p_value: float | None) -> str:
    if p_value is None:
        return "-"
    if p_value < 0.001:
        return "<0.001"
    return f"{p_value:.3f}"


def _style_status(status: str) -> str:
    styles = {
        "better": "[green]better[/green]",
        "worse": "[red]worse[/red]",
        "added": "[cyan]added[/cyan]",
        "removed": "[yellow]removed[/yellow]",
    }
    return styles.get(status, f"[dim]{status}[/dim]")


def _definition_scope_key(agent: Any) -> tuple[tuple[str, ...], str | None] | None:
    if not isinstance(agent, Mapping):
        return None
    raw_scope = agent.get("definition_scope")
    if not isinstance(raw_scope, Mapping):
        return None
    raw_sources = raw_scope.get("sources")
    if not isinstance(raw_sources, list):
        return None
    sources = tuple(sorted({s for s in raw_sources if isinstance(s, str) and s}))
    if not sources:
        return None
    raw_dir = raw_scope.get("agent_directory")
    agent_dir = raw_dir.strip() if isinstance(raw_dir, str) and raw_dir.strip() else None
    return (sources, agent_dir)


def _definition_scopes_comparable(base_agent: Any, cand_agent: Any) -> bool:
    base_key = _definition_scope_key(base_agent)
    cand_key = _definition_scope_key(cand_agent)
    if base_key is None and cand_key is None:
        return True
    if base_key is None or cand_key is None:
        return False
    return base_key == cand_key


def _render_config_changes(changes: list[dict[str, Any]], console: Console) -> None:
    if not changes:
        return
    console.print("Changes:", markup=False)
    for item in changes:
        label = item["label"]
        kind = item["kind"]
        if kind == "list":
            parts = [f"+ {v}" for v in item.get("added", [])] + [
                f"- {v}" for v in item.get("removed", [])
            ]
            console.print(f"  {label}: {', '.join(parts)}", markup=False)
        elif kind == "text":
            b_len = len(item.get("baseline") or "")
            c_len = len(item.get("candidate") or "")
            if b_len == 0:
                summary = f"added ({c_len} chars)"
            elif c_len == 0:
                summary = f"removed ({b_len} chars)"
            else:
                summary = f"modified ({b_len} -> {c_len} chars)"
            console.print(f"  {label}: {summary}", markup=False)
        else:
            b_val = item.get("baseline")
            c_val = item.get("candidate")
            b_str = "-" if b_val is None else str(b_val)
            c_str = "-" if c_val is None else str(c_val)
            console.print(f"  {label}: {b_str} -> {c_str}", markup=False)


def _opt_non_neg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _opt_finite_float(value: Any) -> float | None:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    ):
        return float(value)
    return None


def _opt_cost_split(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, float] = {}
    for key in ("uncached", "cached", "output"):
        val = _opt_finite_float(raw.get(key))
        if val is None:
            return None
        out[key] = round(val, 6)
    think_val = _opt_finite_float(raw.get("thinking"))
    if think_val is not None:
        out["thinking"] = round(think_val, 6)
    return out


def _usage_breakdown(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, Mapping):
        return None
    input_tokens = _opt_non_neg_int(usage.get("input_tokens"))
    cache_tokens = _opt_non_neg_int(usage.get("cache_tokens"))
    uncached_input = _opt_non_neg_int(usage.get("uncached_input_tokens"))
    if uncached_input is None and input_tokens is not None:
        uncached_input = max(0, input_tokens - (cache_tokens or 0))
    output_tokens = _opt_non_neg_int(usage.get("output_tokens"))
    reasoning_tokens = _opt_non_neg_int(usage.get("reasoning_tokens"))
    cost_usd = _opt_finite_float(usage.get("cost_usd"))
    cost_split = _opt_cost_split(usage.get("cost_split"))
    if (
        input_tokens is None
        and uncached_input is None
        and cache_tokens is None
        and output_tokens is None
        and reasoning_tokens is None
        and cost_usd is None
        and cost_split is None
    ):
        return None
    cache_hit_rate: float | None = None
    if input_tokens is not None and input_tokens > 0 and cache_tokens is not None:
        cache_hit_rate = round(min(cache_tokens, input_tokens) / input_tokens, 4)
    breakdown: dict[str, Any] = {
        "input_tokens": input_tokens,
        "uncached_input_tokens": uncached_input,
        "cache_tokens": cache_tokens,
        "cache_hit_rate": cache_hit_rate,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cost_usd": round(cost_usd, 6) if cost_usd is not None else None,
    }
    if cost_split is not None:
        breakdown["cost_split"] = cost_split
    return breakdown


def _compare_usage(
    base_run: Mapping[str, Any], cand_run: Mapping[str, Any]
) -> dict[str, Any] | None:
    base = _usage_breakdown(base_run.get("usage"))
    cand = _usage_breakdown(cand_run.get("usage"))
    if base is None and cand is None:
        return None
    delta: dict[str, Any] = {}
    if base is not None and cand is not None:
        for key in (
            "input_tokens",
            "uncached_input_tokens",
            "cache_tokens",
            "output_tokens",
            "reasoning_tokens",
        ):
            b_val = base.get(key)
            c_val = cand.get(key)
            if isinstance(b_val, int) and isinstance(c_val, int):
                delta[key] = c_val - b_val
        b_cost = base.get("cost_usd")
        c_cost = cand.get("cost_usd")
        if isinstance(b_cost, float) and isinstance(c_cost, float):
            delta["cost_usd"] = round(c_cost - b_cost, 6)
        b_split = base.get("cost_split")
        c_split = cand.get("cost_split")
        if isinstance(b_split, Mapping) and isinstance(c_split, Mapping):
            split_delta = {
                k: round(float(c_split[k]) - float(b_split[k]), 6)
                for k in ("uncached", "cached", "output")
            }
            if "thinking" in b_split and "thinking" in c_split:
                split_delta["thinking"] = round(
                    float(c_split["thinking"]) - float(b_split["thinking"]), 6
                )
            delta["cost_split"] = split_delta
    return {"baseline": base, "candidate": cand, "delta": delta}


def _fmt_int(value: int | None) -> str:
    return f"{value:,}" if value is not None else "-"


def _fmt_int_delta(base: int | None, cand: int | None) -> str:
    if base is None or cand is None:
        return "-"
    diff = cand - base
    return "0" if diff == 0 else f"{diff:+,}"


def _fmt_cached_cell(cache_tokens: int | None, cache_hit_rate: float | None) -> str:
    if cache_tokens is None:
        return "-"
    if cache_hit_rate is not None:
        return f"{cache_tokens:,} ({cache_hit_rate * 100.0:.1f}%)"
    return f"{cache_tokens:,}"


def _fmt_usd(value: float | None) -> str:
    if value is None:
        return "-"
    if value == 0 or abs(value) >= 0.0001:
        return f"${value:.4f}"
    return f"${value:.6f}"


def _fmt_usd_delta(base: float | None, cand: float | None) -> str:
    if base is None or cand is None:
        return "-"
    diff = cand - base
    if abs(diff) < _EPSILON:
        return "$0.0000"
    sign = "+" if diff > 0 else "-"
    mag = abs(diff)
    body = f"{mag:.4f}" if mag >= 0.0001 else f"{mag:.6f}"
    return f"{sign}${body}"


def _render_usage_breakdown(
    usage_comparison: Mapping[str, Any], console: Console
) -> None:
    from rich.table import Table

    base = usage_comparison.get("baseline") or {}
    cand = usage_comparison.get("candidate") or {}
    rows: list[tuple[str, str, str, str]] = []

    b_uncached = base.get("uncached_input_tokens")
    c_uncached = cand.get("uncached_input_tokens")
    if b_uncached is not None or c_uncached is not None:
        rows.append(
            (
                "Uncached input",
                _fmt_int(b_uncached),
                _fmt_int(c_uncached),
                _fmt_int_delta(b_uncached, c_uncached),
            )
        )

    b_cache = base.get("cache_tokens")
    c_cache = cand.get("cache_tokens")
    if b_cache is not None or c_cache is not None:
        rows.append(
            (
                "Cached input",
                _fmt_cached_cell(b_cache, base.get("cache_hit_rate")),
                _fmt_cached_cell(c_cache, cand.get("cache_hit_rate")),
                _fmt_int_delta(b_cache, c_cache),
            )
        )

    b_out = base.get("output_tokens")
    c_out = cand.get("output_tokens")
    b_think = base.get("reasoning_tokens")
    c_think = cand.get("reasoning_tokens")
    has_think_tokens = b_think is not None or c_think is not None
    if b_out is not None or c_out is not None:
        rows.append(
            (
                "Output (incl. thinking)" if has_think_tokens else "Output",
                _fmt_int(b_out),
                _fmt_int(c_out),
                _fmt_int_delta(b_out, c_out),
            )
        )

    if has_think_tokens:
        rows.append(
            (
                "  of which thinking",
                _fmt_int(b_think),
                _fmt_int(c_think),
                _fmt_int_delta(b_think, c_think),
            )
        )

    b_cost = base.get("cost_usd")
    c_cost = cand.get("cost_usd")
    if b_cost is not None or c_cost is not None:
        rows.append(
            (
                "Cost (USD)",
                _fmt_usd(b_cost),
                _fmt_usd(c_cost),
                _fmt_usd_delta(b_cost, c_cost),
            )
        )

    b_split = base.get("cost_split")
    c_split = cand.get("cost_split")
    if isinstance(b_split, Mapping) or isinstance(c_split, Mapping):
        has_think_cost = (isinstance(b_split, Mapping) and "thinking" in b_split) or (
            isinstance(c_split, Mapping) and "thinking" in c_split
        )
        output_cost_label = (
            "  Output cost (incl. thinking)" if has_think_cost else "  Output cost"
        )
        for label, key in (
            ("  Uncached cost", "uncached"),
            ("  Cached cost", "cached"),
            (output_cost_label, "output"),
        ):
            bv = float(b_split[key]) if isinstance(b_split, Mapping) else None
            cv = float(c_split[key]) if isinstance(c_split, Mapping) else None
            rows.append((label, _fmt_usd(bv), _fmt_usd(cv), _fmt_usd_delta(bv, cv)))
        if has_think_cost:
            bv_t = (
                float(b_split["thinking"])
                if isinstance(b_split, Mapping) and "thinking" in b_split
                else None
            )
            cv_t = (
                float(c_split["thinking"])
                if isinstance(c_split, Mapping) and "thinking" in c_split
                else None
            )
            rows.append(
                (
                    "    of which thinking",
                    _fmt_usd(bv_t),
                    _fmt_usd(cv_t),
                    _fmt_usd_delta(bv_t, cv_t),
                )
            )

    if not rows:
        return

    table = Table(
        title="Token & Cost Breakdown",
        show_header=True,
        header_style="bold",
    )
    table.add_column("Bucket", style="cyan", no_wrap=True)
    table.add_column("Baseline", justify="right", no_wrap=True)
    table.add_column("Candidate", justify="right", no_wrap=True)
    table.add_column("Delta", justify="right", no_wrap=True)
    for bucket, b_str, c_str, d_str in rows:
        table.add_row(bucket, b_str, c_str, d_str)
    console.print()
    console.print(table)


def _render_eval_comparison(
    *,
    base_input: _LoadedInput,
    cand_input: _LoadedInput,
    comparison: BundleComparison,
    config_changes: list[dict[str, Any]] | None = None,
    usage_comparison: Mapping[str, Any] | None = None,
    console: Console,
) -> None:
    # Lazy import so `--json` mode avoids loading rich.table.
    from rich.markup import escape
    from rich.table import Table

    console.print(f"Baseline (A):  {base_input.label}", markup=False)
    console.print(f"Candidate (B): {cand_input.label}", markup=False)
    resolved_changes = config_changes or []
    if resolved_changes:
        _render_config_changes(resolved_changes, console)
    base_agent = (
        base_input.bundle.run.get("agent") if base_input.bundle is not None else None
    )
    cand_agent = (
        cand_input.bundle.run.get("agent") if cand_input.bundle is not None else None
    )
    base_def = (
        base_agent.get("definition_version") if isinstance(base_agent, Mapping) else None
    )
    cand_def = (
        cand_agent.get("definition_version") if isinstance(cand_agent, Mapping) else None
    )
    if (base_def or cand_def) and base_def != cand_def:
        scopes_ok = _definition_scopes_comparable(base_agent, cand_agent)
        if not resolved_changes or not scopes_ok:
            if scopes_ok:
                console.print(
                    f"Definition:    {base_def or '-'} -> {cand_def or '-'}",
                    markup=False,
                )
            else:
                console.print(
                    f"Definition:    {base_def or '-'} vs {cand_def or '-'} "
                    "(not comparable: different definition scope)",
                    markup=False,
                )

    metric_deltas = comparison.metrics
    case_changes = comparison.case_changes
    unchanged_cases = comparison.unchanged_cases

    if metric_deltas:
        table = Table(
            title="Metric Deltas",
            show_header=True,
            header_style="bold",
        )
        table.add_column("Metric", style="cyan", no_wrap=False, overflow="fold")
        table.add_column("Baseline", justify="right", no_wrap=True)
        table.add_column("Candidate", justify="right", no_wrap=True)
        table.add_column("Delta", justify="right", no_wrap=True)
        table.add_column("p", justify="right", no_wrap=True)
        table.add_column("Dir", no_wrap=True)
        table.add_column("Status", no_wrap=False)

        def _fmt_percent(val: float | None) -> str:
            if val is None:
                return "-"
            pct = val * 100.0
            return f"{pct:.1f}%" if 0.0 < abs(pct) < 10.0 else f"{pct:.0f}%"

        def _fmt_percent_delta(val: float | None) -> str:
            if val is None:
                return "-"
            pct = abs(val) * 100.0
            body = f"{pct:.1f}" if 0.0 < pct < 10.0 else f"{pct:.0f}"
            if float(body) == 0.0:
                return "0%"
            return f"{'-' if val < 0 else '+'}{body}%"

        for m in metric_deltas:
            if m.name == AGENT_ERROR_METRIC and AGENT_ERROR_UNIT == "percent":
                label = AGENT_ERROR_LABEL
                base_str = _fmt_percent(m.baseline)
                cand_str = _fmt_percent(m.candidate)
                delta_str = _fmt_percent_delta(m.delta)
            else:
                label = m.name
                base_str = _fmt_score(m.baseline)
                cand_str = _fmt_score(m.candidate)
                delta_str = _fmt_delta(m.delta)
            # Only qualify as "(on N shared cases)" when baseline/candidate actually report shared-case means (delta is set).
            if (
                m.delta is not None
                and m.shared_cases > 0
                and m.total_cases > m.shared_cases
            ):
                case_word = "case" if m.shared_cases == 1 else "cases"
                label = f"{label}\n(on {m.shared_cases} shared {case_word})"
            table.add_row(
                escape(label),
                base_str,
                cand_str,
                delta_str,
                _fmt_p(m.p_value),
                escape(m.direction),
                _style_status(m.status),
            )
        console.print()
        console.print(table)
        tested = [m for m in metric_deltas if m.p_value is not None]
        if tested:
            max_cases = max(m.shared_cases for m in tested)
            max_trials = max(m.trials for m in tested)
            console.print(
                f"[dim]Significance: stratified permutation test (p < {NOISE_P:g}; "
                f"{max_cases} shared cases, {max_trials} trials).[/dim]"
            )
    else:
        console.print("\n(no metrics found)", markup=False)

    if usage_comparison is not None:
        _render_usage_breakdown(usage_comparison, console)

    console.print()
    if not case_changes:
        console.print(
            f"Per-case changes: none ({unchanged_cases} unchanged)", markup=False
        )
        return

    n_changed = sum(1 for c in case_changes if c.kind == "changed")
    n_added = sum(1 for c in case_changes if c.kind == "added")
    n_removed = sum(1 for c in case_changes if c.kind == "removed")
    summary_parts = [f"{n_changed} changed", f"{unchanged_cases} unchanged"]
    if n_added:
        summary_parts.append(f"{n_added} added")
    if n_removed:
        summary_parts.append(f"{n_removed} removed")
    console.print(f"Per-case changes ({', '.join(summary_parts)}):", markup=False)

    for change in case_changes:
        if change.kind == "added":
            console.print(
                f"  + {change.case_id} (only in candidate, outcome={change.candidate_outcome})",
                markup=False,
            )
            continue
        if change.kind == "removed":
            console.print(
                f"  - {change.case_id} (only in baseline, outcome={change.baseline_outcome})",
                markup=False,
            )
            continue

        parts: list[str] = []
        if change.baseline_outcome != change.candidate_outcome:
            parts.append(
                f"outcome {change.baseline_outcome} -> {change.candidate_outcome}"
            )
        for md in change.metric_deltas:
            if md.delta is not None:
                parts.append(
                    f"{md.metric} {_fmt_score(md.baseline)} -> {_fmt_score(md.candidate)} "
                    f"({_fmt_delta(md.delta)} {md.status})"
                )
            else:
                parts.append(
                    f"{md.metric} {_fmt_score(md.baseline)} -> {_fmt_score(md.candidate)} "
                    f"({md.status})"
                )
        console.print(f"  {change.case_id}: {', '.join(parts)}", markup=False)


def _render_generic_diff(
    base_input: _LoadedInput, cand_input: _LoadedInput, console: Console
) -> None:
    diff = diff_dicts(base_input.raw, cand_input.raw)
    console.print(f"Baseline (A):  {base_input.label}", markup=False)
    console.print(f"Candidate (B): {cand_input.label}", markup=False)
    differences = diff["differences"]
    if not differences:
        console.print("No differences.", markup=False)
        return
    for key, entry in differences.items():
        delta_suffix = f" ({entry['delta']})" if "delta" in entry else ""
        console.print(
            f"  {key}: {entry['baseline']} -> {entry['candidate']}{delta_suffix}",
            markup=False,
        )
