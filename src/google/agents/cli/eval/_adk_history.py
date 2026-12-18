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

"""Read-only discovery and reader for ADK `.adk/eval_history/*.evalset_result.json`."""

from __future__ import annotations

import datetime
import functools
import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.agents.cli._json_output import CommandError
from google.agents.cli._local_repos import discover_adk_agents
from google.agents.cli._project import ProjectConfig, has_manifest
from google.agents.cli.eval._dataset_catalog import DatasetCatalog
from google.agents.cli.eval._run_model import (
    MAX_FILE_BYTES,
    NormalizedBundle,
    bundle_entries_from_wire,
    normalize_rfc_run_bundle,
    sanitize_finite,
    sanitize_trajectory,
)

if TYPE_CHECKING:
    from google.agent_eval.catalog import LocalMetricInfo

ADK_EVAL_HISTORY_REL = Path(".adk") / "eval_history"
ADK_EVALSET_RESULT_SUFFIX = ".evalset_result.json"
_ADK_METRIC_VERSION = "adk"

_EVAL_STATUS_BY_INT: dict[int, str] = {
    1: "PASSED",
    2: "FAILED",
    3: "NOT_EVALUATED",
    4: "INFORMATIONAL",
}
_VALID_EVAL_STATUSES = frozenset(_EVAL_STATUS_BY_INT.values())


def _get(mapping: Mapping[Any, Any], snake: str, camel: str) -> Any:
    if snake in mapping and mapping[snake] is not None:
        return mapping[snake]
    if camel in mapping and mapping[camel] is not None:
        return mapping[camel]
    return None


def _as_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


def _as_nonneg_int(value: Any) -> int | None:
    num = _as_float(value)
    if num is None or num < 0:
        return None
    return round(num)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _mtime_iso(path: Path) -> str | None:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return None
    return datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).isoformat()


