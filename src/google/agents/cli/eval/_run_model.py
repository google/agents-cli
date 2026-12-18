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

"""Core eval run model: hygiene, normalization, repricing, aggregation, and gate derivation."""

from __future__ import annotations

import datetime
import json
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import click

from google.agent_eval import bundle_io as eval_bundle_io
from google.agent_eval import ids as eval_ids
from google.agent_eval import verdicts as eval_verdicts
from google.agent_eval.ids import sanitize_finite, strip_env_values
from google.agents.cli._contract_schema import (
    load_contract_schema,
    resolve_pointer,
)
from google.agents.cli.deployments.pricing import (
    attach_case_cost_splits,
    case_cost_split,
    extract_cost_source,
    reprice_atif_estimates,
    reprice_eval_bundle,
)
from google.agents.cli.eval._datasets import (
    compute_case_version,
    compute_dataset_version,
    deterministic_case_id,
)

EVAL_RUNS_LIST_SCHEMA = "eval-runs-list/v1"
EVAL_RUNS_SHOW_SCHEMA = "eval-runs-show/v1"
EVAL_RUNS_SUMMARY_SCHEMA = "eval-runs-summary/v1"
EVAL_TRAJECTORY_SCHEMA = "eval-trajectory/v1"
EVAL_RUN_BUNDLES_SCHEMA = "eval-run-bundles/v1"
EVAL_RUN_BUNDLE_SCHEMA = "eval-run-bundle/v1"

LISTING_MAX_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
# Top-level folders in an eval results location reserved for traces, RFC 1226
# saved experiments, and human/external labels; never scanned as run/job folders.
# Single owner in core; Harbor's standalone runner mirrors it with a parity test.
RESERVED_RESULTS_FOLDERS = frozenset({"traces", "experiments", "labels"})

_RESULTS_TS_RE = re.compile(r"^results_(\d{8})_(\d{6})$")
# Derived directly from `eval-runs-list.schema.json` `#/$defs/runRecord/properties/engine`.
ENGINE_NAME_RE = re.compile(
    resolve_pointer(
        load_contract_schema("eval-runs-list.schema.json"),
        "#/$defs/runRecord/properties/engine",
    )["pattern"]
)
# Config keys whose values look like credentials, matched on snake_case words.
_SECRET_KEY_RE = re.compile(r"(?:^|_)(?:api_?key|token|secret|password)(?:_|$)")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_HTTP_500_RE = re.compile(r"\b500\b")
_HTTP_400_RE = re.compile(r"\b400\b")
_INTERNAL_RE = re.compile(r"\bINTERNAL\b")
_FAILED_PRECONDITION_RE = re.compile(r"\bFAILED_PRECONDITION\b")


def is_no_applicable_rubric_message(message: str) -> bool:
    """True when an error string is Vertex's 'no applicable rubric' response."""
    lowered = message.lower()
    if "no rubrics found for evaluation" in lowered:
        return bool(
            _INTERNAL_RE.search(message)
            and (_HTTP_500_RE.search(message) or "code=INTERNAL" in message)
        )
    if "no rubric applied to this instance" in lowered:
        return bool(
            _FAILED_PRECONDITION_RE.search(message)
            and (_HTTP_400_RE.search(message) or "code=FAILED_PRECONDITION" in message)
        )
    return False


@dataclass(frozen=True)
class BundleEntry:
    """One file inside an Eval RFC run bundle (or an in-memory parsed entry from a hook)."""

    rel_path: str
    size: int
    loader: Callable[[int], bytes]
    # Pre-parsed JSON object/rows for in-memory wire bundles (exempt from the 2 MiB file cap).
    parsed: Any = None


@dataclass(frozen=True)
class NormalizedBundle:
    """Normalized Eval RFC run record paired with its per-case results."""

    run: dict[str, Any]
    cases: list[dict[str, Any]]


def _empty_wire_loader(_limit: int) -> bytes:
    return b""


def bundle_entries_from_wire(
    bundle: Mapping[str, Any], *, fallback_source: str = "extension"
) -> tuple[dict[str, BundleEntry], str]:
    """Adapt an in-memory standard Run Bundle dict into parsed `BundleEntry` items for `normalize_rfc_run_bundle`."""
    entries: dict[str, BundleEntry] = {}
    raw_run = bundle.get("run")
    if isinstance(raw_run, Mapping):
        entries["run.json"] = BundleEntry(
            rel_path="run.json",
            size=0,
            loader=_empty_wire_loader,
            parsed=dict(raw_run),
        )
    for key, rel in (
        ("trajectories", "trajectories/index.jsonl"),
        ("scores", "scores.jsonl"),
        ("annotations", "annotations/analyzer.jsonl"),
        ("failures", "failures.jsonl"),
    ):
        rows = bundle.get(key)
        if isinstance(rows, list) and rows:
            parsed_rows = [dict(r) for r in rows if isinstance(r, Mapping)]
            if parsed_rows:
                entries[rel] = BundleEntry(
                    rel_path=rel,
                    size=0,
                    loader=_empty_wire_loader,
                    parsed=parsed_rows,
                )
    for key, rel in (
        ("multirun_summary", "multirun_summary.json"),
        ("graded_cases", "inputs/graded_cases.json"),
    ):
        val = bundle.get(key)
        if isinstance(val, (Mapping, list)) and val:
            entries[rel] = BundleEntry(
                rel_path=rel,
                size=0,
                loader=_empty_wire_loader,
                parsed=val,
            )
    source_path = (
        _as_str(bundle.get("source_path"))
        or (_as_str(raw_run.get("location")) if isinstance(raw_run, Mapping) else None)
        or fallback_source
    )
    return entries, source_path


def strip_secret_keys(value: Any) -> Any:
    """Recursively drop keys that look like credentials (`api_key`, `*_token`, ...)."""
    if isinstance(value, Mapping):
        return {
            str(k): strip_secret_keys(v)
            for k, v in value.items()
            if not _SECRET_KEY_RE.search(
                _CAMEL_BOUNDARY_RE.sub("_", str(k))
                .lower()
                .replace("-", "_")
                .replace(".", "_")
            )
        }
    if isinstance(value, list):
        return [strip_secret_keys(v) for v in value]
    return value


def sanitize_agent_config(raw_config: Mapping[str, Any]) -> dict[str, Any]:
    """Sanitize an agent config mapping: finite floats, env names only, no secret keys."""
    cleaned = strip_secret_keys(strip_env_values(sanitize_finite(dict(raw_config))))
    return dict(cleaned) if isinstance(cleaned, Mapping) else {}


_MAX_INSTRUCTION_CHARS = 16_000
_MAX_TOTAL_INSTRUCTIONS_CHARS = 32_000
_MAX_PATCH_CHANGED_FILES = 100
_UNTRACKED_HEADER = "# Untracked files (names only):"


def _cap_instruction_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n... (truncated)"
    cut = max(0, limit - len(suffix))
    return text[:cut].rstrip() + suffix


def extract_tool_names(raw_tools: Any) -> list[str]:
    """Extract sorted unique tool names from ADK `/app-info` or ATIF tool declarations."""
    if not isinstance(raw_tools, Sequence) or isinstance(raw_tools, (str, bytes)):
        return []
    names: list[str] = []
    for item in raw_tools:
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
            continue
        if not isinstance(item, Mapping):
            continue
        decls = item.get("function_declarations")
        if decls is None:
            decls = item.get("functionDeclarations")
        if isinstance(decls, Sequence) and not isinstance(decls, (str, bytes)):
            for decl in decls:
                if isinstance(decl, Mapping):
                    nm = _as_str(decl.get("name"))
                    if nm:
                        names.append(nm)
        nm = _as_str(item.get("name"))
        if nm:
            names.append(nm)
    return sorted(dict.fromkeys(names))