def _parse_eval_status(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return _EVAL_STATUS_BY_INT.get(value)
    if isinstance(value, str):
        upper = value.strip().upper()
        if upper in _VALID_EVAL_STATUSES:
            return upper
    return None


def discover_adk_eval_history_dirs(
    repo_root: Path, cfg: ProjectConfig | None = None
) -> list[Path]:
    """Return existing `.adk/eval_history` directories within `repo_root` for the resolved agent."""
    candidates: list[Path] = []
    if cfg is not None and cfg.agent_directory and cfg.agent_directory not in ("", "."):
        candidates.append(repo_root / cfg.agent_directory / ADK_EVAL_HISTORY_REL)
    candidates.append(repo_root / ADK_EVAL_HISTORY_REL)
    # When invoked via `--path` on an unmanifested project with a non-`app` package,
    # resolve the single ADK package directory so its history is found too.
    if not has_manifest(repo_root) and (cfg is None or not cfg.project_name):
        discovered = discover_adk_agents(repo_root, allow_parent=False)
        if len(discovered) == 1:
            candidates.append(discovered[0].agent_path / ADK_EVAL_HISTORY_REL)

    found: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        if not cand.is_dir() or not _is_within(cand, repo_root):
            continue
        resolved = cand.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        found.append(cand)
    return found


def discover_adk_eval_history_files(
    repo_root: Path, cfg: ProjectConfig | None = None
) -> list[Path]:
    """Return readable `*.evalset_result.json` files inside `repo_root` without mutating them."""
    files: list[Path] = []
    seen: set[Path] = set()
    for history_dir in discover_adk_eval_history_dirs(repo_root, cfg):
        for candidate in sorted(history_dir.glob(f"*{ADK_EVALSET_RESULT_SUFFIX}")):
            if not candidate.is_file() or not _is_within(candidate, repo_root):
                continue
            resolved = candidate.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            files.append(candidate)
    return files


def is_adk_evalset_result_file(path: Path) -> bool:
    """True when `path` is named like an ADK `EvalSetResult` file."""
    return path.name.endswith(ADK_EVALSET_RESULT_SUFFIX)


def read_adk_evalset_result_json(path: Path) -> Mapping[str, Any]:
    """Read and decode an ADK `.evalset_result.json`, supporting legacy double-encoded strings."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise CommandError(
            "bad_param", f"Could not read ADK eval result {path}: {exc}"
        ) from exc
    if size > MAX_FILE_BYTES:
        raise CommandError(
            "bad_param",
            f"ADK eval result {path.name} exceeds {MAX_FILE_BYTES} bytes.",
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        # Legacy ADK versions double-encoded EvalSetResult as a JSON string.
        if isinstance(raw, str):
            raw = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CommandError(
            "bad_param", f"Invalid ADK eval result JSON in {path}: {exc}"
        ) from exc

    cleaned = sanitize_finite(raw)
    if not isinstance(cleaned, Mapping):
        raise CommandError("bad_param", f"Expected JSON object in {path}.")
    problem = _evalset_result_shape_error(cleaned)
    if problem is not None:
        raise CommandError("bad_param", f"{path} is not an ADK EvalSetResult: {problem}.")
    return cleaned


def _evalset_result_shape_error(raw: Mapping[str, Any]) -> str | None:
    """Describe what ADK's `EvalSetResult` model would reject in `raw`, or None."""
    if not isinstance(_get(raw, "eval_set_result_id", "evalSetResultId"), str):
        return "eval_set_result_id is missing"
    if not isinstance(_get(raw, "eval_set_id", "evalSetId"), str):
        return "eval_set_id is missing"
    cases = _get(raw, "eval_case_results", "evalCaseResults")
    if cases is None:
        return None
    if not isinstance(cases, list):
        return "eval_case_results is not a list"
    for idx, case in enumerate(cases):
        where = f"eval_case_results[{idx}]"
        if not isinstance(case, Mapping):
            return f"{where} is not an object"
        if _parse_eval_status(_get(case, "final_eval_status", "finalEvalStatus")) is None:
            return f"{where}.final_eval_status is missing or unknown"
        legacy = _get(case, "eval_metric_results", "evalMetricResults")
        if legacy is not None and not isinstance(legacy, list):
            return f"{where}.eval_metric_results is not a list"
        overall = _get(case, "overall_eval_metric_results", "overallEvalMetricResults")
        if overall is None:
            continue
        if not isinstance(overall, list):
            return f"{where}.overall_eval_metric_results is not a list"
        for metric in overall:
            if not isinstance(metric, Mapping) or not _as_str(
                _get(metric, "metric_name", "metricName")
            ):
                return f"{where} has a metric result without a metric_name"
    return None


def _iter_case_slots(
    raw_cases: Any,
) -> list[tuple[Mapping[Any, Any], str, int]]:
    """Assign stable `(case_id, trial_index)` slots to `eval_case_results` entries."""
    if not isinstance(raw_cases, list):
        return []
    slots: list[tuple[Mapping[Any, Any], str, int]] = []
    used_trials: dict[str, set[int]] = {}
    for idx, item in enumerate(raw_cases):
        if not isinstance(item, Mapping):
            continue
        case_id = _as_str(_get(item, "eval_id", "evalId")) or f"case-{idx}"
        seen = used_trials.setdefault(case_id, set())
        raw_rep = _get(item, "repetition_index", "repetitionIndex")
        if (
            isinstance(raw_rep, int)
            and not isinstance(raw_rep, bool)
            and raw_rep >= 0
            and raw_rep not in seen
        ):
            trial_index = raw_rep
        else:
            trial_index = 0
            while trial_index in seen:
                trial_index += 1
        seen.add(trial_index)
        slots.append((item, case_id, trial_index))
    return slots


def _extract_case_metric_results(case: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    overall = _get(case, "overall_eval_metric_results", "overallEvalMetricResults")
    if isinstance(overall, list) and overall:
        return [m for m in overall if isinstance(m, Mapping)]
    # Fall back to deprecated `eval_metric_results: list[(EvalMetric, EvalMetricResult)]`.
    legacy = _get(case, "eval_metric_results", "evalMetricResults")
    if not isinstance(legacy, list):
        return []
    results: list[Mapping[str, Any]] = []
    for entry in legacy:
        if isinstance(entry, Mapping):
            results.append(entry)
        elif (
            isinstance(entry, list)
            and len(entry) == 2
            and isinstance(entry[0], Mapping)
            and isinstance(entry[1], Mapping)
        ):
            merged = dict(entry[0])
            for k, v in entry[1].items():
                if v is not None:
                    merged[k] = v
            results.append(merged)
    return results


def _metric_threshold(metric: Mapping[str, Any]) -> float | None:
    criterion = metric.get("criterion")
    if isinstance(criterion, Mapping):
        thr = _as_float(criterion.get("threshold"))
        if thr is not None:
            return thr
    return _as_float(metric.get("threshold"))


def _metric_meta(metric_name: str, metric: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return `(grading_kind, producer_type, direction)` for one ADK metric."""
    # Lazy import keeps `eval runs` cold start fast when there is no ADK history.
    from google.agent_eval import records as eval_records

    info = _metric_catalog_by_name().get(metric_name)
    if info is not None:
        if info.kind == "judge":
            return "judge", eval_records.PRODUCER_JUDGE, info.direction
        return "code", eval_records.PRODUCER_CODE, info.direction
    criterion = metric.get("criterion")
    if isinstance(criterion, Mapping) and (
        _get(criterion, "judge_model_options", "judgeModelOptions") is not None
        or criterion.get("rubrics")
    ):
        return "judge", eval_records.PRODUCER_JUDGE, "higher"
    return "code", eval_records.PRODUCER_CODE, "higher"


@functools.cache
def _metric_catalog_by_name() -> dict[str, LocalMetricInfo]:
    from google.agent_eval import catalog as eval_catalog

    return {
        name: info
        for info in eval_catalog.LOCAL_METRICS
        for name in (info.name, *info.aliases)
    }


def _extract_rubric_comment(metric: Mapping[str, Any]) -> str | None:
    details = metric.get("details")
    if not isinstance(details, Mapping):
        return None
    rubric_scores = _get(details, "rubric_scores", "rubricScores")
    if not isinstance(rubric_scores, list):
        return None
    parts: list[str] = []
    for item in rubric_scores:
        if not isinstance(item, Mapping):
            continue
        rationale = _as_str(item.get("rationale"))
        if rationale:
            parts.append(rationale)
    return "; ".join(parts) if parts else None


def _extract_case_usage_and_model(
    case: Mapping[str, Any], metrics: list[Mapping[str, Any]]
) -> tuple[dict[str, int], float | None, str | None]:
    usage: dict[str, int] = {}
    duration_seconds: float | None = None
    model: str | None = None

    for metric in metrics:
        details = metric.get("details")
        if not isinstance(details, Mapping):
            continue
        tok = _get(details, "token_usage_details", "tokenUsageDetails")
        if isinstance(tok, Mapping) and not usage:
            for src_snake, src_camel, dst in (
                ("input_tokens", "inputTokens", "input_tokens"),
                ("cached_tokens", "cachedTokens", "cache_tokens"),
                ("output_tokens", "outputTokens", "output_tokens"),
                ("reasoning_tokens", "reasoningTokens", "reasoning_tokens"),
            ):
                val = _as_nonneg_int(_get(tok, src_snake, src_camel))
                if val is not None:
                    usage[dst] = val
        dur = _get(details, "duration_details", "durationDetails")
        if isinstance(dur, Mapping) and duration_seconds is None:
            total = _as_float(_get(dur, "total_seconds", "totalSeconds"))
            if total is not None and total >= 0:
                duration_seconds = total

    session = _get(case, "session_details", "sessionDetails")
    events = session.get("events") if isinstance(session, Mapping) else None
    if isinstance(events, list):
        ev_input = 0
        ev_cache = 0
        ev_output = 0
        ev_reasoning = 0
        saw_usage = False
        for ev in events:
            if not isinstance(ev, Mapping):
                continue
            if model is None:
                model = _as_str(_get(ev, "model_version", "modelVersion"))
            if usage:
                continue
            meta = _get(ev, "usage_metadata", "usageMetadata")
            if not isinstance(meta, Mapping):
                continue
            prompt_t = _as_nonneg_int(
                _get(meta, "prompt_token_count", "promptTokenCount")
            )
            cand_t = _as_nonneg_int(
                _get(meta, "candidates_token_count", "candidatesTokenCount")
            )
            thought_t = _as_nonneg_int(
                _get(meta, "thoughts_token_count", "thoughtsTokenCount")
            )
            cache_t = _as_nonneg_int(
                _get(meta, "cached_content_token_count", "cachedContentTokenCount")
            )
            if any(v is not None for v in (prompt_t, cand_t, thought_t, cache_t)):
                saw_usage = True
                ev_input += prompt_t or 0
                ev_cache += cache_t or 0
                ev_output += (cand_t or 0) + (thought_t or 0)
                ev_reasoning += thought_t or 0
        if saw_usage and not usage:
            usage = {
                "input_tokens": ev_input,
                "cache_tokens": ev_cache,
                "output_tokens": ev_output,
            }
            if ev_reasoning > 0:
                usage["reasoning_tokens"] = ev_reasoning
    return usage, duration_seconds, model


def _build_adk_wire_bundle(
    raw: Mapping[str, Any],
    *,
    path: Path,
    repo_root: Path | None,
    agent_name: str | None,
    framework: str | None,
    dataset_catalog: DatasetCatalog | None,
) -> dict[str, Any]:
    """Translate one parsed ADK `EvalSetResult` into an in-memory RFC Run Bundle."""
    # Lazy import keeps `eval runs` cold start fast when there is no ADK history.
    from google.agent_eval import records as eval_records

    if path.name.endswith(ADK_EVALSET_RESULT_SUFFIX):
        file_stem = path.name.removesuffix(ADK_EVALSET_RESULT_SUFFIX)
    else:
        file_stem = path.stem
    run_id = (
        file_stem
        or _as_str(_get(raw, "eval_set_result_name", "evalSetResultName"))
        or _as_str(_get(raw, "eval_set_result_id", "evalSetResultId"))
        or path.stem
    )
    rel_source = (
        path.relative_to(repo_root).as_posix()
        if repo_root is not None and _is_within(path, repo_root)
        else str(path)
    )

    creation_ts = _as_float(_get(raw, "creation_timestamp", "creationTimestamp"))
    if creation_ts is not None and creation_ts > 0:
        try:
            created_at: str | None = datetime.datetime.fromtimestamp(
                creation_ts, tz=datetime.UTC
            ).isoformat()
        except (OverflowError, OSError, ValueError):
            created_at = _mtime_iso(path)
    else:
        created_at = _mtime_iso(path)

    case_slots = _iter_case_slots(_get(raw, "eval_case_results", "evalCaseResults"))

    eval_set_id = _as_str(_get(raw, "eval_set_id", "evalSetId"))
    inferred_app: str | None = None
    for case, _, _ in case_slots:
        if eval_set_id is None:
            eval_set_id = _as_str(_get(case, "eval_set_id", "evalSetId"))
        if inferred_app is None:
            session = _get(case, "session_details", "sessionDetails")
            if isinstance(session, Mapping):
                inferred_app = _as_str(_get(session, "app_name", "appName"))
        if eval_set_id is not None and inferred_app is not None:
            break

    dataset_id = eval_set_id or "eval_set"
    dataset_name = dataset_id
    if dataset_catalog is not None and eval_set_id:
        ds_entry = dataset_catalog.find(eval_set_id)
        if ds_entry is not None:
            dataset_id = ds_entry.dataset_id
            dataset_name = ds_entry.display_name

    trajectories: list[dict[str, Any]] = []
    scores: list[dict[str, Any]] = []
    grading_metrics: dict[str, dict[str, Any]] = {}
    inferred_model: str | None = None

    for case, case_id, trial_index in case_slots:
        trajectory_id = f"eval:{run_id}:{case_id}:{trial_index}"
        metric_results = _extract_case_metric_results(case)
        final_status = _parse_eval_status(
            _get(case, "final_eval_status", "finalEvalStatus")
        )
        # ADK records a crashed case as FAILED with no metric results.
        traj_status = (
            eval_records.INDEX_AGENT_ERROR
            if not metric_results and final_status == "FAILED"
            else eval_records.INDEX_OK
        )
        usage, duration_seconds, case_model = _extract_case_usage_and_model(
            case, metric_results
        )
        if inferred_model is None and case_model is not None:
            inferred_model = case_model

        traj_row: dict[str, Any] = {
            "trajectory_id": trajectory_id,
            "run_id": run_id,
            "case_id": case_id,
            "trial_index": trial_index,
            "status": traj_status,
            "trajectory_format": "atif",
        }
        session_id = _as_str(_get(case, "session_id", "sessionId"))
        if session_id is not None:
            traj_row["session_id"] = session_id
        if usage:
            traj_row["usage"] = usage
        if duration_seconds is not None:
            traj_row["duration_seconds"] = duration_seconds
        trajectories.append(traj_row)

        for metric in metric_results:
            metric_name = _as_str(_get(metric, "metric_name", "metricName"))
            if not metric_name:
                continue
            kind, producer_type, direction = _metric_meta(metric_name, metric)
            threshold = _metric_threshold(metric)
            eval_status = _parse_eval_status(_get(metric, "eval_status", "evalStatus"))
            if metric_name not in grading_metrics:
                gm: dict[str, Any] = {
                    "name": metric_name,
                    "kind": kind,
                    "version": _ADK_METRIC_VERSION,
                    "direction": direction,
                    "threshold": threshold,
                }
                criterion = metric.get("criterion")
                if isinstance(criterion, Mapping):
                    jmo = _get(criterion, "judge_model_options", "judgeModelOptions")
                    if isinstance(jmo, Mapping):
                        j_model = _as_str(_get(jmo, "judge_model", "judgeModel"))
                        j_samples = _as_nonneg_int(_get(jmo, "num_samples", "numSamples"))
                        if j_model:
                            gm["model"] = j_model
                        if j_samples and j_samples >= 1:
                            gm["judge_samples"] = j_samples
                grading_metrics[metric_name] = gm
            elif (
                grading_metrics[metric_name].get("threshold") is None
                and threshold is not None
            ):
                grading_metrics[metric_name]["threshold"] = threshold

            score = _as_float(metric.get("score"))
            verdict: str | None = None
            passed: bool | None = None
            ann_status = eval_records.STATUS_OK
            if eval_status == "PASSED":
                verdict = eval_records.VERDICT_POSITIVE
                passed = True
            elif eval_status == "FAILED":
                verdict = eval_records.VERDICT_NEGATIVE
                passed = False
            elif eval_status == "INFORMATIONAL":
                verdict = eval_records.VERDICT_INFORMATIONAL
            elif eval_status == "NOT_EVALUATED":
                ann_status = eval_records.STATUS_NOT_APPLICABLE

            data: dict[str, Any] = {"status": ann_status}
            if passed is not None:
                data["passed"] = passed
            if threshold is not None:
                data["threshold"] = threshold

            ann: dict[str, Any] = {
                "annotation_id": f"adk:{run_id}:{case_id}:{trial_index}:{metric_name}",
                "trajectory_id": trajectory_id,
                "key": eval_records.metric_key(metric_name),
                "producer": {
                    "type": producer_type,
                    "identifier": eval_records.producer_identifier(
                        metric_name, _ADK_METRIC_VERSION
                    ),
                },
                "data": data,
                "references": [
                    {"type": eval_records.REFERENCE_RUN, "identifier": run_id},
                    {"type": eval_records.REFERENCE_TEST_CASE, "identifier": case_id},
                ],
            }
            if score is not None:
                ann["score"] = score
            if verdict is not None:
                ann["verdict"] = verdict
            comment = _extract_rubric_comment(metric)
            if comment is not None:
                ann["comment"] = comment
            scores.append(ann)

    run_doc: dict[str, Any] = {
        "run_id": run_id,
        "format_version": eval_records.FORMAT_VERSION,
        "kind": "inference_and_grade",
        "state": "COMPLETED",
        "engine": {"name": "adk"},
        "trajectory_format": "atif",
        "created_at": created_at,
        "agent": {
            "name": agent_name or inferred_app or "agent",
            "framework": framework or "google-adk",
            "model": inferred_model,
        },
        "dataset": {
            "id": dataset_id,
            "name": dataset_name,
        },
        "labels": {
            "source": "adk",
            "source_format": "adk_evalset_result",
        },
    }
    if grading_metrics:
        run_doc["grading"] = {"metrics": list(grading_metrics.values())}

    return {
        "run": run_doc,
        "trajectories": trajectories,
        "scores": scores,
        "source_path": rel_source,
    }


def normalize_adk_evalset_result_file(
    path: Path,
    *,
    repo_root: Path | None,
    agent_name: str | None,
    framework: str | None,
    dataset_catalog: DatasetCatalog | None = None,
    notes: list[str] | None = None,
) -> NormalizedBundle:
    """Adapt an ADK `.evalset_result.json` into a `NormalizedBundle` via the standard RFC normalizer."""
    raw = read_adk_evalset_result_json(path)
    wire = _build_adk_wire_bundle(
        raw,
        path=path,
        repo_root=repo_root,
        agent_name=agent_name,
        framework=framework,
        dataset_catalog=dataset_catalog,
    )
    entries, source_path = bundle_entries_from_wire(
        wire, fallback_source=str(wire["source_path"])
    )
    eff_notes = notes if notes is not None else []
    bundle = normalize_rfc_run_bundle(entries, source_path=source_path, notes=eff_notes)
    if bundle is None:
        raise CommandError("bad_param", f"Could not normalize ADK eval result in {path}.")
    return bundle


def _events_from_invocations(
    case: Mapping[str, Any], *, default_author: str
) -> list[dict[str, Any]]:
    """Build minimal ADK events from `eval_metric_result_per_invocation` when `session_details` is absent."""
    per_inv = _get(
        case,
        "eval_metric_result_per_invocation",
        "evalMetricResultPerInvocation",
    )
    if not isinstance(per_inv, list):
        return []
    events: list[dict[str, Any]] = []
    for idx, entry in enumerate(per_inv):
        if not isinstance(entry, Mapping):
            continue
        actual = _get(entry, "actual_invocation", "actualInvocation")
        if not isinstance(actual, Mapping):
            continue
        inv_id = _as_str(_get(actual, "invocation_id", "invocationId")) or f"inv-{idx}"
        ts = _as_float(_get(actual, "creation_timestamp", "creationTimestamp"))
        stamp = {"timestamp": ts} if ts is not None and ts > 0 else {}

        user_content = _get(actual, "user_content", "userContent")
        if isinstance(user_content, Mapping):
            events.append(
                {
                    "invocationId": inv_id,
                    "author": "user",
                    "content": user_content,
                    **stamp,
                }
            )

        intermediate = _get(actual, "intermediate_data", "intermediateData")
        if isinstance(intermediate, Mapping):
            inv_events = _get(intermediate, "invocation_events", "invocationEvents")
            if isinstance(inv_events, list) and inv_events:
                for ev in inv_events:
                    if not isinstance(ev, Mapping):
                        continue
                    content = ev.get("content")
                    if isinstance(content, Mapping):
                        events.append(
                            {
                                "invocationId": inv_id,
                                "author": _as_str(ev.get("author")) or default_author,
                                "content": content,
                                **stamp,
                            }
                        )
            else:
                tool_uses = _get(intermediate, "tool_uses", "toolUses")
                if isinstance(tool_uses, list) and tool_uses:
                    parts = [
                        {"functionCall": fc}
                        for fc in tool_uses
                        if isinstance(fc, Mapping)
                    ]
                    if parts:
                        events.append(
                            {
                                "invocationId": inv_id,
                                "author": default_author,
                                "content": {"role": "model", "parts": parts},
                                **stamp,
                            }
                        )
                inter_resps = _get(
                    intermediate, "intermediate_responses", "intermediateResponses"
                )
                if isinstance(inter_resps, list):
                    for item in inter_resps:
                        if (
                            isinstance(item, list)
                            and len(item) == 2
                            and isinstance(item[0], str)
                            and isinstance(item[1], list)
                        ):
                            parts = [p for p in item[1] if isinstance(p, Mapping)]
                            if parts:
                                events.append(
                                    {
                                        "invocationId": inv_id,
                                        "author": item[0] or default_author,
                                        "content": {"role": "model", "parts": parts},
                                        **stamp,
                                    }
                                )

        final_resp = _get(actual, "final_response", "finalResponse")
        if isinstance(final_resp, Mapping):
            events.append(
                {
                    "invocationId": inv_id,
                    "author": default_author,
                    "content": final_resp,
                    **stamp,
                }
            )
    return events


def adk_eval_history_trajectory(
    repo_root: Path, cfg: ProjectConfig | None, doc: dict[str, Any]
) -> dict[str, Any] | None:
    """Fill `doc` from `.adk/eval_history/<run_id>.evalset_result.json` via `events_to_atif`, or None."""
    run_id = doc["run_id"]
    trajectory_id = doc["trajectory_id"]
    if (
        not run_id
        or "/" in run_id
        or "\\" in run_id
        or ".." in run_id
        or "\x00" in run_id
    ):
        return None

    path: Path | None = None
    filename = f"{run_id}{ADK_EVALSET_RESULT_SUFFIX}"
    for history_dir in discover_adk_eval_history_dirs(repo_root, cfg):
        cand = history_dir / filename
        if cand.is_file() and _is_within(cand, repo_root):
            path = cand
            break
    if path is None:
        return None

    if path.stat().st_size > MAX_FILE_BYTES:
        doc["notes"].append(f"{run_id}: {path.name} is over {MAX_FILE_BYTES} bytes.")
        return doc

    raw = read_adk_evalset_result_json(path)

    matched_case: Mapping[str, Any] | None = None
    for case, case_id, trial_index in _iter_case_slots(
        _get(raw, "eval_case_results", "evalCaseResults")
    ):
        if f"eval:{run_id}:{case_id}:{trial_index}" == trajectory_id:
            matched_case = case
            break

    if matched_case is None:
        raise CommandError(
            "not_found",
            f"Run '{run_id}' has no trajectory '{trajectory_id}'. "
            f"Run `agents-cli eval runs show {run_id}` to see its trajectory ids.",
        )

    session = _get(matched_case, "session_details", "sessionDetails")
    session_map = session if isinstance(session, Mapping) else {}
    app_name = _as_str(_get(session_map, "app_name", "appName")) or (
        cfg.project_name if cfg and cfg.project_name else "agent"
    )
    session_id = _as_str(_get(matched_case, "session_id", "sessionId")) or _as_str(
        session_map.get("id")
    )
    final_state = session_map.get("state")
    raw_events = session_map.get("events")
    events: Sequence[Mapping[str, Any]] = (
        [e for e in raw_events if isinstance(e, Mapping)]
        if isinstance(raw_events, list)
        else []
    )
    if not events:
        events = _events_from_invocations(matched_case, default_author=app_name)

    if not events:
        doc["notes"].append(f"{run_id}: {trajectory_id} has no recorded events.")
        return doc

    # Lazy import keeps `eval runs` cold start fast when there is no ADK history.
    from google.agent_eval import atif as eval_atif
    from google.agent_eval import events as eval_events

    try:
        conversion = eval_events.events_to_atif(
            events,
            agent_name=app_name,
            session_id=session_id or trajectory_id,
            trajectory_id=trajectory_id,
            final_state=final_state if isinstance(final_state, Mapping) else None,
        )
    except ValueError as exc:
        doc["notes"].append(f"{run_id}: could not build trajectory ({exc}).")
        return doc

    doc.update(
        format="atif",
        trajectory=sanitize_trajectory(eval_atif.to_wire_dict(conversion.trajectory)),
        source_path=str(path),
    )
    return doc