def build_agent_config_from_agents(
    static_agents: Sequence[Mapping[str, Any]] | None,
    runtime_config: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build a bounded, sanitized `agent.config` snapshot from static agents and runtime metadata."""
    cfg: dict[str, Any] = {}
    if static_agents:
        instructions_by_agent: dict[str, str] = {}
        tools: list[str] = []
        agent_names: list[str] = []
        for idx, entry in enumerate(static_agents):
            if not isinstance(entry, Mapping):
                continue
            name = _as_str(entry.get("name")) or f"agent_{idx}"
            agent_names.append(name)
            raw_instr = entry.get("instruction")
            if isinstance(raw_instr, str) and raw_instr.strip():
                instructions_by_agent[name] = raw_instr.strip()
            raw_tools = entry.get("tool_declarations")
            if raw_tools is None:
                raw_tools = entry.get("tools")
            tools.extend(extract_tool_names(raw_tools))

        if len(instructions_by_agent) == 1 and len(agent_names) <= 1:
            only_text = next(iter(instructions_by_agent.values()))
            cfg["instructions"] = _cap_instruction_text(only_text, _MAX_INSTRUCTION_CHARS)
        elif instructions_by_agent:
            bounded: dict[str, str] = {}
            remaining = _MAX_TOTAL_INSTRUCTIONS_CHARS
            for ag_name, instr_text in instructions_by_agent.items():
                if remaining <= 0:
                    break
                capped = _cap_instruction_text(
                    instr_text, min(_MAX_INSTRUCTION_CHARS, remaining)
                )
                bounded[ag_name] = capped
                remaining -= len(capped)
            if bounded:
                cfg["instructions"] = bounded

        unique_tools = sorted(dict.fromkeys(tools))
        if unique_tools:
            cfg["tools"] = unique_tools
        if len(agent_names) > 1:
            sub_agents = sorted(dict.fromkeys(agent_names[1:]))
            if sub_agents:
                cfg["sub_agents"] = sub_agents

    if isinstance(runtime_config, Mapping):
        for key, value in runtime_config.items():
            if value is None:
                continue
            if key not in cfg or not cfg[key]:
                cfg[key] = value

    if not cfg:
        return None
    sanitized = sanitize_agent_config(cfg)
    return sanitized or None


def _parse_code_patch_files(patch_bytes: bytes) -> list[str]:
    """Extract sorted unique POSIX relative paths from a `code.patch` artifact."""
    text = patch_bytes.decode("utf-8", errors="replace")
    paths: list[str] = []
    in_untracked = False
    for raw_line in text.splitlines():
        if raw_line.startswith("diff --git "):
            in_untracked = False
            rest = raw_line[len("diff --git ") :]
            if rest.startswith("a/"):
                # Split on " b/" when unquoted; fall back to quoted tokens if needed.
                parts = rest.split(" b/", 1)
                cand = parts[1] if len(parts) == 2 else rest[2:]
            elif rest.startswith('"a/'):
                end_quote = rest.find('" "b/')
                cand = (
                    rest[end_quote + 5 : -1]
                    if end_quote != -1 and rest.endswith('"')
                    else ""
                )
            else:
                cand = ""
            cleaned = cand.strip()
            if cleaned:
                paths.append(cleaned)
            continue
        if raw_line == _UNTRACKED_HEADER:
            in_untracked = True
            continue
        if in_untracked:
            if raw_line.startswith("# "):
                cleaned = raw_line[2:].strip()
                if cleaned:
                    paths.append(cleaned)
            elif not raw_line.startswith("#"):
                in_untracked = False
    unique = sorted(dict.fromkeys(paths))
    return unique[:_MAX_PATCH_CHANGED_FILES]


def _static_agents_from_atif_doc(doc: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Extract static `agents` declarations from an ATIF 1.x or 2.0 wire document."""
    raw_agent = doc.get("agent")
    if not isinstance(raw_agent, Mapping):
        trajs = doc.get("trajectories")
        if isinstance(trajs, list) and trajs and isinstance(trajs[0], Mapping):
            raw_agent = trajs[0].get("agent")
    if not isinstance(raw_agent, Mapping):
        return []
    candidates: list[Any] = []
    raw_extra = raw_agent.get("extra")
    if isinstance(raw_extra, Mapping):
        candidates.append(raw_extra.get("agents"))
    raw_exts = raw_agent.get("extensions")
    if isinstance(raw_exts, Mapping):
        eval_ext = raw_exts.get("com.google.agent-eval")
        if isinstance(eval_ext, Mapping):
            candidates.append(eval_ext.get("agents"))
        v1_ext = raw_exts.get("com.harborframework.v1")
        if isinstance(v1_ext, Mapping) and isinstance(v1_ext.get("extra"), Mapping):
            candidates.append(v1_ext["extra"].get("agents"))
        adk_ext = raw_exts.get("com.google.adk")
        if isinstance(adk_ext, Mapping):
            candidates.append(adk_ext.get("agents"))
    for static_agents in candidates:
        if isinstance(static_agents, Sequence) and not isinstance(
            static_agents, (str, bytes)
        ):
            agent_dicts = [a for a in static_agents if isinstance(a, Mapping)]
            if agent_dicts:
                return agent_dicts
    return []


def _backfill_agent_config_from_trajectories(
    entries: Mapping[str, BundleEntry],
    traj_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Best-effort backfill of `agent.config` from the first OK ATIF trajectory."""
    from google.agents.cli.deployments._atif2_ndjson import parse_trajectory_bytes

    for row in traj_rows:
        status = _as_str(row.get("status")) or "OK"
        if status != "OK":
            continue
        rel_path = _as_str(row.get("path"))
        if not rel_path or rel_path not in entries:
            continue
        entry = entries[rel_path]
        if entry.parsed is not None:
            doc: Any = entry.parsed
        else:
            if entry.size > MAX_FILE_BYTES:
                continue
            try:
                doc, _ = parse_trajectory_bytes(
                    entry.loader(MAX_FILE_BYTES), source_label=rel_path
                )
            except (OSError, ValueError, click.ClickException):
                continue
        if not isinstance(doc, Mapping):
            continue
        agent_dicts = _static_agents_from_atif_doc(doc)
        if agent_dicts:
            return build_agent_config_from_agents(agent_dicts)
    return None


def sanitize_trajectory(
    raw_trajectory: Mapping[str, Any], *, reprice: bool = True
) -> dict[str, Any]:
    """Sanitize a trajectory mapping: finite floats, env names only, and optional ATIF repricing."""
    cleaned = strip_env_values(sanitize_finite(raw_trajectory))
    if not isinstance(cleaned, Mapping):
        return {}
    doc = dict(cleaned)
    return reprice_atif_estimates(doc) if reprice else doc


def read_conversion_flags(raw_run: Mapping[str, Any], run_id: str) -> dict[str, Any]:
    """Carry `conversion_incomplete` and `conversion_notes` from an untrusted run doc.

    A malformed `conversion_notes` is dropped with a warning. A present but
    non-bool `conversion_incomplete` fails closed: it is recorded as true with a
    note, so readers flag the run as partial.
    """
    flags: dict[str, Any] = {}
    notes_out: list[str] = []
    notes = raw_run.get("conversion_notes")
    if isinstance(notes, list):
        notes_out = [n for n in notes if isinstance(n, str)]
        if len(notes_out) != len(notes):
            logging.warning("Dropped non-string conversion_notes in run %s", run_id)
    elif notes is not None:
        logging.warning("Ignoring non-list conversion_notes in run %s", run_id)

    incomplete = raw_run.get("conversion_incomplete")
    if isinstance(incomplete, bool):
        flags["conversion_incomplete"] = incomplete
    elif incomplete is not None:
        logging.warning(
            "Treating run %s as incomplete: conversion_incomplete is not a boolean",
            run_id,
        )
        flags["conversion_incomplete"] = True
        notes_out.append(
            "conversion_incomplete was not a boolean; treated as incomplete."
        )
    if notes_out or isinstance(notes, list):
        flags["conversion_notes"] = notes_out
    return flags


def candidate_fingerprint(
    trial_config: Mapping[str, Any], agent: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Compute the 12-hex SHA-256 fingerprint of an env-stripped candidate."""
    return eval_ids.candidate_fingerprint(agent, trial_config.get("extra_instructions"))


def _ordered_metric_names(
    keys: Sequence[str] | Mapping[str, Any],
    declared_order: Sequence[str] | None,
) -> list[str]:
    """Return metric names in declared config order first, then remaining keys sorted."""
    key_set = set(keys)
    ordered: list[str] = []
    seen: set[str] = set()
    if declared_order:
        for name in declared_order:
            if name in key_set and name not in seen:
                seen.add(name)
                ordered.append(name)
    for name in sorted(key_set):
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


_BUILTIN_CATALOG_CACHE: dict[str, tuple[str, str | None]] | None = None


def builtin_metric_catalog() -> dict[str, tuple[str, str | None]]:
    """Map built-in local metric names and aliases to `(direction, unit)`."""
    global _BUILTIN_CATALOG_CACHE
    if _BUILTIN_CATALOG_CACHE is not None:
        return _BUILTIN_CATALOG_CACHE
    out: dict[str, tuple[str, str | None]] = {}
    try:
        from google.agent_eval import catalog as eval_catalog
    except ImportError:
        _BUILTIN_CATALOG_CACHE = out
        return out
    for info in eval_catalog.LOCAL_METRICS:
        entry = (info.direction, info.unit)
        out[info.name] = entry
        for alias in info.aliases:
            out.setdefault(alias, entry)
    _BUILTIN_CATALOG_CACHE = out
    return out


def _metric_direction(name: str, declared_directions: Mapping[str, str] | None) -> str:
    if declared_directions and name in declared_directions:
        return "lower" if declared_directions[name] == "lower" else "higher"
    builtin = builtin_metric_catalog().get(name)
    if builtin and builtin[0] == "lower":
        return "lower"
    return "higher"


def _parse_iso_timestamp(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return dt


def _extract_agent_data_duration_seconds(agent_data: Any) -> float | None:
    """Sum per-turn wall-clock spans in seconds from `agent_data.turns[].events[].event_time`."""
    parsed = agent_data
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except ValueError:
            return None
    if not isinstance(parsed, Mapping):
        return None
    turns = parsed.get("turns")
    if not isinstance(turns, list):
        return None
    total_span = 0.0
    has_timed_turn = False
    for turn in turns:
        if not isinstance(turn, Mapping):
            continue
        events = turn.get("events")
        if not isinstance(events, list):
            continue
        turn_stamps: list[datetime.datetime] = []
        for ev in events:
            if not isinstance(ev, Mapping):
                continue
            dt = _parse_iso_timestamp(ev.get("event_time") or ev.get("timestamp"))
            if dt is not None:
                turn_stamps.append(dt)
        if len(turn_stamps) >= 2:
            span = (max(turn_stamps) - min(turn_stamps)).total_seconds()
            if span >= 0:
                total_span += span
                has_timed_turn = True
    return round(total_span, 3) if has_timed_turn else None


def _score_meets_threshold(score: float, threshold: float, direction: str) -> bool:
    return score <= threshold if direction == "lower" else score >= threshold


def _case_has_only_unscored_metrics(case: Mapping[str, Any]) -> bool:
    """True when a case has metric annotations but none produced a score or pass/fail verdict."""
    raw_anns = case.get("annotations")
    if not isinstance(raw_anns, list):
        return False
    metric_anns = [
        a
        for a in raw_anns
        if isinstance(a, Mapping)
        and a.get("producer")
        in ("EVALUATOR_MODEL", "DETERMINISTIC_RULE", "BENCHMARK_ORACLE")
    ]
    if not metric_anns:
        return False
    return not any(
        (
            isinstance(a.get("score"), (int, float))
            and not isinstance(a.get("score"), bool)
        )
        or isinstance(a.get("passed"), bool)
        or a.get("verdict") in ("POSITIVE", "NEGATIVE")
        for a in metric_anns
    )


def _parse_cost_split(raw: Any) -> dict[str, float] | None:
    """Validate a `{uncached, cached, output[, thinking]}` USD mapping."""
    if not isinstance(raw, Mapping):
        return None
    parts: dict[str, float] = {}
    for key in ("uncached", "cached", "output"):
        val = raw.get(key)
        if (
            not isinstance(val, (int, float))
            or isinstance(val, bool)
            or not math.isfinite(float(val))
        ):
            return None
        parts[key] = float(val)
    raw_thinking = raw.get("thinking")
    if raw_thinking is not None:
        if (
            not isinstance(raw_thinking, (int, float))
            or isinstance(raw_thinking, bool)
            or not math.isfinite(float(raw_thinking))
        ):
            return None
        parts["thinking"] = float(raw_thinking)
    return parts


def _is_costed_case(raw_usage: Mapping[str, Any]) -> bool:
    cost_v = raw_usage.get("cost_usd")
    return (
        isinstance(cost_v, (int, float))
        and not isinstance(cost_v, bool)
        and math.isfinite(float(cost_v))
        and float(cost_v) > 0
    )


def _aggregate_cost_splits(
    cases: Sequence[Mapping[str, Any]],
) -> dict[str, float] | None:
    """Sum `cost_split` USD across cases only when every costed case has a split."""
    uncached = 0.0
    cached = 0.0
    output = 0.0
    thinking = 0.0
    has_thinking = False
    costed_with_split = 0
    for case in cases:
        raw_usage = case.get("usage")
        if not isinstance(raw_usage, Mapping):
            continue
        is_costed = _is_costed_case(raw_usage)
        split = _parse_cost_split(raw_usage.get("cost_split"))
        if split is None:
            if is_costed:
                return None
            continue
        uncached += split["uncached"]
        cached += split["cached"]
        output += split["output"]
        if "thinking" in split:
            thinking += split["thinking"]
            has_thinking = True
        if is_costed:
            costed_with_split += 1
    if costed_with_split == 0:
        return None
    out: dict[str, float] = {
        "uncached": round(uncached, 6),
        "cached": round(cached, 6),
        "output": round(output, 6),
    }
    if has_thinking:
        out["thinking"] = round(thinking, 6)
    return out


def summarize_cases(
    cases: Sequence[Mapping[str, Any]],
    *,
    producer_default: str = "EVALUATOR_MODEL",
    declared_thresholds: Mapping[str, float | None] | None = None,
    declared_order: Sequence[str] | None = None,
    declared_producers: Mapping[str, str] | None = None,
    declared_directions: Mapping[str, str] | None = None,
    exclude_agent_errors_from_metrics: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, Any]]:
    """Aggregate per-case outcomes, metric summaries, and token/cost usage."""
    passed_count = 0
    failed_count = 0
    scored_count = 0
    errored_count = 0
    infra_count = 0
    judge_error_count = 0

    in_tokens = 0
    has_in = False
    uncached_in_tokens = 0
    cache_tokens = 0
    has_cache = False
    out_tokens = 0
    has_out = False
    reasoning_tokens = 0
    has_reasoning = False
    retry_in_tokens = 0
    has_retry_in = False
    retry_cache_tokens = 0
    has_retry_cache = False
    retry_out_tokens = 0
    has_retry_out = False
    retry_reasoning_tokens = 0
    has_retry_reasoning = False
    retry_seconds = 0.0
    has_retry_seconds = False
    cost_usd = 0.0
    has_cost = False
    duration_seconds = 0.0
    timed_trials = 0

    # Metric accumulator: name -> {producer, threshold, scores, passes}
    metric_acc: dict[str, dict[str, Any]] = {}
    if declared_thresholds:
        for m_name, thr in declared_thresholds.items():
            metric_acc[m_name] = {
                "producer": (declared_producers or {}).get(m_name, producer_default),
                "threshold": thr,
                "scores": [],
                "passes": [],
            }

    seen_metrics_by_error_case: list[set[str]] = []

    for case in cases:
        outcome = case.get("outcome")
        status = case.get("status")
        if status == "INFRA_EXCLUDED" or outcome == "infra":
            infra_count += 1
        elif status == "JUDGE_ERROR":
            errored_count += 1
            judge_error_count += 1
        elif status == "AGENT_ERROR" or outcome == "error":
            errored_count += 1
        elif outcome == "pass":
            passed_count += 1
        elif outcome == "scored":
            if not _case_has_only_unscored_metrics(case):
                scored_count += 1
        else:
            failed_count += 1

        raw_usage = case.get("usage")
        if isinstance(raw_usage, Mapping):
            iv = raw_usage.get("input_tokens")
            has_case_in = isinstance(iv, int) and not isinstance(iv, bool)
            if has_case_in:
                in_tokens += iv
                has_in = True
            cv = raw_usage.get("cache_tokens")
            has_case_cache = isinstance(cv, int) and not isinstance(cv, bool)
            if has_case_cache:
                cache_tokens += cv
                has_cache = True
            if has_case_in:
                uncached_in_tokens += max(0, iv - (cv if has_case_cache else 0))
            ov = raw_usage.get("output_tokens")
            if isinstance(ov, int) and not isinstance(ov, bool):
                out_tokens += ov
                has_out = True
            rtv = raw_usage.get("reasoning_tokens")
            if isinstance(rtv, int) and not isinstance(rtv, bool):
                reasoning_tokens += rtv
                has_reasoning = True
            riv = raw_usage.get("retry_input_tokens")
            if isinstance(riv, int) and not isinstance(riv, bool):
                retry_in_tokens += riv
                has_retry_in = True
            rcv = raw_usage.get("retry_cache_tokens")
            if isinstance(rcv, int) and not isinstance(rcv, bool):
                retry_cache_tokens += rcv
                has_retry_cache = True
            rov = raw_usage.get("retry_output_tokens")
            if isinstance(rov, int) and not isinstance(rov, bool):
                retry_out_tokens += rov
                has_retry_out = True
            rrv = raw_usage.get("retry_reasoning_tokens")
            if isinstance(rrv, int) and not isinstance(rrv, bool):
                retry_reasoning_tokens += rrv
                has_retry_reasoning = True
            rsv = raw_usage.get("retry_seconds")
            if (
                isinstance(rsv, (int, float))
                and not isinstance(rsv, bool)
                and math.isfinite(float(rsv))
                and float(rsv) > 0
            ):
                retry_seconds += float(rsv)
                has_retry_seconds = True
            cost_v = raw_usage.get("cost_usd")
            if isinstance(cost_v, (int, float)) and not isinstance(cost_v, bool):
                cost_usd += float(cost_v)
                has_cost = True

        if status not in ("INFRA_EXCLUDED", "JUDGE_ERROR") and outcome != "infra":
            dur_v = case.get("duration_seconds")
            if (
                isinstance(dur_v, (int, float))
                and not isinstance(dur_v, bool)
                and math.isfinite(float(dur_v))
            ):
                duration_seconds += float(dur_v)
                timed_trials += 1

        # Excluded trials and judge errors are omitted from metric denominators.
        # RFC-1226 bundles also omit AGENT_ERROR from metric denominators and
        # report system-level `error_rate` separately. Still register any metric
        # names present on their annotations so all-errored runs keep metric rows
        # with `mean: None` and `pass_rate: None`.
        skip_denominator = status in ("INFRA_EXCLUDED", "JUDGE_ERROR") or (
            exclude_agent_errors_from_metrics and status == "AGENT_ERROR"
        )

        seen_metrics_on_case: set[str] = set()
        raw_anns = case.get("annotations")
        if isinstance(raw_anns, list):
            for ann in raw_anns:
                if not isinstance(ann, Mapping):
                    continue
                prod = ann.get("producer")
                if prod not in (
                    "EVALUATOR_MODEL",
                    "DETERMINISTIC_RULE",
                    "BENCHMARK_ORACLE",
                ):
                    continue
                key = str(ann.get("key") or "")
                m_name = key.removeprefix("metric/") if key.startswith("metric/") else key
                if not m_name:
                    continue
                # Run-level thresholds come strictly from `declared_thresholds`;
                # per-trial annotation thresholds (e.g. implied 1.0 on binary
                # oracle rewards) judge each trial without creating a run gate.
                bucket = metric_acc.setdefault(
                    m_name,
                    {
                        "producer": str(prod),
                        "threshold": None,
                        "scores": [],
                        "passes": [],
                    },
                )
                if skip_denominator:
                    continue
                seen_metrics_on_case.add(m_name)
                sc = ann.get("score")
                if isinstance(sc, (int, float)):
                    bucket["scores"].append(float(sc))
                ps = ann.get("passed")
                if isinstance(ps, bool):
                    bucket["passes"].append(1.0 if ps else 0.0)

        if not skip_denominator and status == "AGENT_ERROR":
            seen_metrics_by_error_case.append(seen_metrics_on_case)

    # Per Eval RFC A.3: for legacy judge/rule runs, an unannotated agent error counts as
    # a failure in pass-rate denominators (never imputed into scores). Oracle metrics
    # follow the same no-imputation rule as Harbor bundles, core, and the UI: unrewarded
    # crashes stay unscored in both mean and pass_rate.
    for seen_on_case in seen_metrics_by_error_case:
        for m_name, bucket in metric_acc.items():
            if m_name in seen_on_case or bucket["producer"] == "BENCHMARK_ORACLE":
                continue
            bucket["passes"].append(0.0)

    metrics_out: list[dict[str, Any]] = []
    for m_name in _ordered_metric_names(metric_acc, declared_order):
        bucket = metric_acc[m_name]
        scores: list[float] = bucket["scores"]
        passes: list[float] = bucket["passes"]
        mean_val = round(sum(scores) / len(scores), 4) if scores else None
        thr_val = bucket["threshold"]
        pass_rate = round(sum(passes) / len(passes), 4) if passes else None
        metrics_out.append(
            {
                "name": m_name,
                "producer": bucket["producer"],
                "direction": _metric_direction(m_name, declared_directions),
                "threshold": float(thr_val)
                if isinstance(thr_val, (int, float))
                else None,
                "mean": mean_val,
                "pass_rate": pass_rate,
            }
        )

    counts_out = {
        "total": len(cases),
        "passed": passed_count,
        "failed": failed_count,
        "errored": errored_count,
        "infra_excluded": infra_count,
    }
    # Graded cases have a score but no pass or fail; only graded runs carry the count.
    if scored_count:
        counts_out["scored"] = scored_count
    if judge_error_count:
        counts_out["judge_errors"] = judge_error_count
    usage_out: dict[str, Any] = {
        "input_tokens": in_tokens if has_in else None,
        "cache_tokens": cache_tokens if has_cache else None,
        "output_tokens": out_tokens if has_out else None,
        "cost_usd": round(cost_usd, 6) if has_cost else None,
    }
    if has_in:
        usage_out["uncached_input_tokens"] = uncached_in_tokens
    if has_reasoning:
        usage_out["reasoning_tokens"] = reasoning_tokens
    if has_retry_in:
        usage_out["retry_input_tokens"] = retry_in_tokens
    if has_retry_cache:
        usage_out["retry_cache_tokens"] = retry_cache_tokens
    if has_retry_out:
        usage_out["retry_output_tokens"] = retry_out_tokens
    if has_retry_reasoning:
        usage_out["retry_reasoning_tokens"] = retry_reasoning_tokens
    if has_retry_seconds:
        usage_out["retry_seconds"] = round(retry_seconds, 3)
    run_cost_split = _aggregate_cost_splits(cases)
    if run_cost_split is not None:
        usage_out["cost_split"] = run_cost_split
    if timed_trials:
        usage_out["duration_seconds"] = round(duration_seconds, 3)
        usage_out["timed_trials"] = timed_trials
    return metrics_out, counts_out, usage_out


def _trial_index_from(row: Mapping[str, Any], default: int = 0) -> int:
    """Read RFC-1226 `trial_index` with fallback to legacy `sample_index`."""
    raw = row.get("trial_index")
    if raw is None:
        raw = row.get("sample_index")
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else default


def _extract_case_id_from_refs(raw_refs: Any) -> str | None:
    """Extract case ID from dict or list-style `references`."""
    if isinstance(raw_refs, Mapping):
        return _as_str(raw_refs.get("case_id") or raw_refs.get("eval_case_id"))
    if isinstance(raw_refs, list):
        for ref in raw_refs:
            if isinstance(ref, Mapping) and ref.get("type") in ("test_case", "case"):
                ident = _as_str(ref.get("identifier"))
                if ident:
                    return ident
    return None


def normalize_run_state(
    raw_state: Any,
    raw_labels: Any,
    *,
    counts: Mapping[str, Any] | None = None,
    is_control: bool = False,
) -> tuple[str, bool]:
    """Normalize raw run lifecycle state and promote legacy `FAILED` + `labels.stopped="true"` to `STOPPED`.

    Also promotes finished non-control runs with zero graded trials and every
    counted trial errored (all-crashed rule via `google.agent_eval.verdicts.all_agent_errors_count`)
    to `FAILED`.

    Returns `(state, legacy_stopped)` where `legacy_stopped` is True when the
    legacy `stopped` label triggered promotion and should be stripped.
    """
    state = (_as_str(raw_state) or "COMPLETED").upper()
    if state == "SUCCEEDED":
        state = "COMPLETED"
    elif state not in ("RUNNING", "COMPLETED", "FAILED", "STOPPED"):
        state = "COMPLETED"
    if (
        state == "FAILED"
        and isinstance(raw_labels, Mapping)
        and str(raw_labels.get("stopped")).lower() == "true"
    ):
        return "STOPPED", True
    if (
        state not in ("RUNNING", "STOPPED")
        and not is_control
        and isinstance(counts, Mapping)
    ):
        if eval_verdicts.all_agent_errors_count({"counts": counts}) is not None:
            return "FAILED", False
    return state, False


def normalize_rfc_run_bundle(
    entries: Mapping[str, BundleEntry],
    source_path: str,
    notes: list[str],
) -> NormalizedBundle | None:
    """Normalize an Eval RFC run bundle from its file entries, applying hygiene and repricing."""
    run_entry = entries.get("run.json")
    if run_entry is None:
        return None
    if run_entry.parsed is not None:
        raw_run = run_entry.parsed
    else:
        if run_entry.size > LISTING_MAX_BYTES:
            notes.append(
                f"Skipped {source_path}/run.json: size {run_entry.size} exceeds 2 MB limit."
            )
            return None
        try:
            raw_run = json.loads(run_entry.loader(MAX_FILE_BYTES).decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, click.ClickException) as exc:
            notes.append(f"Skipped {source_path}/run.json: {exc}")
            return None

    cleaned_run = sanitize_finite(raw_run)
    if not isinstance(cleaned_run, Mapping):
        notes.append(f"Skipped {source_path}/run.json: expected JSON object.")
        return None
    run_doc = dict(cleaned_run)

    run_id = _as_str(run_doc.get("run_id")) or source_path.rsplit("/", 1)[-1]
    declared_order, declared_thresholds, declared_producers, declared_directions = (
        _extract_rfc_grading_defs(run_doc)
    )

    # Read trajectories/index.jsonl for per-case/sample skeleton (`latest OK wins`).
    traj_rows = eval_bundle_io.resolve_index_entries(
        _read_jsonl_entry(entries, "trajectories/index.jsonl", source_path, notes)
    )
    failures_rows = _read_jsonl_entry(entries, "failures.jsonl", source_path, notes)

    failure_comments: dict[tuple[str, int], str] = {}
    for f_row in failures_rows:
        fc_id = _as_str(f_row.get("case_id") or f_row.get("eval_case_id"))
        f_sidx = _trial_index_from(f_row)
        f_reason = _as_str(
            f_row.get("comment") or f_row.get("reason") or f_row.get("error")
        )
        if fc_id and f_reason:
            failure_comments[fc_id, f_sidx] = f_reason

    # Collect RFC-1226 `scores.jsonl` first, then legacy annotations across
    # model, analyzer, human/*, and external/*; deduplicate by annotation_id and
    # scoring slot so `scores.jsonl` wins on in-place re-grades (even across
    # metric version bumps or legacy rows without annotation_id).
    ann_files: list[str] = []
    if "scores.jsonl" in entries:
        ann_files.append("scores.jsonl")
    ann_files.extend(
        sorted(
            rel
            for rel in entries
            if rel in ("annotations/model.jsonl", "annotations/analyzer.jsonl")
            or (rel.startswith("annotations/human/") and rel.endswith(".jsonl"))
            or (rel.startswith("annotations/external/") and rel.endswith(".jsonl"))
        )
    )
    raw_ann_records: list[dict[str, Any]] = []
    seen_ann_ids: set[str] = set()
    scores_slots: set[tuple[str | None, str | None, int, str, Any, Any]] = set()
    superseded_ids: set[str] = set()
    for ann_rel in ann_files:
        is_scores_file = ann_rel == "scores.jsonl"
        is_legacy_scoring_file = ann_rel in (
            "annotations/model.jsonl",
            "annotations/analyzer.jsonl",
        )
        for row in _read_jsonl_entry(entries, ann_rel, source_path, notes):
            ann_id = _as_str(row.get("annotation_id"))
            if ann_id:
                if ann_id in seen_ann_ids:
                    continue
                seen_ann_ids.add(ann_id)
            raw_refs = row.get("references")
            refs = dict(raw_refs) if isinstance(raw_refs, Mapping) else {}
            slot = _annotation_slot_key(row, raw_refs, refs)
            if is_scores_file and slot is not None:
                scores_slots.add(slot)
            elif is_legacy_scoring_file and slot is not None and slot in scores_slots:
                continue
            sup = _as_str(refs.get("supersedes") or row.get("supersedes"))
            if sup:
                superseded_ids.add(sup)
            raw_ann_records.append(row)

    anns_by_traj: dict[str, list[dict[str, Any]]] = {}
    anns_by_case: dict[tuple[str, int], list[dict[str, Any]]] = {}
    is_graded_oracle = (
        run_doc.get("pass_rate") is None
        and isinstance(run_doc.get("metrics"), Mapping)
        and bool(run_doc.get("metrics"))
    )
    if not is_graded_oracle:
        for tr in traj_rows:
            rw = tr.get("rewards")
            # Graded only from a score strictly between 0 and 1.
            if isinstance(rw, Mapping) and any(
                0.0 < fv < 1.0 - 1e-9
                for v in rw.values()
                if (fv := _as_float(v)) is not None
            ):
                is_graded_oracle = True
                break
    if not is_graded_oracle:
        for row in raw_ann_records:
            raw_p = row.get("producer")
            pt = (
                _as_str(raw_p.get("type"))
                if isinstance(raw_p, Mapping)
                else _as_str(raw_p)
            )
            if (pt or "").upper() == "BENCHMARK_ORACLE":
                sc = _as_float(row.get("score"))
                if sc is not None and 0.0 < sc < 1.0 - 1e-9:
                    is_graded_oracle = True
                    break

    for row in raw_ann_records:
        ann_id = _as_str(row.get("annotation_id"))
        if ann_id and ann_id in superseded_ids:
            continue
        raw_refs = row.get("references")
        refs = dict(raw_refs) if isinstance(raw_refs, Mapping) else {}
        # Whole-trajectory annotations only (skip step/turn/action-scoped rows,
        # checking both RFC-1226 top-level fields and legacy `references` keys).
        if (
            row.get("step_number") is not None
            or row.get("action_id") is not None
            or refs.get("step_number") is not None
            or refs.get("action_id") is not None
        ):
            continue

        norm_ann = _normalize_rfc_annotation(
            row,
            declared_thresholds,
            declared_producers,
            declared_directions,
            is_graded_oracle=is_graded_oracle,
        )
        if norm_ann is None:
            continue
        t_id = _as_str(refs.get("trajectory_id") or row.get("trajectory_id"))
        c_id = _extract_case_id_from_refs(raw_refs) or _as_str(
            row.get("case_id") or row.get("eval_case_id")
        )
        s_idx = _trial_index_from(refs, _trial_index_from(row))
        if t_id:
            anns_by_traj.setdefault(t_id, []).append(norm_ann)
        elif c_id:
            anns_by_case.setdefault((c_id, s_idx), []).append(norm_ann)

    cases: list[dict[str, Any]] = []
    if traj_rows:
        for tr in traj_rows:
            cid = _as_str(tr.get("case_id") or tr.get("eval_case_id")) or "unknown"
            s_idx = _trial_index_from(tr)
            tid = _as_str(tr.get("trajectory_id")) or f"eval:{run_id}:{cid}:{s_idx}"
            raw_status = _as_str(tr.get("status")) or "OK"
            status = (
                raw_status
                if raw_status in ("OK", "AGENT_ERROR", "JUDGE_ERROR", "INFRA_EXCLUDED")
                else "OK"
            )
            case_anns = list(anns_by_traj.get(tid, [])) + list(
                anns_by_case.get((cid, s_idx), [])
            )
            excl_reason = _as_str(tr.get("excluded_reason") or tr.get("excluded"))
            err_msg = _as_str(
                tr.get("error") or tr.get("exception")
            ) or failure_comments.get((cid, s_idx))

            if (
                status == "OK"
                and "rewards" in tr
                and not tr.get("rewards")
                and not case_anns
                and not tr.get("exception")
                and not excl_reason
            ):
                status = "INFRA_EXCLUDED"
                excl_reason = "Missing verifier reward"
                err_msg = None

            outcome = _derive_case_outcome(status, case_anns)
            raw_u = tr.get("usage")
            u_map = dict(raw_u) if isinstance(raw_u, Mapping) else {}
            raw_tok = tr.get("tokens")
            tok_map = dict(raw_tok) if isinstance(raw_tok, Mapping) else {}
            dur_raw = (
                tr.get("duration_seconds")
                if tr.get("duration_seconds") is not None
                else tr.get("agent_seconds")
            )
            dur = (
                float(dur_raw)
                if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool)
                else None
            )
            raw_attempts = _as_int(tr.get("n_attempts"))
            n_attempts = (
                raw_attempts if raw_attempts is not None and raw_attempts >= 1 else None
            )
            case_usage: dict[str, Any] = {
                "input_tokens": _as_int(
                    u_map.get("input_tokens")
                    if u_map.get("input_tokens") is not None
                    else (
                        u_map.get("prompt_tokens")
                        if u_map.get("prompt_tokens") is not None
                        else tok_map.get("input")
                    )
                ),
                "cache_tokens": _as_int(
                    u_map.get("cache_tokens")
                    if u_map.get("cache_tokens") is not None
                    else (
                        u_map.get("cached_tokens")
                        if u_map.get("cached_tokens") is not None
                        else tok_map.get("cache")
                    )
                ),
                "output_tokens": _as_int(
                    u_map.get("output_tokens")
                    if u_map.get("output_tokens") is not None
                    else (
                        u_map.get("completion_tokens")
                        if u_map.get("completion_tokens") is not None
                        else tok_map.get("output")
                    )
                ),
                "cost_usd": _as_float(
                    u_map.get("cost_usd")
                    if u_map.get("cost_usd") is not None
                    else tr.get("cost_usd")
                ),
            }
            calls_val = _as_int(
                u_map.get("calls") if u_map.get("calls") is not None else tr.get("calls")
            )
            if calls_val is not None and calls_val >= 0:
                case_usage["calls"] = calls_val
            reasoning_val = _as_int(
                u_map.get("reasoning_tokens")
                if u_map.get("reasoning_tokens") is not None
                else tok_map.get("reasoning")
            )
            if reasoning_val is not None and reasoning_val >= 0:
                case_usage["reasoning_tokens"] = reasoning_val
            for norm_key, raw_key in (
                ("retry_input_tokens", "retry_prompt_tokens"),
                ("retry_cache_tokens", "retry_cached_tokens"),
                ("retry_output_tokens", "retry_completion_tokens"),
                ("retry_reasoning_tokens", "retry_reasoning_tokens"),
            ):
                rval = _as_int(
                    u_map.get(norm_key)
                    if u_map.get(norm_key) is not None
                    else u_map.get(raw_key)
                )
                if rval is not None and rval >= 0:
                    case_usage[norm_key] = rval
            retry_sec = _as_float(
                tr.get("retry_seconds")
                if tr.get("retry_seconds") is not None
                else u_map.get("retry_seconds")
            )
            if retry_sec is not None and retry_sec > 0:
                case_usage["retry_seconds"] = round(retry_sec, 6)
            case_row: dict[str, Any] = {
                "case_id": cid,
                "sample_index": s_idx,
                "outcome": outcome,
                "status": status,
                "trajectory_id": tid,
                "excluded_reason": excl_reason,
                "error": err_msg if outcome in ("error", "fail", "infra") else None,
                "duration_seconds": dur,
                "usage": case_usage,
                "annotations": case_anns,
            }
            if n_attempts is not None:
                case_row["n_attempts"] = n_attempts
            cases.append(case_row)
    else:
        # Fallback to inputs/graded_cases.json when index.jsonl is absent.
        graded = _read_json_entry(entries, "inputs/graded_cases.json", source_path, notes)
        graded_list = (
            graded
            if isinstance(graded, list)
            else (graded.get("cases") or graded.get("test_cases") or [])
            if isinstance(graded, Mapping)
            else []
        )
        if isinstance(graded_list, list):
            for idx, item in enumerate(graded_list):
                if not isinstance(item, Mapping):
                    continue
                cid = (
                    _as_str(item.get("case_id") or item.get("eval_case_id"))
                    or f"case-{idx}"
                )
                tid = f"eval:{run_id}:{cid}:0"
                case_anns = list(anns_by_traj.get(tid, [])) + list(
                    anns_by_case.get((cid, 0), [])
                )
                outcome = _derive_case_outcome("OK", case_anns)
                cases.append(
                    {
                        "case_id": cid,
                        "sample_index": 0,
                        "outcome": outcome,
                        "status": "OK",
                        "trajectory_id": tid,
                        "excluded_reason": None,
                        "error": failure_comments.get((cid, 0)),
                        "duration_seconds": None,
                        "usage": {
                            "input_tokens": None,
                            "cache_tokens": None,
                            "output_tokens": None,
                            "cost_usd": None,
                        },
                        "annotations": case_anns,
                    }
                )

    multirun_summary = (
        _read_json_entry(entries, "multirun_summary.json", source_path, notes)
        if "multirun_summary.json" in entries
        else None
    )
    summary_map = dict(multirun_summary) if isinstance(multirun_summary, Mapping) else {}
    is_rfc1226_bundle = (
        "scores.jsonl" in entries
        or "multirun_summary.json" in entries
        or run_doc.get("error_rate") is not None
        or (
            isinstance(run_doc.get("counts"), Mapping)
            and run_doc["counts"].get("agent_errors") is not None
        )
    )

    raw_engine = run_doc.get("engine")
    if isinstance(raw_engine, Mapping):
        engine_name = _as_str(raw_engine.get("name")) or "agents-cli"
        engine_ver = _as_str(raw_engine.get("version"))
    else:
        engine_name = _as_str(raw_engine) or "agents-cli"
        engine_ver = _as_str(run_doc.get("engine_version"))
    if not ENGINE_NAME_RE.fullmatch(engine_name):
        engine_name = "agents-cli"

    metrics_out, counts_out, usage_out = summarize_cases(
        cases,
        producer_default="EVALUATOR_MODEL",
        declared_thresholds=declared_thresholds,
        declared_order=declared_order,
        declared_producers=declared_producers,
        declared_directions=declared_directions,
        exclude_agent_errors_from_metrics=is_rfc1226_bundle,
    )

    raw_counts = (
        run_doc.get("counts")
        if isinstance(run_doc.get("counts"), Mapping)
        else (
            summary_map.get("counts")
            if isinstance(summary_map.get("counts"), Mapping)
            else None
        )
    )
    # Prefer explicit top-level counts when cases list is empty, supporting both
    # legacy (`total`/`passed`/`failed`/`errored`) and RFC-1226 (`scheduled`/`agent_errors`).
    if not cases and isinstance(raw_counts, Mapping):
        summary_passed, summary_failed = _summary_case_pass_fail_counts(summary_map)
        scheduled_val = _as_int(raw_counts.get("scheduled"))
        agent_err_val = _as_int(raw_counts.get("agent_errors"))
        total_val = _as_int(raw_counts.get("total"))
        passed_val = _as_int(raw_counts.get("passed"))
        failed_val = _as_int(raw_counts.get("failed"))
        errored_val = _as_int(raw_counts.get("errored"))
        infra_val = _as_int(raw_counts.get("infra_excluded"))
        counts_out = {
            "total": total_val
            if total_val is not None
            else (scheduled_val if scheduled_val is not None else 0),
            "passed": passed_val if passed_val is not None else summary_passed,
            "failed": failed_val if failed_val is not None else summary_failed,
            "errored": errored_val
            if errored_val is not None
            else (agent_err_val if agent_err_val is not None else 0),
            "infra_excluded": infra_val if infra_val is not None else 0,
        }
    if isinstance(raw_counts, Mapping):
        for rfc_key in (
            "scheduled",
            "trajectories",
            "agent_errors",
            "graded",
            "judge_errors",
        ):
            val = _as_int(raw_counts.get(rfc_key))
            if val is not None and val >= 0:
                counts_out[rfc_key] = val
    if cases and "graded" in counts_out:
        unscored_cases = sum(
            1
            for case in cases
            if case.get("status") == "OK" and _case_has_only_unscored_metrics(case)
        )
        if unscored_cases > 0:
            actual_graded = (
                counts_out["passed"] + counts_out["failed"] + counts_out.get("scored", 0)
            )
            counts_out["graded"] = min(counts_out["graded"], actual_graded)

    has_scored_metrics = any(
        m.get("mean") is not None or m.get("pass_rate") is not None for m in metrics_out
    )
    if not has_scored_metrics and isinstance(summary_map.get("metrics"), list):
        summary_metrics = _metrics_from_multirun_summary(
            summary_map["metrics"],
            declared_order=declared_order,
            declared_thresholds=declared_thresholds,
            declared_producers=declared_producers,
            declared_directions=declared_directions,
        )
        if summary_metrics:
            metrics_out = summary_metrics
            has_scored_metrics = any(
                m.get("mean") is not None or m.get("pass_rate") is not None
                for m in metrics_out
            )

    if not has_scored_metrics:
        raw_run_metrics = run_doc.get("metrics")
        if isinstance(raw_run_metrics, Mapping):
            pr_val = _as_float(run_doc.get("pass_rate"))
            str_metrics = {str(k): v for k, v in raw_run_metrics.items()}
            by_name = {str(m["name"]): m for m in metrics_out}
            filled: list[dict[str, Any]] = []
            all_names = list(by_name) + [n for n in str_metrics if n not in by_name]
            for m_name in _ordered_metric_names(all_names, declared_order):
                m_val = _as_float(str_metrics.get(m_name))
                existing = by_name.get(m_name)
                if m_val is not None:
                    filled.append(
                        {
                            "name": m_name,
                            "producer": existing["producer"]
                            if existing is not None
                            else declared_producers.get(m_name, "BENCHMARK_ORACLE"),
                            "direction": existing["direction"]
                            if existing is not None
                            else _metric_direction(m_name, declared_directions),
                            "threshold": existing["threshold"]
                            if existing is not None
                            else declared_thresholds.get(m_name),
                            "mean": round(m_val, 4),
                            "pass_rate": round(pr_val, 4) if pr_val is not None else None,
                        }
                    )
                elif existing is not None:
                    filled.append(existing)
            if filled:
                metrics_out = filled
    _attach_rfc_metric_metadata(metrics_out, _extract_rfc_metric_metadata(run_doc))
    raw_run_usage = run_doc.get("usage")
    if isinstance(raw_run_usage, Mapping):
        filled_in_or_cache = False
        for uk in ("input_tokens", "cache_tokens", "output_tokens"):
            if usage_out[uk] is None and _as_int(raw_run_usage.get(uk)) is not None:
                usage_out[uk] = _as_int(raw_run_usage.get(uk))
                if uk in ("input_tokens", "cache_tokens"):
                    filled_in_or_cache = True
        if usage_out.get("uncached_input_tokens") is None or filled_in_or_cache:
            raw_uncached = _as_int(raw_run_usage.get("uncached_input_tokens"))
            if raw_uncached is not None and raw_uncached >= 0:
                usage_out["uncached_input_tokens"] = raw_uncached
            elif usage_out["input_tokens"] is not None:
                usage_out["uncached_input_tokens"] = max(
                    0, usage_out["input_tokens"] - (usage_out.get("cache_tokens") or 0)
                )
        if usage_out.get("reasoning_tokens") is None:
            rt_val = _as_int(raw_run_usage.get("reasoning_tokens"))
            if rt_val is not None and rt_val >= 0:
                usage_out["reasoning_tokens"] = rt_val
        for norm_key, raw_key in (
            ("retry_input_tokens", "retry_prompt_tokens"),
            ("retry_cache_tokens", "retry_cached_tokens"),
            ("retry_output_tokens", "retry_completion_tokens"),
            ("retry_reasoning_tokens", "retry_reasoning_tokens"),
        ):
            if usage_out.get(norm_key) is None:
                rval = _as_int(
                    raw_run_usage.get(norm_key)
                    if raw_run_usage.get(norm_key) is not None
                    else raw_run_usage.get(raw_key)
                )
                if rval is not None and rval >= 0:
                    usage_out[norm_key] = rval
        if (
            usage_out.get("retry_seconds") is None
            and _as_float(raw_run_usage.get("retry_seconds")) is not None
        ):
            rsec_val = _as_float(raw_run_usage.get("retry_seconds"))
            if rsec_val is not None and rsec_val > 0:
                usage_out["retry_seconds"] = round(rsec_val, 3)
        if (
            usage_out["cost_usd"] is None
            and _as_float(raw_run_usage.get("cost_usd")) is not None
        ):
            usage_out["cost_usd"] = _as_float(raw_run_usage.get("cost_usd"))
        if usage_out.get("cost_split") is None:
            raw_split = _parse_cost_split(raw_run_usage.get("cost_split"))
            if raw_split is not None:
                usage_out["cost_split"] = {k: round(v, 6) for k, v in raw_split.items()}
        if (
            usage_out.get("duration_seconds") is None
            and _as_float(raw_run_usage.get("duration_seconds")) is not None
        ):
            usage_out["duration_seconds"] = _as_float(
                raw_run_usage.get("duration_seconds")
            )
            raw_timed = _as_int(raw_run_usage.get("timed_trials"))
            if raw_timed is not None and raw_timed > 0:
                usage_out["timed_trials"] = raw_timed

    raw_kind = _as_str(run_doc.get("kind")) or "inference_and_grade"
    if raw_kind not in ("inference", "inference_and_grade", "grade", "convert"):
        raw_kind = "inference_and_grade"

    raw_labels = run_doc.get("labels")
    is_control_run = run_doc.get("is_control") is True or (
        isinstance(raw_labels, Mapping)
        and str(raw_labels.get("control")).lower() == "true"
    )
    raw_state, legacy_stopped = normalize_run_state(
        run_doc.get("state"),
        raw_labels,
        counts=counts_out,
        is_control=is_control_run,
    )

    raw_tf = (_as_str(run_doc.get("trajectory_format")) or "atif").lower()
    if raw_tf not in ("atif", "agentdata"):
        raw_tf = "atif"

    raw_inference = run_doc.get("inference")
    inf_map = dict(raw_inference) if isinstance(raw_inference, Mapping) else {}
    inf_model = _as_str(inf_map.get("model"))
    inf_configured_model = _as_str(inf_map.get("configured_model"))
    raw_inf_trials = _as_int(inf_map.get("trials_per_case"))
    inf_trials = (
        raw_inf_trials if raw_inf_trials is not None and raw_inf_trials >= 1 else None
    )
    inferred_cases, inferred_trials = infer_case_and_trial_counts(cases)
    raw_summary_cases = summary_map.get("cases")
    summary_case_rows = (
        [c for c in raw_summary_cases if isinstance(c, Mapping)]
        if isinstance(raw_summary_cases, list)
        else []
    )
    if inf_trials is None and summary_case_rows:
        summary_trials = [
            t
            for item in summary_case_rows
            if (t := _as_int(item.get("trials"))) is not None and t >= 1
        ]
        if summary_trials:
            inf_trials = max(summary_trials)
    if (
        inf_trials is None
        and raw_state not in ("RUNNING", "STOPPED")
        and inferred_trials is not None
    ):
        inf_trials = inferred_trials

    raw_agent = run_doc.get("agent")
    agent_map = dict(raw_agent) if isinstance(raw_agent, Mapping) else {}
    agent_block: dict[str, Any] = {
        "name": _as_str(agent_map.get("name"))
        or (_as_str(raw_agent) if isinstance(raw_agent, str) else None)
        or "agent",
        "framework": _as_str(agent_map.get("framework") or agent_map.get("harness")),
        "model": _as_str(agent_map.get("model")) or inf_model,
        "definition_version": _as_str(agent_map.get("definition_version")),
    }
    raw_def_scope = agent_map.get("definition_scope")
    if isinstance(raw_def_scope, Mapping):
        raw_sources = raw_def_scope.get("sources")
        sources = (
            [s for s in raw_sources if isinstance(s, str) and s]
            if isinstance(raw_sources, list)
            else []
        )
        if sources:
            scope_out: dict[str, Any] = {"sources": sources}
            agent_dir_val = _as_str(raw_def_scope.get("agent_directory"))
            if agent_dir_val is not None:
                scope_out["agent_directory"] = agent_dir_val
            fc_val = _as_int(raw_def_scope.get("file_count"))
            if fc_val is not None and fc_val >= 0:
                scope_out["file_count"] = fc_val
            if isinstance(raw_def_scope.get("truncated"), bool):
                scope_out["truncated"] = raw_def_scope["truncated"]
            agent_block["definition_scope"] = scope_out
    raw_agent_cfg = agent_map.get("config")
    agent_cfg: dict[str, Any] = (
        sanitize_agent_config(raw_agent_cfg) if isinstance(raw_agent_cfg, Mapping) else {}
    )
    if not agent_cfg.get("instructions") and not agent_cfg.get("tools"):
        backfilled = _backfill_agent_config_from_trajectories(entries, traj_rows)
        if backfilled:
            agent_cfg = {**backfilled, **agent_cfg}
    if agent_cfg:
        agent_block["config"] = agent_cfg

    raw_code = run_doc.get("code")
    code_map = dict(raw_code) if isinstance(raw_code, Mapping) else {}
    code_block: dict[str, Any] = {
        "commit": _as_str(code_map.get("commit")),
        "branch": _as_str(code_map.get("branch")),
        "dirty": code_map.get("dirty")
        if isinstance(code_map.get("dirty"), bool)
        else None,
    }
    code_repo = _as_str(code_map.get("repository"))
    if code_repo is not None:
        code_block["repository"] = code_repo
    existing_changed = code_map.get("changed_files")
    if isinstance(existing_changed, list):
        clean_changed = [str(x) for x in existing_changed if isinstance(x, str) and x]
        if clean_changed:
            code_block["changed_files"] = clean_changed
    elif "code.patch" in entries and entries["code.patch"].size <= MAX_FILE_BYTES:
        try:
            patch_bytes = entries["code.patch"].loader(MAX_FILE_BYTES)
        except (OSError, click.ClickException):
            patch_bytes = b""
        changed_files = _parse_code_patch_files(patch_bytes) if patch_bytes else []
        if changed_files:
            code_block["changed_files"] = changed_files

    raw_ds = run_doc.get("dataset")
    ds_map = dict(raw_ds) if isinstance(raw_ds, Mapping) else {}
    ds_id = (
        _as_str(ds_map.get("id"))
        or _as_str(ds_map.get("name"))
        or (_as_str(raw_ds) if isinstance(raw_ds, str) else None)
        or "dataset"
    )
    raw_ds_cases = _as_int(ds_map.get("case_count"))
    ds_case_count = (
        raw_ds_cases if raw_ds_cases is not None and raw_ds_cases >= 0 else None
    )
    if ds_case_count is None and summary_case_rows:
        ds_case_count = len(summary_case_rows)
    if (
        ds_case_count is None
        and raw_state not in ("RUNNING", "STOPPED")
        and inferred_cases is not None
    ):
        ds_case_count = inferred_cases
    scheduled_count = counts_out.get("scheduled")
    if (
        raw_state not in ("RUNNING", "STOPPED")
        and ds_case_count is None
        and inf_trials is not None
        and inf_trials >= 1
        and isinstance(scheduled_count, int)
        and scheduled_count >= 0
        and scheduled_count % inf_trials == 0
    ):
        ds_case_count = scheduled_count // inf_trials
    if (
        raw_state not in ("RUNNING", "STOPPED")
        and inf_trials is None
        and ds_case_count is not None
        and ds_case_count > 0
        and isinstance(scheduled_count, int)
        and scheduled_count >= ds_case_count
        and scheduled_count % ds_case_count == 0
    ):
        inf_trials = scheduled_count // ds_case_count
    ds_block: dict[str, Any] = {
        "id": ds_id,
        "name": _as_str(ds_map.get("name")) or ds_id,
        "version": _as_str(ds_map.get("version")),
    }
    if ds_case_count is not None:
        ds_block["case_count"] = ds_case_count

    raw_candidate = run_doc.get("candidate")
    cand_map = dict(raw_candidate) if isinstance(raw_candidate, Mapping) else {}

    labels_out: dict[str, str] = {}
    if isinstance(raw_labels, Mapping):
        for lk, lv in raw_labels.items():
            if lv is not None:
                labels_out[str(lk)] = str(lv).lower() if isinstance(lv, bool) else str(lv)
    if legacy_stopped:
        labels_out.pop("stopped", None)
    fp_val = _as_str(cand_map.get("fingerprint") or agent_map.get("fingerprint"))
    if fp_val:
        labels_out.setdefault("fingerprint", fp_val)
    if run_doc.get("baseline") is True:
        labels_out.setdefault("baseline", "true")
    # A bundle's source is a plain name, whoever wrote it. Legacy persisted Harbor
    # `run.json` files omitted both `source` and `labels.source`; default to "harbor" for those.
    raw_source = _as_str(run_doc.get("source"))
    if raw_source or engine_name == "harbor":
        labels_out.setdefault("source", raw_source or "harbor")

    chosen_experiment = _as_str(run_doc.get("experiment") or run_doc.get("job"))
    batch_id = _as_str(run_doc.get("batch_id")) or chosen_experiment

    all_crashed = eval_verdicts.is_all_crashed_run(
        {"state": raw_state, "counts": counts_out, "is_control": is_control_run}
    )
    if all_crashed:
        # Legacy pre-converted run.json files stored pass_rate=0.0 with 0 graded trials.
        for metric in metrics_out:
            metric["pass_rate"] = None
    raw_stored_verdict = (_as_str(run_doc.get("verdict")) or "").upper()
    stored_verdict: str | None = (
        None
        if all_crashed
        else (raw_stored_verdict if raw_stored_verdict in _VALID_RUN_VERDICTS else None)
    )
    stored_case_counts = _stored_rfc_case_counts(run_doc)
    if all_crashed and stored_case_counts is not None:
        stored_case_counts = (
            {"cases_total": stored_case_counts["cases_total"]}
            if "cases_total" in stored_case_counts
            else None
        )

    # Stored verdict and case counts flow through for every state; recompute
    # only when missing on a finished, non-stopped run.
    computed_info: tuple[dict[str, int], str] | None = None
    if (stored_verdict is None or stored_case_counts is None) and raw_state not in (
        "RUNNING",
        "STOPPED",
    ):
        computed_info = _compute_rfc_case_verdict(
            run_doc,
            run_id,
            traj_rows,
            raw_ann_records,
            counts_out,
        )

    if stored_case_counts is not None:
        counts_out.update(stored_case_counts)
    elif computed_info is not None:
        counts_out.update(computed_info[0])
    elif cases and raw_state not in ("RUNNING", "STOPPED"):
        try:
            fallback_case_counts = summarize_case_verdicts(
                cases,
                declared_thresholds=declared_thresholds,
                declared_directions=declared_directions,
                grading=run_doc.get("grading")
                if isinstance(run_doc.get("grading"), Mapping)
                else None,
            )
        except Exception as exc:
            notes.append(f"Ignored malformed grading on {source_path}: {exc}")
            fallback_case_counts = None
        if fallback_case_counts is not None:
            counts_out.update(fallback_case_counts)

    if (
        not cases
        and raw_state not in ("RUNNING", "STOPPED")
        and isinstance(raw_counts, Mapping)
    ):
        raw_scored = _as_int(raw_counts.get("scored"))
        if raw_scored is not None and raw_scored > 0:
            non_binary = max(
                0,
                counts_out["total"]
                - counts_out["infra_excluded"]
                - counts_out["errored"]
                - counts_out["passed"]
                - counts_out["failed"],
            )
            graded_cnt = min(
                raw_scored - counts_out["passed"] - counts_out["failed"],
                non_binary,
            )
            if graded_cnt > 0:
                counts_out["scored"] = graded_cnt

    run_verdict = stored_verdict or (
        computed_info[1] if computed_info is not None else None
    )

    run_record: dict[str, Any] = {
        "run_id": run_id,
        "kind": raw_kind,
        "state": raw_state,
        **({"verdict": run_verdict} if run_verdict is not None else {}),
        "engine": engine_name,
        "engine_version": engine_ver,
        "trajectory_format": raw_tf,
        "experiment": chosen_experiment,
        "batch_id": batch_id,
        "display_name": _as_str(run_doc.get("display_name")),
        "created_at": _as_str(
            run_doc.get("started_at")
            or run_doc.get("created_at")
            or run_doc.get("create_time")
        ),
        "finished_at": _as_str(run_doc.get("finished_at") or run_doc.get("end_time")),
        "source_path": source_path,
        "agent": agent_block,
        "code": code_block,
        "dataset": ds_block,
        "metrics": metrics_out,
        "counts": counts_out,
        "usage": usage_out,
        "labels": labels_out,
        **read_conversion_flags(run_doc, run_id),
    }
    raw_scoring_mode = _as_str(run_doc.get("scoring_mode"))
    if raw_scoring_mode in ("binary", "graded"):
        run_record["scoring_mode"] = raw_scoring_mode
    if isinstance(run_doc.get("runnable_locally"), bool):
        run_record["runnable_locally"] = run_doc["runnable_locally"]
    if run_doc.get("is_control") is True or labels_out.get("control") == "true":
        run_record["is_control"] = True
    job_id_val = _as_str(
        run_doc.get("job_id") or run_doc.get("job") or labels_out.get("job")
    )
    if job_id_val is not None:
        run_record["job_id"] = job_id_val
    revision = _as_int(run_doc.get("revision")) or _as_int(summary_map.get("revision"))
    if revision is not None and revision >= 1:
        run_record["revision"] = revision
    n_retries = _as_int(run_doc.get("n_retries"))
    if n_retries is not None and n_retries >= 0:
        run_record["n_retries"] = n_retries
    updated_at = _as_str(run_doc.get("updated_at"))
    if updated_at is not None:
        run_record["updated_at"] = updated_at
    err_rate = _as_float(run_doc.get("error_rate"))
    if err_rate is None:
        err_rate = _as_float(summary_map.get("error_rate"))
    if err_rate is not None:
        run_record["error_rate"] = round(err_rate, 6)
    run_error = _as_str(run_doc.get("error"))
    if run_error is not None:
        run_record["error"] = run_error
    if (
        inf_model is not None
        or inf_configured_model is not None
        or (inf_trials is not None and inf_trials >= 1)
    ):
        inf_out: dict[str, Any] = {}
        if inf_model is not None:
            inf_out["model"] = inf_model
        if inf_configured_model is not None:
            inf_out["configured_model"] = inf_configured_model
        if inf_trials is not None and inf_trials >= 1:
            inf_out["trials_per_case"] = inf_trials
        run_record["inference"] = inf_out
    if "verdict" not in run_record:
        verdict_input: dict[str, Any] = (
            {**run_record, "grading": run_doc["grading"]}
            if isinstance(run_doc.get("grading"), Mapping)
            else dict(run_record)
        )
        top_fail_under = eval_verdicts.normalize_fail_under(run_doc.get("fail_under"))
        if top_fail_under is not None:
            verdict_input["fail_under"] = top_fail_under
        derived_verdict = eval_verdicts.derive_run_verdict(verdict_input)
        if derived_verdict is not None:
            run_record["verdict"] = derived_verdict
    case_sources = [extract_cost_source(tr) for tr in traj_rows] if traj_rows else None
    run_cost_source = extract_cost_source(run_doc)
    pre_reprice_usage = run_record.get("usage")
    run_record, cases = reprice_eval_bundle(
        run_record,
        cases,
        case_cost_sources=case_sources,
        run_cost_source=run_cost_source,
    )
    cases = attach_case_cost_splits(run_record, cases)
    run_usage = run_record.get("usage")
    if isinstance(run_usage, Mapping):
        update_split = False
        run_cost_split: dict[str, float] | None = None
        if cases:
            update_split = True
            run_cost_split = _aggregate_cost_splits(cases)
        elif (
            run_cost_source not in ("reported", "billed")
            and run_usage is not pre_reprice_usage
        ):
            # Repriced run.json-only bundles must not keep stale cost_split values.
            update_split = True
            if _is_costed_case(run_usage):
                agent = run_record.get("agent")
                model = agent.get("model") if isinstance(agent, Mapping) else None
                started_at = run_record.get("created_at") or run_record.get("finished_at")
                split_usage = {k: v for k, v in run_usage.items() if k != "calls"}
                raw_split = case_cost_split(
                    split_usage,
                    model=model if isinstance(model, str) else None,
                    started_at=started_at if isinstance(started_at, str) else None,
                )
                if raw_split is not None:
                    run_cost_split = {k: round(v, 6) for k, v in raw_split.items()}
        if update_split:
            if run_cost_split is not None:
                run_record = {
                    **run_record,
                    "usage": {**run_usage, "cost_split": run_cost_split},
                }
            elif "cost_split" in run_usage:
                cleaned_usage = {k: v for k, v in run_usage.items() if k != "cost_split"}
                run_record = {**run_record, "usage": cleaned_usage}
    return NormalizedBundle(
        run=run_record,
        cases=cases,
    )


def normalize_legacy_grade_result(
    raw: Mapping[str, Any],
    *,
    run_id: str,
    source_path: str,
    created_at: str | None = None,
    agent_name: str | None = None,
    framework: str | None = None,
    declared_thresholds: Mapping[str, float] | None = None,
    dataset_id: str | None = None,
    dataset_name: str | None = None,
    dataset_version: str | None = None,
    fallback_dataset_rows: Sequence[Mapping[str, Any]] = (),
    notes: list[str] | None = None,
) -> NormalizedBundle:
    """Adapt a parsed legacy `EvaluationResult` mapping into a `NormalizedBundle`."""
    eff_notes = notes if notes is not None else []
    cleaned = sanitize_finite(raw)
    doc = dict(cleaned) if isinstance(cleaned, Mapping) else {}
    declared_order, grading_thresholds, grading_producers, declared_directions = (
        _extract_rfc_grading_defs(doc)
    )
    eff_thresholds: dict[str, float] = (
        dict(declared_thresholds) if declared_thresholds else {}
    )
    for g_name, g_thr in grading_thresholds.items():
        if g_thr is not None:
            eff_thresholds[g_name] = g_thr
    eff_created_at = _parse_results_timestamp(run_id) or created_at

    raw_meta = doc.get("metadata")
    meta_map = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    raw_ds_rows = meta_map.get("dataset")
    ds_rows: list[dict[str, Any]] = (
        [dict(r) for r in raw_ds_rows if isinstance(r, Mapping)]
        if isinstance(raw_ds_rows, list)
        else []
    )
    if not ds_rows and fallback_dataset_rows:
        ds_rows = [dict(r) for r in fallback_dataset_rows]

    raw_case_results = doc.get("eval_case_results")
    case_results_list = (
        [dict(c) for c in raw_case_results if isinstance(c, Mapping)]
        if isinstance(raw_case_results, list)
        else []
    )

    cases: list[dict[str, Any]] = []
    case_versions: dict[str, str] = {}
    synthesized_ids = 0
    # eval_case_index points into evaluation_dataset[0], as the SDK reads it.
    raw_eds = doc.get("evaluation_dataset")
    first_ds = raw_eds[0] if isinstance(raw_eds, list) and raw_eds else None
    eds_cases: list[Mapping[str, Any]] = [
        c
        for c in (
            (first_ds.get("eval_cases") or []) if isinstance(first_ds, Mapping) else []
        )
        if isinstance(c, Mapping)
    ]
    ds_case_ids: list[Any] = [c.get("eval_case_id") for c in eds_cases]

    for pos, case_res in enumerate(case_results_list):
        raw_idx = case_res.get("eval_case_index")
        idx = int(raw_idx) if isinstance(raw_idx, int) and raw_idx >= 0 else pos
        row = ds_rows[idx] if idx < len(ds_rows) else {}
        eds_case = eds_cases[idx] if idx < len(eds_cases) else {}

        raw_cid = row.get("eval_case_id") or row.get("id") or case_res.get("eval_case_id")
        if not raw_cid and idx < len(ds_case_ids):
            raw_cid = ds_case_ids[idx]
        if isinstance(raw_cid, str) and raw_cid.strip():
            case_id = raw_cid.strip()
        else:
            synthesized_ids += 1
            case_id = deterministic_case_id(
                {
                    "index": idx,
                    "prompt": row.get("prompt"),
                    "reference": row.get("reference"),
                    "agent_data": row.get("agent_data"),
                }
            )
        case_versions[case_id] = compute_case_version(
            {
                "eval_case_id": case_id,
                "prompt": row.get("prompt"),
                "reference": row.get("reference"),
                "agent_data": row.get("agent_data"),
            }
        )

        raw_candidates = case_res.get("response_candidate_results")
        cand_list = (
            [dict(rc) for rc in raw_candidates if isinstance(rc, Mapping)]
            if isinstance(raw_candidates, list)
            else []
        )
        first_cand = cand_list[0] if cand_list else {}
        raw_m_results = first_cand.get("metric_results")
        m_results = dict(raw_m_results) if isinstance(raw_m_results, Mapping) else {}

        annotations: list[dict[str, Any]] = []
        judge_err: str | None = None
        any_failed = False

        for m_name in _ordered_metric_names(m_results, declared_order):
            m_val_raw = m_results[m_name]
            m_val = dict(m_val_raw) if isinstance(m_val_raw, Mapping) else {}
            score_raw = m_val.get("score")
            score = (
                float(score_raw)
                if isinstance(score_raw, (int, float)) and not isinstance(score_raw, bool)
                else None
            )
            explanation = m_val.get("explanation")
            err_msg = m_val.get("error_message")
            thr = eff_thresholds.get(m_name)
            if (
                thr is None
                and isinstance(m_val.get("threshold"), (int, float))
                and not isinstance(m_val.get("threshold"), bool)
            ):
                thr = float(m_val["threshold"])
                eff_thresholds[m_name] = thr
            m_producer = grading_producers.get(m_name, "EVALUATOR_MODEL")
            m_direction = _metric_direction(m_name, declared_directions)

            if score is None and (
                m_val.get("not_applicable") is True
                or (isinstance(err_msg, str) and is_no_applicable_rubric_message(err_msg))
            ):
                annotations.append(
                    {
                        "key": f"metric/{m_name}",
                        "producer": m_producer,
                        "verdict": "INFORMATIONAL",
                        "score": None,
                        "threshold": thr,
                        "passed": None,
                        "comment": str(explanation)
                        if isinstance(explanation, str) and explanation
                        else "Not applicable",
                    }
                )
                continue

            if isinstance(err_msg, str) and err_msg.strip() and score is None:
                judge_err = err_msg.strip()
                annotations.append(
                    {
                        "key": f"metric/{m_name}",
                        "producer": m_producer,
                        "verdict": "NEEDS_REVIEW",
                        "score": None,
                        "threshold": thr,
                        "passed": None,
                        "comment": judge_err,
                    }
                )
                continue

            passed_flag: bool | None = None
            if score is not None:
                if thr is not None:
                    passed_flag = _score_meets_threshold(score, thr, m_direction)
                elif m_direction == "lower":
                    passed_flag = score <= 0.5 if 0.0 <= score <= 1.0 else None
                elif 0.0 <= score <= 1.0:
                    passed_flag = score >= 0.5
                else:
                    passed_flag = score > 0.0
                if passed_flag is False:
                    any_failed = True
                verdict = (
                    "INFORMATIONAL"
                    if passed_flag is None
                    else ("POSITIVE" if passed_flag else "NEGATIVE")
                )
            else:
                verdict = "INFORMATIONAL"

            annotations.append(
                {
                    "key": f"metric/{m_name}",
                    "producer": m_producer,
                    "verdict": verdict,
                    "score": score,
                    "threshold": thr,
                    "passed": passed_flag,
                    "comment": str(explanation)
                    if isinstance(explanation, str) and explanation
                    else None,
                }
            )

        if judge_err and not any(a.get("score") is not None for a in annotations):
            status = "JUDGE_ERROR"
            outcome = "error"
            error_text = judge_err
        elif any_failed:
            status = "OK"
            outcome = "fail"
            error_text = None
        else:
            status = "OK"
            outcome = "pass"
            error_text = None

        case_duration = (
            _as_float(case_res.get("duration_seconds"))
            if case_res.get("duration_seconds") is not None
            else _as_float(row.get("duration_seconds"))
        )
        if case_duration is None:
            case_duration = _extract_agent_data_duration_seconds(
                eds_case.get("agent_data")
            )
        if case_duration is None:
            case_duration = _extract_agent_data_duration_seconds(row.get("agent_data"))

        cases.append(
            {
                "case_id": case_id,
                "sample_index": 0,
                "outcome": outcome,
                "status": status,
                "trajectory_id": f"eval:{run_id}:{case_id}:0",
                "excluded_reason": None,
                "error": error_text,
                "duration_seconds": case_duration,
                "usage": {
                    "input_tokens": None,
                    "cache_tokens": None,
                    "output_tokens": None,
                    "cost_usd": None,
                },
                "annotations": annotations,
            }
        )

    if synthesized_ids:
        eff_notes.append(
            f"Synthesized deterministic case-<hash> IDs for {synthesized_ids} case(s) "
            f"in legacy result '{source_path}'."
        )

    # Only carry thresholds for metrics this run actually declared or measured,
    # never injecting unrelated metrics from the repo's default eval_config.yaml.
    observed_metrics = {
        str(ann.get("key") or "").removeprefix("metric/")
        for case in cases
        for ann in (case.get("annotations") or [])
        if isinstance(ann, Mapping) and ann.get("key")
    }
    run_metric_names = set(grading_thresholds) | observed_metrics
    run_thresholds = {k: v for k, v in eff_thresholds.items() if k in run_metric_names}

    metrics_out, counts_out, usage_out = summarize_cases(
        cases,
        producer_default="EVALUATOR_MODEL",
        declared_thresholds=run_thresholds,
        declared_order=declared_order,
        declared_producers=grading_producers,
        declared_directions=declared_directions,
    )

    # Backfill summary_metrics when `eval_case_results` is absent or empty.
    if not metrics_out:
        raw_summary = doc.get("summary_metrics")
        if isinstance(raw_summary, list):
            summary_by_name: dict[str, dict[str, Any]] = {}
            summary_order: list[str] = []
            for sm in raw_summary:
                if not isinstance(sm, Mapping):
                    continue
                m_name = sm.get("metric_name")
                if not isinstance(m_name, str) or not m_name:
                    continue
                mean_raw = sm.get("mean_score")
                mean_v = (
                    round(float(mean_raw), 4)
                    if isinstance(mean_raw, (int, float))
                    and not isinstance(mean_raw, bool)
                    else None
                )
                thr = eff_thresholds.get(m_name)
                if m_name not in summary_by_name:
                    summary_order.append(m_name)
                summary_by_name[m_name] = {
                    "name": m_name,
                    "producer": grading_producers.get(m_name, "EVALUATOR_MODEL"),
                    "direction": _metric_direction(m_name, declared_directions),
                    "threshold": thr,
                    "mean": mean_v,
                    "pass_rate": None,
                }
            order_hint = list(declared_order) + [
                n for n in summary_order if n not in declared_order
            ]
            for m_name in _ordered_metric_names(summary_by_name, order_hint):
                metrics_out.append(summary_by_name[m_name])
    _attach_rfc_metric_metadata(metrics_out, _extract_rfc_metric_metadata(doc))

    labels_out: dict[str, str] = {}
    raw_labels = doc.get("labels")
    if isinstance(raw_labels, Mapping):
        for lk, lv in raw_labels.items():
            if lv is not None:
                labels_out[str(lk)] = str(lv).lower() if isinstance(lv, bool) else str(lv)
    labels_out["source_format"] = "legacy_evaluation_result"

    raw_grading = doc.get("grading")
    grading_ds = (
        raw_grading.get("dataset")
        if isinstance(raw_grading, Mapping)
        and isinstance(raw_grading.get("dataset"), Mapping)
        else {}
    )
    recorded_ds_id = _as_str(grading_ds.get("id")) or _as_str(meta_map.get("dataset_id"))
    recorded_ds_name = _as_str(grading_ds.get("name")) or _as_str(
        meta_map.get("dataset_name")
    )
    recorded_ds_version = _as_str(grading_ds.get("version")) or _as_str(
        meta_map.get("dataset_version")
    )
    if recorded_ds_id:
        eff_dataset_id = recorded_ds_id
        eff_dataset_name = recorded_ds_name or recorded_ds_id
    else:
        eff_dataset_id = _as_str(dataset_id) or "eval-dataset"
        eff_dataset_name = recorded_ds_name or _as_str(dataset_name) or eff_dataset_id

    fallback_ds_version = (
        compute_dataset_version(case_versions) if case_versions else None
    )
    ds_version = recorded_ds_version or _as_str(dataset_version) or fallback_ds_version
    inferred_cases, inferred_trials = infer_case_and_trial_counts(cases)
    raw_legacy_case_count = _as_int(grading_ds.get("case_count"))
    if raw_legacy_case_count is None:
        raw_legacy_case_count = _as_int(meta_map.get("case_count"))
    legacy_case_count = (
        raw_legacy_case_count
        if raw_legacy_case_count is not None and raw_legacy_case_count >= 0
        else inferred_cases
    )
    legacy_ds_block: dict[str, Any] = {
        "id": eff_dataset_id,
        "name": eff_dataset_name,
        "version": ds_version,
    }
    if legacy_case_count is not None:
        legacy_ds_block["case_count"] = legacy_case_count
    run_record: dict[str, Any] = {
        "run_id": run_id,
        "kind": "inference_and_grade",
        "state": "COMPLETED",
        "engine": "agents-cli",
        "engine_version": None,
        "trajectory_format": "agentdata",
        "experiment": None,
        "batch_id": None,
        "display_name": None,
        "created_at": eff_created_at,
        "finished_at": eff_created_at,
        "source_path": source_path,
        "agent": {
            "name": agent_name or "local-agent",
            "framework": framework,
            "model": None,
            "definition_version": None,
        },
        "code": {
            "commit": _as_str(meta_map.get("commit")),
            "branch": _as_str(meta_map.get("branch")),
            "dirty": meta_map.get("dirty")
            if isinstance(meta_map.get("dirty"), bool)
            else None,
        },
        "dataset": legacy_ds_block,
        "metrics": metrics_out,
        "counts": counts_out,
        "usage": usage_out,
        "labels": labels_out,
    }
    if inferred_trials is not None and inferred_trials >= 1:
        run_record["inference"] = {"trials_per_case": inferred_trials}
    legacy_verdict = eval_verdicts.derive_run_verdict(run_record)
    if legacy_verdict is not None:
        run_record["verdict"] = legacy_verdict
    return NormalizedBundle(run=run_record, cases=cases)


_VALID_RUN_VERDICTS = frozenset({"PASS", "FAIL", "INCONCLUSIVE"})


def _stored_rfc_case_counts(
    run_doc: Mapping[str, Any],
) -> dict[str, int] | None:
    """Read stored case-level counts from `run.json`, avoiding re-validation."""
    raw_counts = run_doc.get("counts")
    if not isinstance(raw_counts, Mapping):
        return None
    cases_total = _as_int(raw_counts.get("cases_total"))
    cases_passed = _as_int(raw_counts.get("cases_passed"))
    cases_failed = _as_int(raw_counts.get("cases_failed"))
    if (
        cases_total is None
        or cases_total <= 0
        or cases_passed is None
        or cases_passed < 0
        or cases_failed is None
        or cases_failed < 0
    ):
        return None
    return {
        "cases_total": cases_total,
        "cases_passed": cases_passed,
        "cases_failed": cases_failed,
    }


def _compute_rfc_case_verdict(
    run_doc: Mapping[str, Any],
    run_id: str,
    traj_rows: Sequence[Mapping[str, Any]],
    raw_ann_records: Sequence[Mapping[str, Any]],
    counts_out: Mapping[str, Any],
) -> tuple[dict[str, int], str] | None:
    """Derive case-level counts and canonical `eval run` verdict via `google.agent_eval.verdicts.bundle_verdict`."""
    raw_grading = run_doc.get("grading")
    if not isinstance(raw_grading, Mapping) or not traj_rows:
        return None
    try:
        from google.agent_eval import (
            records as eval_records,
        )
        from google.agent_eval import (
            verdicts as eval_verdicts,
        )
    except ImportError:
        return None
    try:
        grading_obj = eval_records.Grading.model_validate(raw_grading)
    except Exception:
        return None
    if not grading_obj.metrics:
        return None

    index_entries = []
    for tr in traj_rows:
        cid = _as_str(tr.get("case_id") or tr.get("eval_case_id")) or "unknown"
        s_idx = _trial_index_from(tr)
        tid = _as_str(tr.get("trajectory_id")) or f"eval:{run_id}:{cid}:{s_idx}"
        entry_dict = {
            **tr,
            "trajectory_id": tid,
            "run_id": _as_str(tr.get("run_id")) or run_id,
            "case_id": cid,
            "trial_index": s_idx,
        }
        try:
            index_entries.append(eval_records.IndexEntry.model_validate(entry_dict))
        except Exception:
            continue
    if not index_entries:
        return None

    annotations = []
    for row in raw_ann_records:
        try:
            annotations.append(eval_records.Annotation.model_validate(row))
        except Exception:
            continue

    # Match `case_verdicts` only when annotations use RFC producer identifiers (`metric:<name>@<version>`)
    # or no scored annotations were present (e.g. all crashed / ungraded).
    expected_producers = {
        eval_records.metric_key(m.name): eval_records.producer_identifier(
            m.name, m.version
        )
        for m in grading_obj.metrics
    }
    matched_anns = [
        a for a in annotations if expected_producers.get(a.key) == a.producer.identifier
    ]
    if raw_ann_records and not matched_anns:
        return None

    judge_errors = _as_int(counts_out.get("judge_errors")) or 0
    try:
        decision = eval_verdicts.bundle_verdict(
            index_entries,
            annotations,
            grading_obj,
            judge_errors=judge_errors,
            fail_under=grading_obj.fail_under,
        )
    except Exception:
        return None
    if decision.total_cases == 0 or decision.status is None:
        return None
    return (
        {
            "cases_total": decision.total_cases,
            "cases_passed": decision.passed_cases,
            "cases_failed": decision.failed_cases,
        },
        decision.status,
    )


def _case_verdict_statuses(
    cases: Sequence[Mapping[str, Any]],
    *,
    declared_thresholds: Mapping[str, float | None] | None,
    declared_directions: Mapping[str, str] | None = None,
    grading: Mapping[str, Any] | None = None,
) -> dict[str, str] | None:
    """Per-case verdict status (`PASSED`/`FAILED`/`NOT_EVALUATED`) via `google.agent_eval.verdicts.case_verdicts`.

    Returns None when no pass criteria are declared (no metric threshold, no
    cross-trial pass-count rule, and no `fail_under`) or `cases` is empty.
    """
    if not cases:
        return None
    try:
        from google.agent_eval import (
            records as eval_records,
        )
        from google.agent_eval import (
            verdicts as eval_verdicts,
        )
    except ImportError:
        return None

    metric_order: list[str] = []
    thresholds_map: dict[str, float | None] = {}
    directions_map: dict[str, str] = {}
    if isinstance(grading, Mapping) and isinstance(grading.get("metrics"), list):
        for item in grading["metrics"]:
            if not isinstance(item, Mapping):
                continue
            nm = _as_str(item.get("name"))
            if not nm:
                continue
            if nm not in metric_order:
                metric_order.append(nm)
            thresholds_map[nm] = _as_float(item.get("threshold"))
            raw_dir = (_as_str(item.get("direction")) or "").lower()
            directions_map[nm] = "lower" if raw_dir == "lower" else "higher"
    for nm, thr in (declared_thresholds or {}).items():
        if nm not in metric_order:
            metric_order.append(nm)
        thresholds_map[nm] = (
            float(thr)
            if isinstance(thr, (int, float)) and not isinstance(thr, bool)
            else None
        )
    for nm, raw_dir in (declared_directions or {}).items():
        directions_map[nm] = "lower" if str(raw_dir).lower() == "lower" else "higher"

    grading_metrics = [
        eval_records.GradingMetric(
            name=nm,
            kind="code",
            version="v1",
            direction="lower"
            if directions_map.get(nm, _metric_direction(nm, declared_directions))
            == "lower"
            else "higher",
            threshold=thresholds_map.get(nm),
        )
        for nm in metric_order
    ]
    grading_kwargs: dict[str, Any] = {"metrics": grading_metrics}
    if isinstance(grading, Mapping):
        for key in ("multi_trial_config", "trial_rule", "samples"):
            val = grading.get(key)
            if isinstance(val, Mapping):
                grading_kwargs[key] = dict(val)
        fail_under = eval_verdicts.normalize_fail_under(grading.get("fail_under"))
        if fail_under is not None:
            grading_kwargs["fail_under"] = fail_under
    grading_obj = eval_records.Grading(**grading_kwargs)

    samples_rule = (
        grading_obj.multi_trial_config
        or grading_obj.trial_rule
        or grading_obj.samples
        or {}
    )
    has_criteria = (
        any(m.threshold is not None for m in grading_obj.metrics)
        or eval_verdicts.has_pass_count_rules(samples_rule)
        or grading_obj.fail_under is not None
    )
    if not has_criteria:
        return None

    metric_by_name = {m.name: m for m in grading_obj.metrics}
    index_entries: list[eval_records.IndexEntry] = []
    annotations: list[eval_records.Annotation] = []
    seen_tids: set[str] = set()
    for idx, row in enumerate(cases):
        cid = _as_str(row.get("case_id")) or "unknown"
        s_idx = _trial_index_from(row, idx)
        raw_tid = _as_str(row.get("trajectory_id")) or f"eval:summary:{cid}:{s_idx}"
        tid = raw_tid if raw_tid not in seen_tids else f"{raw_tid}#{idx}"
        seen_tids.add(tid)
        raw_st = _as_str(row.get("status")) or "OK"
        if raw_st == "AGENT_ERROR":
            status = "AGENT_ERROR"
        elif raw_st == "JUDGE_ERROR":
            status = "JUDGE_ERROR"
        elif raw_st == "INFRA_EXCLUDED":
            status = "INFRA_EXCLUDED"
        else:
            status = "OK"
        index_entries.append(
            eval_records.IndexEntry(
                trajectory_id=tid,
                run_id="summary",
                case_id=cid,
                trial_index=s_idx,
                status=status,
            )
        )
        if status in ("AGENT_ERROR", "INFRA_EXCLUDED"):
            continue
        raw_anns = row.get("annotations")
        if not isinstance(raw_anns, list):
            continue
        for a_idx, raw_ann in enumerate(raw_anns):
            if not isinstance(raw_ann, Mapping):
                continue
            ann: Any = raw_ann
            prod = _as_str(ann.get("producer")) or "EVALUATOR_MODEL"
            if prod not in ("EVALUATOR_MODEL", "DETERMINISTIC_RULE", "BENCHMARK_ORACLE"):
                continue
            key = str(ann.get("key") or "")
            m_name = key.removeprefix("metric/") if key.startswith("metric/") else key
            m_entry = metric_by_name.get(m_name)
            if m_entry is None:
                continue
            sc = _as_float(ann.get("score"))
            ps = ann.get("passed") if isinstance(ann.get("passed"), bool) else None
            not_app = ann.get("not_applicable") is True
            thr = m_entry.threshold
            direction = m_entry.direction or "higher"
            ann_verdict: eval_records.Verdict | None
            if status == "JUDGE_ERROR" and sc is None:
                ann_verdict = None
            elif not_app:
                ann_verdict = None
            elif thr is None:
                ann_verdict = eval_records.VERDICT_INFORMATIONAL
            elif sc is not None:
                meets = _score_meets_threshold(sc, thr, direction)
                ann_verdict = (
                    eval_records.VERDICT_POSITIVE
                    if meets
                    else eval_records.VERDICT_NEGATIVE
                )
            elif ps is not None:
                ann_verdict = (
                    eval_records.VERDICT_POSITIVE if ps else eval_records.VERDICT_NEGATIVE
                )
            else:
                ann_verdict = None
            data_status = (
                eval_records.STATUS_NOT_APPLICABLE
                if not_app
                else (
                    eval_records.STATUS_JUDGE_ERROR
                    if status == "JUDGE_ERROR"
                    else eval_records.STATUS_OK
                )
            )
            producer_ref = eval_records.ResourceReference(
                type=prod,
                identifier=eval_records.producer_identifier(m_name, m_entry.version),
            )
            annotations.append(
                eval_records.Annotation(
                    annotation_id=f"s-{idx}-{a_idx}-{m_name}",
                    trajectory_id=tid,
                    key=eval_records.metric_key(m_name),
                    producer=producer_ref,
                    score=sc,
                    verdict=ann_verdict,
                    data={"status": data_status},
                )
            )
            raw_turns = ann.get("invocation_scores")
            if isinstance(raw_turns, (list, tuple)):
                for t_idx, t_val in enumerate(raw_turns):
                    t_sc = _as_float(t_val)
                    annotations.append(
                        eval_records.Annotation(
                            annotation_id=f"s-{idx}-{a_idx}-{m_name}-t{t_idx}",
                            trajectory_id=tid,
                            step_number=t_idx,
                            key=eval_records.metric_key(m_name),
                            producer=producer_ref,
                            score=t_sc,
                            verdict=ann_verdict,
                            data={"status": data_status, "turn_index": t_idx},
                        )
                    )

    if eval_verdicts.is_all_crashed_index(index_entries):
        return None

    verdicts = eval_verdicts.case_verdicts(index_entries, annotations, grading_obj)
    return {v.case_id: v.final_status for v in verdicts}


def summarize_case_verdicts(
    cases: Sequence[Mapping[str, Any]],
    *,
    declared_thresholds: Mapping[str, float | None] | None,
    declared_directions: Mapping[str, str] | None = None,
    grading: Mapping[str, Any] | None = None,
) -> dict[str, int] | None:
    """Compute case-level `cases_total` / `cases_passed` / `cases_failed` via `case_verdicts`.

    Returns None when no pass criteria are declared (no metric threshold, no
    cross-trial pass-count rule, and no `fail_under`) or `cases` is empty.
    """
    statuses = _case_verdict_statuses(
        cases,
        declared_thresholds=declared_thresholds,
        declared_directions=declared_directions,
        grading=grading,
    )
    if statuses is None:
        return None
    return {
        "cases_total": len(statuses),
        "cases_passed": sum(s == "PASSED" for s in statuses.values()),
        "cases_failed": sum(s == "FAILED" for s in statuses.values()),
    }


def _extract_rfc_grading_defs(
    run_doc: Mapping[str, Any],
) -> tuple[list[str], dict[str, float | None], dict[str, str], dict[str, str]]:
    order: list[str] = []
    thresholds: dict[str, float | None] = {}
    producers: dict[str, str] = {}
    directions: dict[str, str] = {}
    raw_grading = run_doc.get("grading")
    if isinstance(raw_grading, Mapping):
        raw_metrics = raw_grading.get("metrics")
        if isinstance(raw_metrics, list):
            for m in raw_metrics:
                if not isinstance(m, Mapping):
                    continue
                nm = _as_str(m.get("name"))
                if not nm:
                    continue
                if nm not in order:
                    order.append(nm)
                thr = _as_float(m.get("threshold"))
                thresholds[nm] = thr
                kind = (_as_str(m.get("kind") or m.get("producer")) or "").upper()
                if kind in ("DETERMINISTIC_RULE", "CODE", "ANALYZER", "CUSTOM"):
                    producers[nm] = "DETERMINISTIC_RULE"
                elif kind in ("BENCHMARK_ORACLE", "ORACLE", "VERIFIER"):
                    producers[nm] = "BENCHMARK_ORACLE"
                else:
                    producers[nm] = "EVALUATOR_MODEL"
                raw_dir = (_as_str(m.get("direction")) or "").lower()
                directions[nm] = "lower" if raw_dir == "lower" else "higher"
    return order, thresholds, producers, directions


def _annotation_slot_key(
    row: Mapping[str, Any], raw_refs: Any, refs: Mapping[str, Any]
) -> tuple[str | None, str | None, int, str, Any, Any] | None:
    """Stable identity for one metric score slot so `scores.jsonl` overrides legacy files."""
    key = _as_str(row.get("key"))
    if not key:
        m_name = _as_str(row.get("metric_name") or row.get("metric"))
        if m_name:
            key = f"metric/{m_name}"
    if not key:
        return None
    t_id = _as_str(refs.get("trajectory_id") or row.get("trajectory_id"))
    c_id = _extract_case_id_from_refs(raw_refs) or _as_str(
        row.get("case_id") or row.get("eval_case_id")
    )
    if not t_id and not c_id:
        return None
    s_idx = _trial_index_from(refs, _trial_index_from(row))
    step_num = (
        row.get("step_number")
        if row.get("step_number") is not None
        else refs.get("step_number")
    )
    action_id = (
        row.get("action_id")
        if row.get("action_id") is not None
        else refs.get("action_id")
    )
    return (t_id, None if t_id else c_id, 0 if t_id else s_idx, key, step_num, action_id)


def infer_case_and_trial_counts(
    cases: Sequence[Mapping[str, Any]],
) -> tuple[int | None, int | None]:
    """Derive ``(case_count, trials_per_case)`` from normalized case/trial rows."""
    if not cases:
        return None, None
    per_case: dict[str, int] = {}
    max_sample_index = 0
    for item in cases:
        cid = _as_str(item.get("case_id") or item.get("case"))
        if cid:
            per_case[cid] = per_case.get(cid, 0) + 1
        sidx = _as_int(item.get("sample_index"))
        if sidx is not None and sidx > max_sample_index:
            max_sample_index = sidx
    if not per_case:
        return None, None
    return len(per_case), max(max(per_case.values()), max_sample_index + 1)


def _summary_case_pass_fail_counts(summary_map: Mapping[str, Any]) -> tuple[int, int]:
    """Sum passed and failed trial counts from `multirun_summary.json` `cases[]`."""
    passed = 0
    failed = 0
    raw_cases = summary_map.get("cases")
    if isinstance(raw_cases, list):
        for item in raw_cases:
            if not isinstance(item, Mapping):
                continue
            p_val = _as_int(item.get("passed"))
            f_val = _as_int(item.get("failed"))
            if p_val is not None and p_val > 0:
                passed += p_val
            if f_val is not None and f_val > 0:
                failed += f_val
    return passed, failed


def _metrics_from_multirun_summary(
    raw_metrics: Sequence[Any],
    *,
    declared_order: Sequence[str],
    declared_thresholds: Mapping[str, float | None],
    declared_producers: Mapping[str, str],
    declared_directions: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Build normalized metric summaries from `multirun_summary.json` `metrics[]`."""
    by_name: dict[str, dict[str, Any]] = {}
    summary_order: list[str] = []
    for item in raw_metrics:
        if not isinstance(item, Mapping):
            continue
        raw_key = _as_str(item.get("key") or item.get("name"))
        if not raw_key:
            continue
        m_name = raw_key.removeprefix("metric/")
        m_mean = _as_float(item.get("mean"))
        m_pr = _as_float(item.get("pass_rate"))
        if m_name not in by_name:
            summary_order.append(m_name)
        by_name[m_name] = {
            "name": m_name,
            "producer": declared_producers.get(m_name, "DETERMINISTIC_RULE"),
            "direction": _metric_direction(m_name, declared_directions),
            "threshold": declared_thresholds.get(m_name),
            "mean": round(m_mean, 4) if m_mean is not None else None,
            "pass_rate": round(m_pr, 4) if m_pr is not None else None,
        }
    if not by_name:
        return []
    order_hint = list(declared_order) + [
        n for n in summary_order if n not in declared_order
    ]
    all_names = list(by_name) + [n for n in declared_order if n not in by_name]
    out: list[dict[str, Any]] = []
    for m_name in _ordered_metric_names(all_names, order_hint):
        if m_name in by_name:
            out.append(by_name[m_name])
        else:
            out.append(
                {
                    "name": m_name,
                    "producer": declared_producers.get(m_name, "DETERMINISTIC_RULE"),
                    "direction": _metric_direction(m_name, declared_directions),
                    "threshold": declared_thresholds.get(m_name),
                    "mean": None,
                    "pass_rate": None,
                }
            )
    return out


def _extract_rfc_metric_metadata(run_doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract optional RFC `metricSummary` fields (`kind`, `version`, `config`)."""
    meta: dict[str, dict[str, Any]] = {}
    raw_grading = run_doc.get("grading")
    if not isinstance(raw_grading, Mapping):
        return meta
    raw_metrics = raw_grading.get("metrics")
    if not isinstance(raw_metrics, list):
        return meta
    for m in raw_metrics:
        if not isinstance(m, Mapping):
            continue
        nm = _as_str(m.get("name"))
        if not nm:
            continue
        info: dict[str, Any] = {}
        raw_kind = (_as_str(m.get("kind")) or "").lower()
        if raw_kind in ("code", "deterministic_rule", "analyzer", "efficiency"):
            info["kind"] = "code"
        elif raw_kind in ("judge", "llm_judge", "evaluator_model"):
            info["kind"] = "llm_judge"
        elif raw_kind == "custom":
            info["kind"] = "custom"
        ver = _as_str(m.get("version"))
        if ver is not None:
            info["version"] = ver
        unit = _as_str(m.get("unit"))
        if unit is not None:
            info["unit"] = unit
        raw_scale = m.get("scale")
        if isinstance(raw_scale, list) and len(raw_scale) == 2:
            lo = _as_float(raw_scale[0])
            hi = _as_float(raw_scale[1])
            if lo is not None and hi is not None:
                info["scale"] = [lo, hi]
        raw_cfg = m.get("config")
        cfg_out: dict[str, Any] = {}
        if isinstance(raw_cfg, Mapping):
            cfg_out = sanitize_agent_config(raw_cfg)
        judge_model = _as_str(m.get("model") or m.get("judge_model"))
        if judge_model and "judge_model" not in cfg_out:
            cfg_out["judge_model"] = judge_model
        if cfg_out:
            info["config"] = cfg_out
        if info:
            meta[nm] = info
    return meta


def _attach_rfc_metric_metadata(
    metrics_out: list[dict[str, Any]],
    metric_meta: Mapping[str, Mapping[str, Any]],
) -> None:
    """Attach optional RFC `kind`, `version`, `unit`, `scale`, and `config` metadata onto metric rows."""
    builtin = builtin_metric_catalog()
    for item in metrics_out:
        name = str(item.get("name") or "")
        extra = metric_meta.get(name) if metric_meta else None
        if extra:
            for key in ("kind", "version", "unit", "scale", "config"):
                if key in extra and key not in item:
                    item[key] = extra[key]
        if "unit" not in item:
            b_info = builtin.get(name)
            if b_info and b_info[1]:
                item["unit"] = b_info[1]


def _normalize_rfc_annotation(
    row: Mapping[str, Any],
    declared_thresholds: Mapping[str, float | None],
    declared_producers: Mapping[str, str],
    declared_directions: Mapping[str, str] | None = None,
    *,
    is_graded_oracle: bool = False,
) -> dict[str, Any] | None:
    key = _as_str(row.get("key"))
    if not key:
        m_name = _as_str(row.get("metric_name") or row.get("metric"))
        if m_name:
            key = f"metric/{m_name}"
    if not key:
        return None
    short_name = key.removeprefix("metric/") if key.startswith("metric/") else key

    raw_prod = row.get("producer")
    if isinstance(raw_prod, Mapping):
        prod_type = _as_str(raw_prod.get("type"))
    else:
        prod_type = _as_str(raw_prod)
    prod = (prod_type or declared_producers.get(short_name) or "EVALUATOR_MODEL").upper()
    if prod not in (
        "EVALUATOR_MODEL",
        "DETERMINISTIC_RULE",
        "BENCHMARK_ORACLE",
        "HUMAN",
        "EXTERNAL",
    ):
        prod = "EXTERNAL"

    raw_data = row.get("data")
    data_map = dict(raw_data) if isinstance(raw_data, Mapping) else {}
    score = _as_float(row.get("score"))
    if score is None:
        score = _as_float(data_map.get("score"))
    thr = _as_float(row.get("threshold"))
    if thr is None:
        thr = _as_float(data_map.get("threshold"))
    if thr is None:
        thr = declared_thresholds.get(short_name)
    if thr is None and prod == "BENCHMARK_ORACLE" and not is_graded_oracle:
        thr = 1.0

    passed_raw = row.get("passed")
    if not isinstance(passed_raw, bool):
        passed_raw = data_map.get("passed")
    passed: bool | None = passed_raw if isinstance(passed_raw, bool) else None

    verdict = (_as_str(row.get("verdict")) or "").upper()
    if (
        prod == "BENCHMARK_ORACLE"
        and is_graded_oracle
        and thr is None
        and score is not None
    ):
        # A graded score is not a pass or a fail.
        passed = None
        verdict = "INFORMATIONAL"
    elif verdict not in ("POSITIVE", "NEGATIVE", "INFORMATIONAL", "NEEDS_REVIEW"):
        if passed is True:
            verdict = "POSITIVE"
        elif passed is False:
            verdict = "NEGATIVE"
        elif score is not None and thr is not None:
            passed = _score_meets_threshold(
                score, thr, _metric_direction(short_name, declared_directions)
            )
            verdict = "POSITIVE" if passed else "NEGATIVE"
        else:
            verdict = "INFORMATIONAL"
    elif passed is None and prod in (
        "EVALUATOR_MODEL",
        "DETERMINISTIC_RULE",
        "BENCHMARK_ORACLE",
    ):
        if verdict == "POSITIVE":
            passed = True
        elif verdict == "NEGATIVE":
            passed = False

    comment = _as_str(row.get("comment") or row.get("explanation"))
    return {
        "key": key,
        "producer": prod,
        "verdict": verdict,
        "score": score,
        "threshold": thr,
        "passed": passed,
        "comment": comment,
    }


def _derive_case_outcome(status: str, annotations: list[dict[str, Any]]) -> str:
    if status == "INFRA_EXCLUDED":
        return "infra"
    if status in ("AGENT_ERROR", "JUDGE_ERROR"):
        return "error"
    metric_anns = [
        a
        for a in annotations
        if a.get("producer")
        in ("EVALUATOR_MODEL", "DETERMINISTIC_RULE", "BENCHMARK_ORACLE")
    ]
    judged = [
        a
        for a in metric_anns
        if isinstance(a.get("passed"), bool)
        or a.get("verdict") in ("POSITIVE", "NEGATIVE")
    ]
    if not judged and any(
        a.get("score") is not None or a.get("verdict") == "INFORMATIONAL"
        for a in metric_anns
    ):
        return "scored"
    if any(
        a.get("passed") is False or a.get("verdict") == "NEGATIVE" for a in metric_anns
    ):
        return "fail"
    return "pass"


def _read_jsonl_entry(
    entries: Mapping[str, BundleEntry],
    rel_path: str,
    source_path: str,
    notes: list[str],
) -> list[dict[str, Any]]:
    entry = entries.get(rel_path)
    if entry is None:
        return []
    if entry.parsed is not None:
        if not isinstance(entry.parsed, list):
            return []
        out: list[dict[str, Any]] = []
        for item in entry.parsed:
            cleaned = sanitize_finite(item)
            if isinstance(cleaned, Mapping):
                out.append(dict(cleaned))
        return out
    if entry.size > LISTING_MAX_BYTES:
        notes.append(
            f"Skipped {source_path}/{rel_path}: size {entry.size} exceeds 2 MB limit."
        )
        return []
    try:
        text = entry.loader(MAX_FILE_BYTES).decode("utf-8")
    except (OSError, UnicodeDecodeError, click.ClickException) as exc:
        notes.append(f"Skipped {source_path}/{rel_path}: {exc}")
        return []
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = sanitize_finite(json.loads(stripped))
        except ValueError:
            continue
        if isinstance(parsed, Mapping):
            rows.append(dict(parsed))
    return rows


def _read_json_entry(
    entries: Mapping[str, BundleEntry],
    rel_path: str,
    source_path: str,
    notes: list[str],
) -> Any:
    entry = entries.get(rel_path)
    if entry is None:
        return None
    if entry.parsed is not None:
        return sanitize_finite(entry.parsed)
    if entry.size > LISTING_MAX_BYTES:
        return None
    try:
        return sanitize_finite(json.loads(entry.loader(MAX_FILE_BYTES).decode("utf-8")))
    except (OSError, UnicodeDecodeError, ValueError, click.ClickException) as exc:
        notes.append(f"Skipped {source_path}/{rel_path}: {exc}")
        return None


def _parse_results_timestamp(stem: str) -> str | None:
    m = _RESULTS_TS_RE.match(stem)
    if not m:
        return None
    d_part, t_part = m.group(1), m.group(2)
    try:
        dt = datetime.datetime.strptime(f"{d_part}_{t_part}", "%Y%m%d_%H%M%S").replace(
            tzinfo=datetime.UTC
        )
        return dt.isoformat()
    except ValueError:
        return None


def _as_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(value)
    return None


_CORE_LOCAL_EVAL_ENGINES = frozenset({"agents-cli", "adk"})
_LEGACY_JOB_ID_RE = re.compile(r"^(.+?)-[0-9a-f]{12}(?:-.+)?$")


def _eval_run_job_id(run: Mapping[str, Any]) -> str | None:
    """Mirror UI `evalRunJobId` (`ui/src/platform/extensions/selectors.ts`)."""
    raw_job_id = run.get("job_id")
    if isinstance(raw_job_id, str) and raw_job_id.strip():
        return raw_job_id.strip()
    labels = run.get("labels")
    labels_map = labels if isinstance(labels, Mapping) else {}
    raw_label_job = labels_map.get("job")
    if isinstance(raw_label_job, str) and raw_label_job.strip():
        return raw_label_job.strip()
    raw_engine = run.get("engine")
    engine = raw_engine.strip() if isinstance(raw_engine, str) else ""
    run_id = _as_str(run.get("run_id")) or ""
    if not engine or engine in _CORE_LOCAL_EVAL_ENGINES or not run_id:
        return None
    prefix = f"{engine}-"
    if not run_id.startswith(prefix):
        return None
    rest = run_id[len(prefix) :]
    fingerprint = _as_str(labels_map.get("fingerprint")) or ""
    if fingerprint:
        at = rest.find(f"-{fingerprint}")
        if at > 0:
            return rest[:at]
    match = _LEGACY_JOB_ID_RE.match(rest)
    return match.group(1) if match else None


def _is_graded_eval_run(run: Mapping[str, Any]) -> bool:
    """Mirror UI `isGradedEvalRun` (`ui/src/platform/extensions/selectors.ts`)."""
    scoring_mode = run.get("scoring_mode")
    if scoring_mode == "graded":
        return True
    if scoring_mode == "binary":
        return False
    raw_engine = run.get("engine")
    engine = raw_engine if isinstance(raw_engine, str) else ""
    return bool(engine) and engine not in _CORE_LOCAL_EVAL_ENGINES


def eval_ui_run_id(run: Mapping[str, Any]) -> str | None:
    """Build ACC's `<job>@<fingerprint>@<dataset>` identity for a normalized run."""
    run_id = _as_str(run.get("run_id"))
    if not run_id:
        return None
    dataset = run.get("dataset")
    dataset_id = _as_str(dataset.get("id")) if isinstance(dataset, Mapping) else None
    if not dataset_id:
        return None
    labels = run.get("labels")
    labels_map = labels if isinstance(labels, Mapping) else {}
    fingerprint = _as_str(labels_map.get("fingerprint")) or run_id
    harbor_job = _eval_run_job_id(run)
    graded_exp = _as_str(run.get("experiment")) if _is_graded_eval_run(run) else None
    job = harbor_job or graded_exp or run_id
    return f"{job}@{fingerprint}@{dataset_id}"


__all__ = [
    "EVAL_RUNS_LIST_SCHEMA",
    "EVAL_RUNS_SHOW_SCHEMA",
    "EVAL_RUNS_SUMMARY_SCHEMA",
    "EVAL_RUN_BUNDLES_SCHEMA",
    "EVAL_RUN_BUNDLE_SCHEMA",
    "EVAL_TRAJECTORY_SCHEMA",
    "LISTING_MAX_BYTES",
    "MAX_FILE_BYTES",
    "RESERVED_RESULTS_FOLDERS",
    "BundleEntry",
    "NormalizedBundle",
    "build_agent_config_from_agents",
    "builtin_metric_catalog",
    "bundle_entries_from_wire",
    "candidate_fingerprint",
    "eval_ui_run_id",
    "extract_tool_names",
    "is_no_applicable_rubric_message",
    "normalize_legacy_grade_result",
    "normalize_rfc_run_bundle",
    "read_conversion_flags",
    "sanitize_agent_config",
    "sanitize_finite",
    "sanitize_trajectory",
    "strip_env_values",
    "strip_secret_keys",
    "summarize_case_verdicts",
    "summarize_cases",
]
