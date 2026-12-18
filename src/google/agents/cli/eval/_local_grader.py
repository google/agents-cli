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

"""Local Run Bundle grader backed by `google.agent_eval`.

Bridges `agents-cli eval grade` (and `eval run`) onto the standalone
framework-free `google.agent_eval` scorer:

- Deterministic code and efficiency metrics run 100% offline with zero GCP
  project and zero network calls.
- Local LLM judges instantiate `GenaiJudgeClient` lazily (only when a judge
  metric is requested).
- Vertex-hosted metrics resolve a GCP project/region and construct
  `AgentPlatformClient` lazily (only when a hosted metric is requested).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import importlib.metadata
import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

import click
import filelock
import pydantic

import google.agents.cli._gcp_project as _gcp_project
from google.agents.cli import _sdk_compat
from google.agents.cli._output import Console
from google.agents.cli.eval import _config, _paths
from google.agents.cli.eval.eval_utils import (
    NOT_APPLICABLE_EXPLANATION,
    Execution,
    _compile_custom_function,
    _defines_own_metric_body,
    _is_sdk_computed_metric,
    _parse_metric_direction,
    _parse_metric_kind,
    _parse_metric_scale,
    _resolve_custom_function_file,
    _resolve_predefined_metric_name,
    is_no_applicable_rubric_error,
    mark_not_applicable_in_dump,
    normalize_not_applicable_results,
    resolve_eval_region,
    with_transient_retry,
)

logger = logging.getLogger(__name__)

EVAL_GRADE_SCHEMA = "eval-grade/v1"
RUNS_SUBDIR = "runs"
RUN_FILE = "run.json"
BUNDLE_LOCK_FILE = ".grade.lock"

_BUNDLE_LOCK_STATE = threading.local()
_ACTIVE_BUNDLE_LOCKS_GUARD = threading.Lock()
_ACTIVE_BUNDLE_LOCKS: dict[str, str] = {}

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_USAGE_OR_INCONCLUSIVE = 2

DEFAULT_QPS = 15.0
# Adaptive-rubric Vertex metrics (e.g. multi_turn_trajectory_quality_v1) run
# rubric generation + rubric judging inside one RPC and require >=30s remaining
# for the judge step; 120s HTTP timeout avoids premature 504 DEADLINE_EXCEEDED
# while still bounding hung sockets.
DEFAULT_HOSTED_HTTP_TIMEOUT_SECONDS = 120.0
# Room for a case Vertex answers with 504 at the HTTP timeout: the SDK backs off, then retries in full.
DEFAULT_HOSTED_CALL_TIMEOUT_SECONDS = 2 * DEFAULT_HOSTED_HTTP_TIMEOUT_SECONDS + 30.0
# Outlasts the SDK's longest retry backoff (~9s) so the guard can fail late cases one by one.
HOSTED_BATCH_GRACE_SECONDS = 30.0
DEFAULT_CUSTOM_FUNCTION_TIMEOUT_SECONDS = 120.0
MAX_GRADING_CONCURRENCY = 64

VerdictStatus = Literal["PASS", "FAIL", "INCONCLUSIVE"]


@dataclass(frozen=True)
class GradeOutcome:
    """Structured outcome of grading a Run Bundle."""

    run_id: str
    bundle_dir: Path
    revision: int
    status: VerdictStatus | None
    exit_code: int
    total_cases: int
    passed_cases: int
    failed_cases: int
    not_evaluated_cases: int
    crashed_trials: int
    judge_errors: int
    metrics: tuple[dict[str, Any], ...]
    reasons: tuple[str, ...] = ()
    multirun_summary: dict[str, Any] | None = None
    run_state: str | None = None
    all_crashed: bool = False

    @property
    def verdict_line(self) -> str:
        """Unified single-line verdict for humans, CI, and coding agents."""
        if self.status is None:
            if self.all_crashed:
                headline = "ERRORED (all trials crashed)"
            elif self.judge_errors > 0:
                headline = "ERRORED (judge errors; no pass criteria declared)"
            elif str(self.run_state or "").upper() == "FAILED":
                headline = "ERRORED (run failed; no pass criteria declared)"
            else:
                headline = "FINISHED (no pass criteria declared)"
            base = (
                f"RESULT: {headline} "
                f"run={self.run_id} "
                f"bundle={self.bundle_dir} "
                f"crashed_trials={self.crashed_trials} "
                f"judge_errors={self.judge_errors}"
            )
        else:
            base = (
                f"RESULT: {self.status} "
                f"run={self.run_id} "
                f"bundle={self.bundle_dir} "
                f"failed_cases={self.failed_cases} "
                f"crashed_trials={self.crashed_trials} "
                f"judge_errors={self.judge_errors}"
            )
        if self.reasons:
            return f"{base} {' '.join(self.reasons)}"
        return base

    def to_json(self) -> dict[str, Any]:
        """Serialize as an `eval-grade/v1` JSON document."""
        return {
            "schema": EVAL_GRADE_SCHEMA,
            "run_id": self.run_id,
            "bundle_dir": str(self.bundle_dir),
            "revision": self.revision,
            "status": self.status,
            "exit_code": self.exit_code,
            "verdict_line": self.verdict_line,
            "counts": {
                "cases": self.total_cases,
                "passed_cases": self.passed_cases,
                "failed_cases": self.failed_cases,
                "not_evaluated_cases": self.not_evaluated_cases,
                "crashed_trials": self.crashed_trials,
                "judge_errors": self.judge_errors,
            },
            "metrics": list(self.metrics),
            "reasons": list(self.reasons),
        }


def _import_scorer() -> tuple[Any, Any, Any, Any, Any]:
    """Import `google.agent_eval` modules lazily with a clear install hint."""
    try:
        from google.agent_eval import (
            bundle_io,
            grading,
            records,
            registry,
            verdicts,
        )
    except ImportError as exc:
        raise click.ClickException(
            "Local Run Bundle grading requires the `google-agent-eval` package. "
            "Install it (for example `uv sync --dev` in a repo checkout) and retry."
        ) from exc
    return bundle_io, grading, records, registry, verdicts


# Vertex predefined metrics that accept multi-turn `agent_data` directly
# (matching Vertex Eval Service's `MULTI_TURN_AGENT_INTERACTION_METRICS`).
_VERTEX_MULTI_TURN_AGENT_BASES: frozenset[str] = frozenset(
    {
        "multi_turn_task_success",
        "multi_turn_trajectory_quality",
        "multi_turn_tool_use_quality",
    }
)


def _vertex_metric_base(vertex_metric_name: str) -> str:
    return re.sub(r"_v\d+$", "", vertex_metric_name.lower())


def _vertex_metric_mode(
    vertex_metric_name: str,
) -> Literal["multi_turn_agent", "multi_turn_chat", "single_turn"]:
    """Classify a Vertex predefined metric by the payload shape Vertex expects."""
    base = _vertex_metric_base(vertex_metric_name)
    if base in _VERTEX_MULTI_TURN_AGENT_BASES:
        return "multi_turn_agent"
    if base.startswith("multi_turn_"):
        return "multi_turn_chat"
    return "single_turn"


def _content_with_role(content: Mapping[str, Any], role: str) -> dict[str, Any]:
    out = dict(content)
    if not out.get("role"):
        out["role"] = role
    return out


def _clean_vertex_agent_data(actual: Sequence[Any], vertex_lib: Any) -> dict[str, Any]:
    data = vertex_lib.agent_data(actual)
    for turn in data.get("turns") or ():
        turn["events"] = [
            ev for ev in (turn.get("events") or ()) if ev.get("content") is not None
        ]
    return data


def _invocation_has_tool_use(invocation: Any) -> bool:
    """Whether an invocation carries any `function_call` or `function_response` part."""
    contents = [ev.content for ev in invocation.events or ()]
    if invocation.final_response is not None:
        contents.append(invocation.final_response)
    for content in contents:
        if content is None:
            continue
        for part in content.parts or ():
            if part.function_call is not None or part.function_response is not None:
                return True
    return False


def _single_turn_fallback_metric(vertex_metric_name: str) -> str | None:
    """Map a multi-turn chat metric to its single-turn counterpart when available."""
    lower = vertex_metric_name.lower()
    if not lower.startswith("multi_turn_"):
        return None
    candidate = lower.removeprefix("multi_turn_")
    try:
        supported = _sdk_compat.supported_predefined_metrics()
    except Exception:
        return None
    if candidate in supported:
        return candidate
    base = _vertex_metric_base(candidate)
    return _resolve_predefined_metric_name(base.upper())


def _vertex_error_message(result: Mapping[str, Any]) -> str | None:
    """Extract the first metric error message returned inside a Vertex EvaluationResult."""
    for case_result in result.get("eval_case_results") or ():
        if not isinstance(case_result, Mapping):
            continue
        for candidate in case_result.get("response_candidate_results") or ():
            if not isinstance(candidate, Mapping):
                continue
            by_metric = candidate.get("metric_results")
            if not isinstance(by_metric, Mapping):
                continue
            for metric_result in by_metric.values():
                if isinstance(metric_result, Mapping):
                    error = metric_result.get("error_message")
                    if error:
                        return str(error)
    return None


class _CustomMetricConfig(pydantic.BaseModel):
    """Configuration for a config-defined custom metric (optional threshold)."""

    model_config = pydantic.ConfigDict(extra="allow")

    threshold: float | None = None


_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _content_to_plain_text(value: Any) -> str:
    """Extract non-thought text from a genai Content dict or plain string."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        if "response" in value and "parts" not in value:
            return _content_to_plain_text(value.get("response"))
        parts = value.get("parts")
        if isinstance(parts, list):
            chunks: list[str] = []
            for part in parts:
                if not isinstance(part, Mapping):
                    continue
                if part.get("thought") is True:
                    continue
                text = part.get("text")
                if isinstance(text, str):
                    chunks.append(text)
            if chunks:
                return "\n".join(chunks)
    return json.dumps(value, default=str)


def _build_custom_metric_instance(inputs: Any, vertex_lib: Any) -> dict[str, Any]:
    """Build the legacy EvalCase-shaped `instance` dict for a custom metric."""
    instance: dict[str, Any] = {}
    test_case = getattr(inputs, "test_case", None)
    if test_case is not None:
        instance.update(test_case.to_json())

    actual = inputs.actual
    if actual:
        if instance.get("prompt") is None:
            instance["prompt"] = _content_with_role(
                actual[0].user_content.to_json(), "user"
            )
        last_actual = actual[-1]
        if last_actual.final_response is not None:
            instance["response"] = _content_with_role(
                last_actual.final_response.to_json(), "model"
            )
        else:
            instance["response"] = {"role": "model", "parts": []}
        instance["agent_data"] = _clean_vertex_agent_data(actual, vertex_lib)
    return instance


def _custom_metric_status(
    score: float | None,
    threshold: float | None,
    direction: Literal["higher", "lower"],
    results_lib: Any,
) -> Any:
    if score is None or not math.isfinite(score):
        return results_lib.EvalStatus.NOT_EVALUATED
    if threshold is None:
        return results_lib.EvalStatus.INFORMATIONAL
    passed = score <= threshold if direction == "lower" else score >= threshold
    return results_lib.EvalStatus.PASSED if passed else results_lib.EvalStatus.FAILED


def _parse_custom_function_return(
    raw: Any, metric_name: str
) -> tuple[float | None, str | None, str | None]:
    """Parse `(score, explanation, error)` returned by a local `evaluate(instance)`."""
    if isinstance(raw, Mapping):
        if "score" not in raw:
            raise TypeError(
                f"Custom metric '{metric_name}' returned a dict without a 'score' key."
            )
        raw_score = raw["score"]
        raw_expl = raw.get("explanation")
        raw_err = raw.get("error_message") or raw.get("error")
    elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
        raw_score = raw
        raw_expl = None
        raw_err = None
    elif hasattr(raw, "score"):
        raw_score = getattr(raw, "score", None)
        raw_expl = getattr(raw, "explanation", None)
        raw_err = getattr(raw, "error_message", None)
    else:
        raise TypeError(
            f"Custom metric '{metric_name}' returned unexpected type "
            f"{type(raw).__name__}; expected float, int, or dict with 'score'."
        )

    explanation = str(raw_expl) if raw_expl is not None else None
    error = str(raw_err) if raw_err else None
    if raw_score is None:
        return None, explanation, error
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
        raise TypeError(
            f"Custom metric '{metric_name}' returned non-numeric score "
            f"{raw_score!r} ({type(raw_score).__name__})."
        )
    score = float(raw_score)
    if not math.isfinite(score):
        raise ValueError(
            f"Custom metric '{metric_name}' returned non-finite score {score!r}."
        )
    return score, explanation, error


async def _evaluate_custom_function_metric(
    inputs: Any,
    config: Any,
    _client: Any,
    *,
    metric_name: str,
    version_label: str,
    direction: Literal["higher", "lower"],
    fn: Any,
) -> Any:
    """Run a local `custom_function` / `custom_function_file` against a Run Bundle trial."""
    from google.agent_eval import results
    from google.agent_eval.hosted import vertex

    if not inputs.actual:
        return results.MetricResult(metric=metric_name, version=version_label)

    instance = _build_custom_metric_instance(inputs, vertex)
    try:
        raw = await _run_in_daemon_thread_with_timeout(
            lambda: fn(instance),
            timeout_seconds=DEFAULT_CUSTOM_FUNCTION_TIMEOUT_SECONDS,
            timeout_message=(
                f"Custom metric '{metric_name}' timed out after "
                f"{DEFAULT_CUSTOM_FUNCTION_TIMEOUT_SECONDS:g}s."
            ),
        )
        score, explanation, error = _parse_custom_function_return(raw, metric_name)
    except Exception as exc:
        # Catch ValueError subclasses (json.JSONDecodeError, pydantic.ValidationError,
        # genai.Client() missing-key ValueError, non-finite NaN) here so grading.py's
        # `except ValueError` does not downgrade a crashing custom metric to NOT_APPLICABLE.
        return results.MetricResult(
            metric=metric_name,
            version=version_label,
            status=results.EvalStatus.NOT_EVALUATED,
            error=f"{type(exc).__name__}: {exc}",
        )
    if error is not None or score is None:
        return results.MetricResult(
            metric=metric_name,
            version=version_label,
            score=score,
            status=results.EvalStatus.NOT_EVALUATED,
            error=error or f"Custom metric '{metric_name}' returned no score.",
            explanation=explanation,
        )
    status = _custom_metric_status(score, config.threshold, direction, results)
    return results.MetricResult(
        metric=metric_name,
        version=version_label,
        score=score,
        status=status,
        explanation=explanation,
    )


def _render_prompt_template(template: str, instance: Mapping[str, Any]) -> str:
    """Substitute known `{field}` placeholders while preserving JSON braces."""
    values: dict[str, str] = {}
    for key, val in instance.items():
        if key in ("prompt", "response", "reference"):
            values[key] = _content_to_plain_text(val)
        elif key == "agent_data":
            values[key] = json.dumps(val, default=str)
        elif isinstance(val, str):
            values[key] = val
        else:
            values[key] = json.dumps(val, default=str)
    values.setdefault("prompt", "")
    values.setdefault("response", "")
    values.setdefault("agent_data", "{}")
    if "reference" not in values:
        values["reference"] = ""
    if "context" not in values:
        values["context"] = ""

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in values:
            return values[name]
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, template)


def _parse_prompt_judge_reply(text: str | None) -> tuple[float | None, str | None]:
    """Parse `(score, explanation)` from a custom `prompt_template` judge reply."""
    if not text:
        return None, None
    cleaned = text.strip()
    candidates: list[str] = [cleaned]
    fenced = _FENCED_JSON_RE.search(cleaned)
    if fenced:
        candidates.insert(0, fenced.group(1).strip())
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(cleaned[first_brace : last_brace + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, Mapping):
            raw_score = parsed.get("score")
            if raw_score is None:
                raw_score = parsed.get("rating")
            if (
                isinstance(raw_score, (int, float))
                and not isinstance(raw_score, bool)
                and math.isfinite(float(raw_score))
            ):
                raw_expl = (
                    parsed.get("explanation")
                    or parsed.get("reason")
                    or parsed.get("reasoning")
                )
                return float(raw_score), (str(raw_expl) if raw_expl is not None else None)

    try:
        numeric = float(cleaned)
    except ValueError:
        return None, None
    return (numeric, None) if math.isfinite(numeric) else (None, None)


async def _evaluate_prompt_template_metric(
    inputs: Any,
    config: Any,
    client: Any,
    *,
    metric_name: str,
    version_label: str,
    direction: Literal["higher", "lower"],
    prompt_template: str,
    judge_model: str,
    sampling_count: int,
    system_instruction: str | None,
    generation_config: Mapping[str, Any] | None,
) -> Any:
    """Run a config-defined `prompt_template` LLM judge over a Run Bundle trial."""
    from google.agent_eval import results
    from google.agent_eval.hosted import vertex
    from google.agent_eval.judges import client as judge_client_lib

    if not inputs.actual:
        return results.MetricResult(metric=metric_name, version=version_label)

    instance = _build_custom_metric_instance(inputs, vertex)
    rendered = _render_prompt_template(prompt_template, instance)
    request = judge_client_lib.JudgeRequest(
        model=judge_model,
        contents=(judge_client_lib.RequestContent(role="user", text=rendered),),
        system_instruction=system_instruction,
        config=judge_client_lib.judge_request_config(generation_config),
    )

    samples: list[Any] = []
    valid_scores: list[float] = []
    explanations: list[str] = []
    model_versions: list[str] = []
    first_error: str | None = None

    for _ in range(sampling_count):
        try:
            reply = await client.generate(request)
        except Exception as exc:
            err_str = f"{type(exc).__name__}: {exc}"
            if first_error is None:
                first_error = err_str
            samples.append(results.JudgeSample(error=err_str))
            continue
        if reply.model_version and reply.model_version not in model_versions:
            model_versions.append(reply.model_version)
        sample_score, sample_expl = _parse_prompt_judge_reply(reply.text)
        if sample_score is not None:
            valid_scores.append(sample_score)
        elif first_error is None:
            first_error = f"Could not parse numeric score from judge reply: {(reply.text or '')[:200]}"
        if sample_expl and sample_expl not in explanations:
            explanations.append(sample_expl)
        samples.append(
            results.JudgeSample(
                score=sample_score,
                error=(
                    None
                    if sample_score is not None
                    else f"Unparsable judge reply: {(reply.text or '')[:200]}"
                ),
                model_version=reply.model_version,
            )
        )

    explanation = "; ".join(explanations) if explanations else None
    overall_score = sum(valid_scores) / len(valid_scores) if valid_scores else None
    if overall_score is None:
        return results.MetricResult(
            metric=metric_name,
            version=version_label,
            status=results.EvalStatus.NOT_EVALUATED,
            judge_model=judge_model,
            model_versions=model_versions or None,
            error=first_error or "Judge returned no score.",
            explanation=explanation,
            turn_results=[
                results.TurnResult(
                    turn_index=len(inputs.actual) - 1,
                    status=results.EvalStatus.NOT_EVALUATED,
                    judge_samples=samples,
                    error=first_error or "Judge returned no score.",
                    explanation=explanation,
                )
            ],
        )

    status = _custom_metric_status(overall_score, config.threshold, direction, results)
    return results.MetricResult(
        metric=metric_name,
        version=version_label,
        score=overall_score,
        status=status,
        judge_model=judge_model,
        model_versions=model_versions or None,
        explanation=explanation,
        turn_results=[
            results.TurnResult(
                turn_index=len(inputs.actual) - 1,
                score=overall_score,
                status=status,
                judge_samples=samples,
                explanation=explanation,
            )
        ],
    )


def _make_hosted_metric_spec(
    *,
    name: str,
    vertex_metric_name: str,
    registry_lib: Any,
    criteria_lib: Any,
    metric_spec_parameters: Mapping[str, Any] | None = None,
    direction: Literal["higher", "lower"] = "higher",
) -> Any:
    match = re.search(r"_(v\d+)$", vertex_metric_name)
    ver_label = match.group(1) if match else "v1"
    mode = _vertex_metric_mode(vertex_metric_name)
    single_turn = mode == "single_turn"
    return registry_lib.MetricSpec(
        name=name,
        version=ver_label,
        kind="judge",
        description=f"Vertex hosted predefined metric ({vertex_metric_name}).",
        config_type=criteria_lib.HostedCriterion,
        evaluate=None,
        requires_reference=False,
        direction=direction,
        # Single-turn metrics average the turns Vertex scored, like the
        # single-turn hosted specs in `DEFAULT_REGISTRY`.
        aggregation="mean_over_scored_turns" if single_turn else "mean",
        fixed_granularity=(
            registry_lib.GRANULARITY_TURN
            if single_turn
            else registry_lib.GRANULARITY_CONVERSATION
        ),
        evaluate_judge=functools.partial(
            _evaluate_vertex_predefined,
            display_name=name,
            vertex_metric_name=vertex_metric_name,
            version_label=ver_label,
            metric_spec_parameters=dict(metric_spec_parameters)
            if metric_spec_parameters
            else None,
        ),
        evaluate_judge_batch=functools.partial(
            _evaluate_vertex_predefined_batch,
            display_name=name,
            vertex_metric_name=vertex_metric_name,
            version_label=ver_label,
            metric_spec_parameters=dict(metric_spec_parameters)
            if metric_spec_parameters
            else None,
        ),
        client_kind=registry_lib.CLIENT_HOSTED,
    )


def _register_custom_metrics(
    reg: Any,
    custom_metrics: Mapping[str, Mapping[str, Any]],
    *,
    registry_lib: Any,
    criteria_lib: Any,
    config_path: Path | None = None,
    requested_metrics: Collection[str] | None = None,
) -> None:
    """Register requested config-defined `custom_metrics` into `reg`."""
    from google.agent_eval.judges import client as judge_client_lib

    config_path_str = str(config_path) if config_path is not None else None
    for m_name, raw_def in custom_metrics.items():
        if requested_metrics is not None and m_name not in requested_metrics:
            continue
        m_dict = dict(raw_def)
        if "rubric_group_name" in m_dict:
            raise click.UsageError(
                f"Custom metric '{m_name}': 'rubric_group_name' is not "
                "supported. To grade a case's 'rubric_groups', use a managed "
                "rubric metric or read instance['rubric_groups'] in a "
                "'custom_function_file'."
            )
        resolved_builtin = _resolve_predefined_metric_name(m_name)
        if not _defines_own_metric_body(m_dict):
            if m_dict.get("metric_spec_parameters") is None:
                try:
                    existing = reg.get(m_name)
                except KeyError:
                    existing = None
                if existing is not None:
                    raw_dir = m_dict.get("direction")
                    if raw_dir is not None:
                        direction = _parse_metric_direction(raw_dir, m_name)
                        if direction != existing.direction:
                            reg.register(
                                replace(existing, direction=direction),
                                replace=True,
                            )
                    continue
            if resolved_builtin is not None:
                raw_params = m_dict.get("metric_spec_parameters")
                if raw_params is not None and not isinstance(raw_params, Mapping):
                    raise click.UsageError(
                        f"Custom metric '{m_name}': 'metric_spec_parameters' must be a mapping."
                    )
                direction = _parse_metric_direction(m_dict.get("direction"), m_name)
                reg.register(
                    _make_hosted_metric_spec(
                        name=m_name,
                        vertex_metric_name=resolved_builtin,
                        registry_lib=registry_lib,
                        criteria_lib=criteria_lib,
                        metric_spec_parameters=raw_params,
                        direction=direction,
                    ),
                    replace=True,
                )
                continue
            if _is_sdk_computed_metric(m_name):
                raise click.UsageError(
                    f"Custom metric '{m_name}': legacy Evaluation Service computation "
                    "metrics are not supported in Run Bundle mode yet; use 'rouge_1' "
                    "or pass --format legacy."
                )
            raise click.UsageError(
                f"Custom metric '{m_name}': needs a 'prompt_template', "
                "'custom_function', or 'custom_function_file' (unless parameterizing "
                "a built-in metric), or pass --format legacy."
            )
        if "remote_custom_function" in m_dict:
            raise click.UsageError(
                f"Custom metric '{m_name}': 'remote_custom_function' is not supported "
                "in Run Bundle mode yet; use 'custom_function' or 'custom_function_file' "
                "with 'execution: local', or pass --format legacy."
            )
        if resolved_builtin is not None and m_name.lower() == resolved_builtin:
            raise click.UsageError(
                f"Custom metric '{m_name}': that name is reserved by the "
                "eval service. Rename the metric (for example "
                f"'my_{m_name}')."
            )

        direction = _parse_metric_direction(m_dict.pop("direction", None), m_name)
        explicit_kind = _parse_metric_kind(m_dict.pop("kind", None), m_name)
        parsed_scale = _parse_metric_scale(m_dict.pop("scale", None), m_name)
        m_dict.pop("threshold", None)

        if "custom_function" in m_dict or "custom_function_file" in m_dict:
            execution = m_dict.pop("execution", "local")
            if execution == "remote":
                raise click.UsageError(
                    f"Custom metric '{m_name}': 'execution: remote' is not supported "
                    "in Run Bundle mode yet; use 'execution: local' or --format legacy."
                )
            if execution != "local":
                raise click.UsageError(
                    f"Custom metric '{m_name}': invalid 'execution' value "
                    f"'{execution}'. Expected 'local' or 'remote'."
                )
        source_path = _resolve_custom_function_file(
            m_dict, m_name, config_path_str, execution=Execution.LOCAL
        )
        if "custom_function" in m_dict:
            fn_value = m_dict["custom_function"]
            if isinstance(fn_value, str):
                version = hashlib.sha256(fn_value.encode("utf-8")).hexdigest()[:12]
                compiled_fn = _compile_custom_function(
                    fn_value, m_name, source_path=source_path
                )
            elif callable(fn_value):
                version = (
                    hashlib.sha256(Path(source_path).read_bytes()).hexdigest()[:12]
                    if source_path is not None
                    else "custom"
                )
                compiled_fn = fn_value
            else:
                raise click.UsageError(
                    f"Custom metric '{m_name}': 'custom_function' must be Python source code."
                )
            # Untagged custom Python callables may be LLM judges or code; only label code/judge when declared.
            spec_kind = (
                "judge"
                if explicit_kind == "llm_judge"
                else "code"
                if explicit_kind == "code"
                else "custom"
            )
            reg.register(
                registry_lib.MetricSpec(
                    name=m_name,
                    version=version,
                    kind=spec_kind,
                    description=f"Custom local Python metric ({m_name}).",
                    config_type=_CustomMetricConfig,
                    evaluate=None,
                    requires_reference=False,
                    direction=direction,
                    scale=parsed_scale,
                    fixed_granularity=registry_lib.GRANULARITY_CONVERSATION,
                    evaluate_judge=functools.partial(
                        _evaluate_custom_function_metric,
                        metric_name=m_name,
                        version_label=version,
                        direction=direction,
                        fn=with_transient_retry(compiled_fn),
                    ),
                    client_kind=registry_lib.CLIENT_NONE,
                ),
                replace=True,
            )
            continue

        if "prompt_template" in m_dict:
            prompt_template = m_dict["prompt_template"]
            if not isinstance(prompt_template, str) or not prompt_template.strip():
                raise click.UsageError(
                    f"Custom metric '{m_name}': 'prompt_template' must be a non-empty string."
                )
            judge_model = str(
                m_dict.get("judge_model")
                or _resolve_default_judge_model()
                or judge_client_lib.AGENTS_CLI_JUDGE_MODEL
            )
            raw_samples = m_dict.get("judge_model_sampling_count", 1)
            if (
                isinstance(raw_samples, bool)
                or not isinstance(raw_samples, int)
                or raw_samples < 1
            ):
                raise click.UsageError(
                    f"Custom metric '{m_name}': 'judge_model_sampling_count' must be an integer >= 1."
                )
            raw_sys = m_dict.get("judge_model_system_instruction")
            system_instruction = str(raw_sys) if raw_sys is not None else None
            raw_gen_cfg = m_dict.get("judge_model_generation_config")
            generation_config = (
                dict(raw_gen_cfg) if isinstance(raw_gen_cfg, Mapping) else None
            )
            version_seed = f"{prompt_template}\n{system_instruction or ''}"
            version = hashlib.sha256(version_seed.encode("utf-8")).hexdigest()[:12]
            reg.register(
                registry_lib.MetricSpec(
                    name=m_name,
                    version=version,
                    kind="judge",
                    description=f"Custom prompt_template LLM judge ({m_name}).",
                    config_type=_CustomMetricConfig,
                    evaluate=None,
                    requires_reference=False,
                    default_config={
                        "judge_model_options": {
                            "judge_model": judge_model,
                            "num_samples": raw_samples,
                        }
                    },
                    direction=direction,
                    scale=parsed_scale,
                    fixed_granularity=registry_lib.GRANULARITY_CONVERSATION,
                    evaluate_judge=functools.partial(
                        _evaluate_prompt_template_metric,
                        metric_name=m_name,
                        version_label=version,
                        direction=direction,
                        prompt_template=prompt_template,
                        judge_model=judge_model,
                        sampling_count=raw_samples,
                        system_instruction=system_instruction,
                        generation_config=generation_config,
                    ),
                    client_kind=registry_lib.CLIENT_JUDGE,
                ),
                replace=True,
            )


def build_cli_metric_registry(
    *,
    custom_metrics: Mapping[str, Mapping[str, Any]] | None = None,
    config_path: Path | None = None,
    requested_metrics: Collection[str] | None = None,
) -> Any:
    """Return a `MetricRegistry` covering local scorer, Vertex predefined, and custom metrics.

    Starts from `google.agent_eval.registry.DEFAULT_REGISTRY`, then registers
    hosted Vertex Evaluation Service specs (requiring a GCP project) for both
    UPPERCASE and lowercase names of every metric in
    `_sdk_compat.supported_predefined_metrics()` (see
    `agents-cli eval metric list`), plus any explicit versioned Vertex
    predefined metric not already in `DEFAULT_REGISTRY`, and any requested
    `custom_metrics` from an agents-cli eval config. `DEFAULT_REGISTRY` does not
    claim lowercase Vertex judge names as local aliases; local code, efficiency,
    and LLM judge metrics remain reachable under their explicit ADK names
    unless explicitly overridden by a custom metric.
    """
    _, _, _, registry_lib, _ = _import_scorer()
    from google.agent_eval.judges import criteria

    reg = registry_lib.MetricRegistry()
    for name in registry_lib.DEFAULT_REGISTRY.names():
        reg.register(registry_lib.DEFAULT_REGISTRY.get(name))

    needs_vertex_catalog = requested_metrics is None
    if not needs_vertex_catalog and requested_metrics is not None:
        custom_map = custom_metrics or {}
        for req_name in requested_metrics:
            if req_name in custom_map:
                needs_vertex_catalog = True
                break
            try:
                reg.get(req_name)
            except KeyError:
                needs_vertex_catalog = True
                break

    if needs_vertex_catalog:
        try:
            supported = _sdk_compat.supported_predefined_metrics()
        except Exception:
            supported = frozenset()

        def _register_hosted(
            name: str, vertex_metric_name: str, *, replace: bool = False
        ) -> None:
            if not replace:
                try:
                    reg.get(name)
                    return
                except KeyError:
                    pass
            reg.register(
                _make_hosted_metric_spec(
                    name=name,
                    vertex_metric_name=vertex_metric_name,
                    registry_lib=registry_lib,
                    criteria_lib=criteria,
                ),
                replace=replace,
            )

        base_names = sorted({re.sub(r"_v\d+$", "", m).lower() for m in supported})
        for base in base_names:
            resolved = _resolve_predefined_metric_name(base)
            if resolved is not None:
                # Register both UPPERCASE (from `eval metric list`) and documented
                # lowercase built-in names as hosted Vertex metrics; `DEFAULT_REGISTRY`
                # keeps local judges under their explicit ADK names (`rubric_based_*_v1`,
                # `hallucinations_v1`, `final_response_match_v2`) so neither collides.
                _register_hosted(base.upper(), resolved)
                _register_hosted(base, resolved)
        for versioned in sorted(supported):
            _register_hosted(versioned, versioned)

    if custom_metrics:
        _register_custom_metrics(
            reg,
            custom_metrics,
            registry_lib=registry_lib,
            criteria_lib=criteria,
            config_path=config_path,
            requested_metrics=requested_metrics,
        )

    return reg


def _attach_case_extras_for_vertex(eval_case: dict[str, Any], inputs: Any) -> None:
    """Forward per-case `rubric_groups` and `context` from TestCase to Vertex."""
    test_case = getattr(inputs, "test_case", None)
    if test_case is None:
        return
    case_json = test_case.to_json()
    rubric_groups = case_json.get("rubric_groups")
    if isinstance(rubric_groups, Mapping) and rubric_groups:
        eval_case["rubric_groups"] = dict(rubric_groups)
    context = case_json.get("context")
    if context is not None:
        eval_case["context"] = context


async def _evaluate_vertex_predefined(
    inputs: Any,
    config: Any,
    client: Any,
    *,
    display_name: str,
    vertex_metric_name: str,
    version_label: str,
    metric_spec_parameters: Mapping[str, Any] | None = None,
) -> Any:
    """Evaluate a Vertex predefined metric listed by `eval metric list` on one trajectory.

    Routes by Vertex Eval Service's three payload contracts:
    - ``multi_turn_agent`` (``MULTI_TURN_TASK_SUCCESS``,
      ``MULTI_TURN_TRAJECTORY_QUALITY``, ``MULTI_TURN_TOOL_USE_QUALITY``):
      one conversation-level case with multi-turn ``agent_data``.
    - ``multi_turn_chat`` (``MULTI_TURN_GENERAL_QUALITY``,
      ``MULTI_TURN_TEXT_QUALITY``): one conversation-level case with
      ``conversation_history`` + current ``prompt`` / ``responses`` and no
      multi-turn ``agent_data``.
    - ``single_turn`` (``FINAL_RESPONSE_QUALITY``, ``GENERAL_QUALITY``, etc.):
      one single-turn case per turn with single-turn ``agent_data``, matching
      ADK/scorer per-turn semantics.
    """
    [result] = await _evaluate_vertex_predefined_batch(
        [inputs],
        config,
        client,
        display_name=display_name,
        vertex_metric_name=vertex_metric_name,
        version_label=version_label,
        metric_spec_parameters=metric_spec_parameters,
    )
    return result


def _build_single_turn_vertex_case(
    turn_actual: Any,
    turn_expected: Any,
    inputs: Any,
    vertex: Any,
) -> dict[str, Any]:
    eval_case: dict[str, Any] = {
        "prompt": _content_with_role(turn_actual.user_content.to_json(), "user"),
        "agent_data": _clean_vertex_agent_data([turn_actual], vertex),
    }
    if turn_actual.final_response is not None:
        eval_case["responses"] = [
            {
                "response": _content_with_role(
                    turn_actual.final_response.to_json(), "model"
                )
            }
        ]
    if turn_expected is not None and turn_expected.final_response is not None:
        eval_case["reference"] = {
            "response": _content_with_role(
                turn_expected.final_response.to_json(), "model"
            )
        }
    _attach_case_extras_for_vertex(eval_case, inputs)
    return eval_case


def _build_multi_turn_vertex_case(
    actual: Sequence[Any],
    expected: Sequence[Any],
    inputs: Any,
    *,
    mode: str,
    vertex: Any,
) -> dict[str, Any]:
    last_actual = actual[-1]
    last_expected = expected[-1]
    eval_case: dict[str, Any] = {
        "prompt": _content_with_role(last_actual.user_content.to_json(), "user"),
    }
    if mode == "multi_turn_agent":
        eval_case["agent_data"] = _clean_vertex_agent_data(actual, vertex)
    else:
        history: list[dict[str, Any]] = []
        for idx, prior in enumerate(actual[:-1]):
            turn_id = prior.invocation_id or str(idx)
            history.append(
                {
                    "turn_id": turn_id,
                    "author": "user",
                    "content": _content_with_role(prior.user_content.to_json(), "user"),
                }
            )
            if prior.final_response is not None:
                history.append(
                    {
                        "turn_id": turn_id,
                        "author": "model",
                        "content": _content_with_role(
                            prior.final_response.to_json(), "model"
                        ),
                    }
                )
        eval_case["conversation_history"] = history

    if last_actual.final_response is not None:
        eval_case["responses"] = [
            {
                "response": _content_with_role(
                    last_actual.final_response.to_json(), "model"
                )
            }
        ]
    if last_expected is not None and last_expected.final_response is not None:
        eval_case["reference"] = {
            "response": _content_with_role(
                last_expected.final_response.to_json(), "model"
            )
        }
    _attach_case_extras_for_vertex(eval_case, inputs)
    return eval_case


async def _evaluate_vertex_predefined_batch(
    items: Sequence[Any],
    config: Any,
    client: Any,
    *,
    display_name: str,
    vertex_metric_name: str,
    version_label: str,
    metric_spec_parameters: Mapping[str, Any] | None = None,
) -> list[Any]:
    """Score every trajectory in `items` with one `evals.evaluate` per Vertex metric."""
    from google.agent_eval import results
    from google.agent_eval.hosted import vertex
    from google.agent_eval.judges import engine

    if not items:
        return []

    mode = _vertex_metric_mode(vertex_metric_name)
    base_name = _vertex_metric_base(vertex_metric_name)
    params_copy = dict(metric_spec_parameters) if metric_spec_parameters else None

    if mode == "single_turn":
        per_item_turns: list[list[Any]] = []
        batch_cases: list[dict[str, Any]] = []
        # (item_idx, turn_idx, paired_with_reference)
        slot_map: list[tuple[int, int, bool]] = []

        for item_idx, inputs in enumerate(items):
            engine.validate_lengths(inputs.actual, inputs.expected)
            actual = inputs.actual
            if not actual:
                per_item_turns.append([])
                continue
            expected = (
                inputs.expected if inputs.expected is not None else [None] * len(actual)
            )
            turns_for_item: list[Any] = [None] * len(actual)
            for turn_idx, (turn_actual, turn_expected) in enumerate(
                zip(actual, expected, strict=True)
            ):
                paired = turn_expected is not None
                if base_name == "tool_use_quality" and not _invocation_has_tool_use(
                    turn_actual
                ):
                    turns_for_item[turn_idx] = results.TurnResult(
                        turn_index=turn_idx,
                        status=results.EvalStatus.NOT_EVALUATED,
                        paired_with_reference=paired,
                    )
                    continue
                batch_cases.append(
                    _build_single_turn_vertex_case(
                        turn_actual, turn_expected, inputs, vertex
                    )
                )
                slot_map.append((item_idx, turn_idx, paired))
            per_item_turns.append(turns_for_item)

        if batch_cases:
            request = vertex.HostedRequest(
                metric={"name": vertex_metric_name, "version": None},
                dataset={"eval_cases": batch_cases},
                metric_spec_parameters=params_copy,
            )
            try:
                raw_result = await client.evaluate(request)
            except Exception as exc:
                for item_idx, turn_idx, paired in slot_map:
                    if vertex.is_no_applicable_rubric_error(exc):
                        per_item_turns[item_idx][turn_idx] = results.TurnResult(
                            turn_index=turn_idx,
                            status=results.EvalStatus.NOT_EVALUATED,
                            paired_with_reference=paired,
                        )
                    else:
                        per_item_turns[item_idx][turn_idx] = engine.failed_turn(
                            turn_idx, [exc], paired=paired
                        )
            else:
                case_views = vertex.case_results_from_result(raw_result, len(batch_cases))
                for (item_idx, turn_idx, paired), case_view in zip(
                    slot_map, case_views, strict=True
                ):
                    if case_view is None:
                        per_item_turns[item_idx][turn_idx] = engine.failed_turn(
                            turn_idx,
                            [
                                RuntimeError(
                                    f"Missing eval_case_result for {display_name} "
                                    f"turn {turn_idx}."
                                )
                            ],
                            paired=paired,
                        )
                        continue
                    if vertex.is_not_applicable_result(case_view):
                        per_item_turns[item_idx][turn_idx] = results.TurnResult(
                            turn_index=turn_idx,
                            status=results.EvalStatus.NOT_EVALUATED,
                            paired_with_reference=paired,
                        )
                        continue
                    turn_score = vertex.score_from_result(case_view)
                    rubric_scores = vertex.rubric_scores_from_result(case_view)
                    turn_error = (
                        _vertex_error_message(case_view) if turn_score is None else None
                    )
                    per_item_turns[item_idx][turn_idx] = results.TurnResult(
                        turn_index=turn_idx,
                        score=turn_score,
                        status=engine.eval_status(turn_score, config.threshold),
                        paired_with_reference=paired,
                        rubric_scores=rubric_scores,
                        judge_samples=[
                            results.JudgeSample(
                                score=turn_score,
                                rubric_scores=rubric_scores,
                                error=turn_error,
                            )
                        ],
                        error=turn_error,
                    )

        output: list[Any] = []
        for turns_for_item in per_item_turns:
            if not turns_for_item:
                output.append(
                    results.MetricResult(metric=display_name, version=version_label)
                )
                continue
            scored_values = [t.score for t in turns_for_item if t.score is not None]
            overall_score = (
                sum(scored_values) / len(scored_values) if scored_values else None
            )
            output.append(
                results.MetricResult(
                    metric=display_name,
                    version=version_label,
                    score=overall_score,
                    status=engine.eval_status(overall_score, config.threshold),
                    turn_results=turns_for_item,
                )
            )
        return output

    # Multi-turn (multi_turn_agent / multi_turn_chat): one case per trajectory.
    output_slots: list[Any] = [None] * len(items)
    primary_entries: list[tuple[int, Sequence[Any], Sequence[Any], dict[str, Any]]] = []
    fallback_entries: list[tuple[int, Sequence[Any], Sequence[Any], dict[str, Any]]] = []
    fallback_metric_name: str | None = (
        _single_turn_fallback_metric(vertex_metric_name)
        if mode == "multi_turn_chat"
        else None
    )

    for item_idx, inputs in enumerate(items):
        engine.validate_lengths(inputs.actual, inputs.expected)
        actual = inputs.actual
        if not actual:
            output_slots[item_idx] = results.MetricResult(
                metric=display_name, version=version_label
            )
            continue
        expected = (
            inputs.expected if inputs.expected is not None else [None] * len(actual)
        )
        eval_case = _build_multi_turn_vertex_case(
            actual, expected, inputs, mode=mode, vertex=vertex
        )
        if fallback_metric_name is not None and len(actual) == 1:
            fallback_case = {
                k: v for k, v in eval_case.items() if k != "conversation_history"
            }
            fallback_entries.append((item_idx, actual, expected, fallback_case))
        else:
            primary_entries.append((item_idx, actual, expected, eval_case))

    async def _run_group(
        group_metric_name: str,
        entries: list[tuple[int, Sequence[Any], Sequence[Any], dict[str, Any]]],
    ) -> None:
        if not entries:
            return
        request = vertex.HostedRequest(
            metric={"name": group_metric_name, "version": None},
            dataset={"eval_cases": [entry[3] for entry in entries]},
            metric_spec_parameters=params_copy,
        )
        try:
            raw_result = await client.evaluate(request)
        except Exception as exc:
            if vertex.is_no_applicable_rubric_error(exc):
                for item_idx, _, _, _ in entries:
                    output_slots[item_idx] = results.MetricResult(
                        metric=display_name, version=version_label
                    )
                return
            raise

        case_views = vertex.case_results_from_result(raw_result, len(entries))
        for (item_idx, actual, expected, _), case_view in zip(
            entries, case_views, strict=True
        ):
            if case_view is None:
                err_msg = f"Missing eval_case_result for {display_name}."
                output_slots[item_idx] = results.MetricResult(
                    metric=display_name,
                    version=version_label,
                    error=err_msg,
                )
                continue
            if vertex.is_not_applicable_result(case_view):
                output_slots[item_idx] = results.MetricResult(
                    metric=display_name, version=version_label
                )
                continue
            score = vertex.score_from_result(case_view)
            result_error = _vertex_error_message(case_view) if score is None else None
            rubric_scores = vertex.rubric_scores_from_result(case_view)
            status = engine.eval_status(score, config.threshold)
            turns = [
                results.TurnResult(
                    turn_index=idx,
                    status=results.EvalStatus.NOT_EVALUATED,
                    paired_with_reference=expected[idx] is not None,
                )
                for idx in range(len(actual) - 1)
            ]
            turns.append(
                results.TurnResult(
                    turn_index=len(actual) - 1,
                    score=score,
                    status=status,
                    paired_with_reference=expected[-1] is not None,
                    rubric_scores=rubric_scores,
                    judge_samples=[
                        results.JudgeSample(
                            score=score,
                            rubric_scores=rubric_scores,
                            error=result_error,
                        )
                    ],
                    error=result_error,
                )
            )
            output_slots[item_idx] = results.MetricResult(
                metric=display_name,
                version=version_label,
                score=score,
                status=status,
                turn_results=turns,
                rubric_scores=rubric_scores,
                error=result_error,
            )

    if fallback_entries and fallback_metric_name is not None:
        if len(fallback_entries) == 1:
            logger.warning(
                "%s: %s requires prior conversation_history; scored "
                "this single-turn case with %s instead.",
                display_name,
                vertex_metric_name,
                fallback_metric_name,
            )
        else:
            logger.warning(
                "%s: %s requires prior conversation_history; scored "
                "%d single-turn cases with %s instead.",
                display_name,
                vertex_metric_name,
                len(fallback_entries),
                fallback_metric_name,
            )

    await _run_group(vertex_metric_name, primary_entries)
    if fallback_metric_name is not None:
        await _run_group(fallback_metric_name, fallback_entries)

    return [
        slot
        if slot is not None
        else results.MetricResult(metric=display_name, version=version_label)
        for slot in output_slots
    ]


def _cli_version() -> str:
    try:
        return importlib.metadata.version("google-agents-cli")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


def resolve_run_bundle_dir(
    run_ref: str,
    *,
    project_root: Path | None = None,
    cwd: Path | None = None,
) -> Path | None:
    """Resolve a Run Bundle path or run ID to a directory containing `run.json`."""
    base_cwd = cwd or Path.cwd()
    raw_path = Path(run_ref)
    candidates: list[Path] = []
    if raw_path.is_absolute():
        candidates.append(raw_path)
    else:
        candidates.append(base_cwd / raw_path)

    for candidate in candidates:
        if candidate.is_dir() and (candidate / RUN_FILE).is_file():
            return candidate.resolve()
        if candidate.is_file() and candidate.name == RUN_FILE:
            return candidate.parent.resolve()

    if (
        run_ref
        and run_ref not in (".", "..")
        and "/" not in run_ref
        and "\\" not in run_ref
        and "\x00" not in run_ref
    ):
        roots = [root for root in (project_root, base_cwd) if root is not None]
        for root in roots:
            bundle_candidate = root / _paths.ARTIFACTS_DIR / RUNS_SUBDIR / run_ref
            if bundle_candidate.is_dir() and (bundle_candidate / RUN_FILE).is_file():
                return bundle_candidate.resolve()
    return None


def load_bundle_custom_metrics(
    config_path: Path | None,
) -> dict[str, dict[str, Any]]:
    """Load the `custom_metrics` pool from an agents-cli eval config file, if any."""
    if config_path is None:
        return {}
    loaded = _config.load_eval_config_file(config_path)
    return dict(loaded.custom_metrics)


def load_bundle_grading_config(
    config_path: Path | None,
    *,
    metrics_str: str | None = None,
) -> tuple[dict[str, dict[str, Any] | None] | None, dict[str, Any] | None]:
    """Load metrics and optional multi-trial config for Run Bundle grading via `eval._config`."""
    loaded = _config.load_eval_config_file(config_path, metrics_str=metrics_str)
    return loaded.metrics, loaded.multi_trial_config


def require_gcp_project_for_hosted_metrics(
    hosted_metric_names: Sequence[str],
    *,
    project: str | None = None,
) -> str:
    """Resolve a GCP project for Vertex-hosted metrics, or fail clearly."""
    resolved_project = _gcp_project.resolve_gcp_project(project, required=False)
    if not resolved_project:
        hosted_names = ", ".join(hosted_metric_names)
        raise click.ClickException(
            f"Hosted Vertex metric(s) ({hosted_names}) require a GCP project. "
            "Set one with --project <PROJECT_ID>, GOOGLE_CLOUD_PROJECT, or "
            "`gcloud config set project <PROJECT_ID>`, or use local metrics / "
            "config custom_metrics (which work with GEMINI_API_KEY alone)."
        )
    return resolved_project


def _resolve_default_judge_model() -> str | None:
    """Resolve an explicit CLI override or Enterprise-mode default judge model."""
    explicit = os.environ.get("AGENTS_CLI_JUDGE_MODEL", "").strip()
    if explicit:
        return explicit
    if os.environ.get("GOOGLE_GENAI_USE_ENTERPRISE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }:
        from google.agent_eval.judges import client as judge_client_lib

        return judge_client_lib.AGENTS_CLI_JUDGE_MODEL
    return None


def _inject_semantic_matcher_model(matcher: Any, default_model: str) -> Any:
    if isinstance(matcher, Mapping) and matcher.get("type") == "semantic":
        if not matcher.get("model"):
            return {**matcher, "model": default_model}
    return matcher


def _with_default_tool_param_judge_model(
    cfg: Mapping[str, Any] | None, default_model: str
) -> dict[str, Any] | None:
    if cfg is None:
        return None
    out = dict(cfg)
    args_key = (
        "argsMatcher"
        if "argsMatcher" in out and "args_matcher" not in out
        else "args_matcher"
    )
    args_matcher = out.get(args_key)
    if not isinstance(args_matcher, Mapping):
        return out
    updated_args = dict(args_matcher)
    changed = False
    for default_key in ("default_matcher", "defaultMatcher"):
        if default_key in updated_args:
            nxt = _inject_semantic_matcher_model(updated_args[default_key], default_model)
            if nxt is not updated_args[default_key]:
                updated_args[default_key] = nxt
                changed = True
    for per_arg_key in ("per_arg_matchers", "perArgMatchers"):
        raw_per_arg = updated_args.get(per_arg_key)
        if isinstance(raw_per_arg, Mapping):
            new_per_arg = dict(raw_per_arg)
            arg_changed = False
            for arg_name, matcher in raw_per_arg.items():
                nxt = _inject_semantic_matcher_model(matcher, default_model)
                if nxt is not matcher:
                    new_per_arg[arg_name] = nxt
                    arg_changed = True
            if arg_changed:
                updated_args[per_arg_key] = new_per_arg
                changed = True
    if changed:
        out[args_key] = updated_args
    return out


def _apply_default_judge_model(
    metrics_map: Mapping[str, Mapping[str, Any] | None] | None,
    *,
    registry: Any,
    registry_lib: Any,
    default_model: str | None,
) -> dict[str, dict[str, Any] | None] | None:
    """Inject ``default_model`` into local judge metric configs lacking an explicit model."""
    if metrics_map is None:
        return None
    out: dict[str, dict[str, Any] | None] = {
        name: (dict(cfg) if cfg is not None else None)
        for name, cfg in metrics_map.items()
    }
    if default_model is None:
        return out
    for name, raw_cfg in list(out.items()):
        try:
            spec = registry.get(name)
        except KeyError:
            continue
        if spec.name == "tool_parameter_match":
            out[name] = _with_default_tool_param_judge_model(raw_cfg, default_model)
            continue
        if spec.client_kind != registry_lib.CLIENT_JUDGE:
            continue
        spec_default_cfg = getattr(spec, "default_config", None)
        default_jmo = (
            spec_default_cfg.get("judge_model_options")
            if isinstance(spec_default_cfg, Mapping)
            else None
        )
        if isinstance(default_jmo, Mapping) and (
            default_jmo.get("judge_model") or default_jmo.get("judgeModel")
        ):
            continue
        cfg = dict(raw_cfg) if raw_cfg is not None else {}
        snake_jmo = cfg.get("judge_model_options")
        camel_jmo = cfg.get("judgeModelOptions")
        has_snake_model = isinstance(snake_jmo, Mapping) and bool(
            snake_jmo.get("judge_model") or snake_jmo.get("judgeModel")
        )
        has_camel_model = isinstance(camel_jmo, Mapping) and bool(
            camel_jmo.get("judge_model") or camel_jmo.get("judgeModel")
        )
        if has_snake_model or has_camel_model:
            continue
        merged_jmo: dict[str, Any] = (
            dict(default_jmo) if isinstance(default_jmo, Mapping) else {}
        )
        if isinstance(camel_jmo, Mapping):
            merged_jmo.update(camel_jmo)
        if isinstance(snake_jmo, Mapping):
            merged_jmo.update(snake_jmo)
        if (
            camel_jmo is None
            and snake_jmo is None
            and cfg.get("judgeModelOptions") is not None
        ):
            continue
        merged_jmo.pop("judgeModel", None)
        merged_jmo["judge_model"] = default_model
        cfg.pop("judgeModelOptions", None)
        cfg["judge_model_options"] = merged_jmo
        out[name] = cfg
    return out


def _normalize_metrics_arg(
    metrics: Mapping[str, Mapping[str, Any] | None] | Sequence[str] | None,
    *,
    registry: Any,
) -> dict[str, dict[str, Any] | None] | None:
    """Validate metric names and copy per-metric config without inventing thresholds."""
    if metrics is None:
        return None
    if isinstance(metrics, Mapping):
        mapping = cast(Mapping[str, Mapping[str, Any] | None], metrics)
        items: list[tuple[str, Mapping[str, Any] | None]] = [
            (str(k), v) for k, v in mapping.items()
        ]
    else:
        items = [(str(name), None) for name in metrics]

    normalized: dict[str, dict[str, Any] | None] = {}
    for name, raw_cfg in items:
        try:
            registry.get(name)
        except KeyError as exc:
            if _is_sdk_computed_metric(name):
                raise click.UsageError(
                    f"Metric {name!r} is a legacy Evaluation Service computation "
                    "metric and is not supported in Run Bundle mode yet; use "
                    "'rouge_1' or pass --format legacy."
                ) from exc
            valid = ", ".join(registry.names())
            raise click.UsageError(
                f"Unknown metric {name!r}. Valid local/hosted scorer metrics: {valid}."
            ) from exc
        normalized[name] = dict(raw_cfg) if raw_cfg is not None else None
    return normalized


async def _run_in_daemon_thread_with_timeout(
    fn: Callable[[], Any],
    *,
    timeout_seconds: float,
    timeout_message: str,
    cancel_event: threading.Event | None = None,
) -> Any:
    """Run blocking `fn` on a daemon thread with a strict wall-clock timeout.

    Unlike `asyncio.to_thread`, a timed-out call does not keep the event loop's
    default executor alive during `asyncio.run()` shutdown.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()

    def _worker() -> None:
        try:
            value = fn()
        except BaseException as exc:  # pragma: no cover - bridged to loop
            if not loop.is_closed():
                loop.call_soon_threadsafe(
                    lambda e=exc: None if future.done() else future.set_exception(e)
                )
        else:
            if not loop.is_closed():
                loop.call_soon_threadsafe(
                    lambda v=value: None if future.done() else future.set_result(v)
                )

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    try:
        return await asyncio.wait_for(future, timeout=timeout_seconds)
    except TimeoutError as exc:
        if cancel_event is not None:
            cancel_event.set()
        raise TimeoutError(timeout_message) from exc


class _RateLimiter:
    """Thread-safe pacing: admits one call every `1 / rate` seconds."""

    def __init__(self, rate: float) -> None:
        self._interval = 1.0 / rate
        self._next = time.monotonic()
        self._lock = threading.Lock()

    def reserve(self, deadline_monotonic: float | None = None) -> float:
        """Take the next slot and return the seconds until it; refuse one past the deadline."""
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            if deadline_monotonic is not None and start >= deadline_monotonic:
                raise RuntimeError("Evaluation request cancelled after timeout.")
            self._next = start + self._interval
        return start - now

    def wait(self, deadline_monotonic: float | None = None) -> None:
        time.sleep(self.reserve(deadline_monotonic))


class _PacedJudgeClient:
    """A `JudgeClient` that starts at most `qps` judge model calls per second."""

    def __init__(self, inner: Any, *, qps: float) -> None:
        self._inner = inner
        self._limiter = _RateLimiter(qps)

    async def generate(self, request: Any) -> Any:
        await asyncio.sleep(self._limiter.reserve())
        return await self._inner.generate(request)

    async def aclose(self) -> None:
        aclose = getattr(self._inner, "aclose", None)
        if callable(aclose):
            await aclose()


def _default_judge_client(qps: float) -> _PacedJudgeClient:
    # Lazy import so code-only grading never touches google-genai.
    from google.agent_eval.judges import genai_client

    return _PacedJudgeClient(genai_client.GenaiJudgeClient(), qps=qps)


def _grading_concurrency(
    *,
    concurrency: int | None,
    has_judges: bool,
    clients_injected: bool,
    qps: float,
) -> int:
    if concurrency is not None:
        return max(1, concurrency)
    if has_judges and not clients_injected:
        return min(max(1, math.ceil(qps)), MAX_GRADING_CONCURRENCY)
    return 1


class _VertexHostedClient:
    """Adapter from `google.agent_eval.hosted.vertex.HostedClient` to AgentPlatformClient."""

    def __init__(
        self,
        *,
        project: str,
        location: str,
        qps: float,
        http_timeout_seconds: float = DEFAULT_HOSTED_HTTP_TIMEOUT_SECONDS,
        call_timeout_seconds: float = DEFAULT_HOSTED_CALL_TIMEOUT_SECONDS,
        parallel_metrics: int = 1,
    ) -> None:
        self._project = project
        self._location = location
        self._qps = qps
        self._http_timeout_seconds = min(http_timeout_seconds, call_timeout_seconds)
        self._call_timeout_seconds = call_timeout_seconds
        self._parallel_metrics = max(1, parallel_metrics)
        # One limiter for every metric's evals.evaluate, so --qps is the run's total.
        self._limiter = _RateLimiter(qps)

    def _build_client(
        self, *, cancel_event: threading.Event, deadline_monotonic: float
    ) -> Any:
        """Build a dedicated per-call AgentPlatformClient (safe for concurrent mTLS)."""
        # Lazy import so offline local grading never loads the Vertex/GenAI SDKs.
        from google.agents.cli._agent_platform import AgentPlatformClient

        # agentplatform._evals_metric_handlers._call_with_retry already retries
        # transient HTTP errors; keep outer SDK retries at 1 to avoid 5x5=25x stalls.
        client = AgentPlatformClient(
            project=self._project,
            location=self._location,
            timeout_seconds=self._http_timeout_seconds,
            retry_options={"attempts": 1},
        )
        _sdk_compat.install_eval_not_applicable_guard(
            client,
            is_not_applicable=is_no_applicable_rubric_error,
            explanation=NOT_APPLICABLE_EXPLANATION,
            is_cancelled=cancel_event.is_set,
            deadline_monotonic=deadline_monotonic,
            before_evaluate_request=functools.partial(
                self._limiter.wait, deadline_monotonic
            ),
        )
        return client

    async def evaluate(self, request: Any) -> Mapping[str, Any]:
        # Lazy import keeps the module free of SDK types until a hosted metric runs.
        from google.agents.cli._agent_platform_types import types as vertex_types

        dataset = vertex_types.EvaluationDataset.model_validate(request.dataset)
        metric_name = str(request.metric.get("name", "")).lower()
        version = request.metric.get("version")
        metric_arg = f"{metric_name}_{version}" if version else metric_name
        spec_params = getattr(request, "metric_spec_parameters", None)
        sdk_metric: Any = (
            vertex_types.LLMMetric.model_validate(
                {
                    "name": metric_arg,
                    "metric_spec_parameters": dict(spec_params),
                }
            )
            if isinstance(spec_params, Mapping) and spec_params
            else metric_arg
        )
        case_count = len(dataset.eval_cases or ())
        if case_count == 0 and isinstance(request.dataset, Mapping):
            rows = request.dataset.get("eval_dataset_rows")
            if isinstance(rows, Sequence) and not isinstance(rows, str):
                case_count = len(rows)
        effective_qps = max(self._qps, 1.0)
        # Metrics graded at once share the limiter, so each gets 1/parallel_metrics of --qps.
        extra_waves = max(0.0, (case_count - 1) * self._parallel_metrics / effective_qps)
        batch_timeout = self._call_timeout_seconds + extra_waves * 5.0

        cancel_event = threading.Event()
        deadline = time.monotonic() + batch_timeout

        def _call() -> dict[str, Any]:
            client = self._build_client(
                cancel_event=cancel_event, deadline_monotonic=deadline
            )
            result = client.evals.evaluate(
                dataset=dataset,
                metrics=[sdk_metric],
                config={"evaluation_service_qps": self._qps},
            )
            result = normalize_not_applicable_results(result)
            dump = result.model_dump(mode="json")
            mark_not_applicable_in_dump(dump)
            return dump

        return await _run_in_daemon_thread_with_timeout(
            _call,
            timeout_seconds=batch_timeout + HOSTED_BATCH_GRACE_SECONDS,
            timeout_message=(
                f"Vertex hosted metric '{metric_arg}' timed out after "
                f"{batch_timeout + HOSTED_BATCH_GRACE_SECONDS:g}s "
                f"(cases={case_count}, project={self._project}, location={self._location})."
            ),
            cancel_event=cancel_event,
        )


def _format_grade_progress(progress: Any) -> str:
    """Format a `GradeProgress` snapshot as a single flushed progress line."""
    if progress.event == "started":
        metrics_csv = ", ".join(progress.metric_names)
        total_cases = progress.total_cases
        total_trials = getattr(progress, "total_trials", None)
        if total_trials is not None and total_trials > total_cases:
            case_word = "case" if total_cases == 1 else "cases"
            if total_cases > 0 and total_trials % total_cases == 0:
                trials_per_case = total_trials // total_cases
                scope = f"{total_trials} trials ({total_cases} {case_word} × {trials_per_case})"
            else:
                scope = f"{total_trials} trials ({total_cases} {case_word})"
        else:
            scope = f"{total_cases} case(s)"
        return (
            f"[grade] Grading {scope} with "
            f"{len(progress.metric_names)} metric(s): {metrics_csv}"
        )
    if progress.event == "batch_started":
        return (
            f"[grade] {progress.metric_name}: scoring {progress.batch_size} "
            "trial(s) in batched calls; results print when they return"
        )
    case_label = str(progress.case_id or "case")
    if progress.trial_index:
        case_label = f"{case_label}#{progress.trial_index}"
    elapsed = (
        f"{progress.elapsed_seconds:.1f}s"
        if progress.elapsed_seconds is not None
        else "0.0s"
    )
    if progress.error:
        detail = f"ERROR ({elapsed}) - {progress.error}"
    elif progress.score is not None:
        detail = f"{progress.score:.4f} ({elapsed})"
    else:
        detail = f"n/a ({elapsed})"
    return (
        f"[grade] [{progress.completed}/{progress.total}] "
        f"{case_label} / {progress.metric_name}: {detail}"
    )


def _make_progress_printer(console: Console) -> Callable[[Any], None]:
    def _on_progress(progress: Any) -> None:
        console.print(
            _format_grade_progress(progress),
            markup=False,
            highlight=False,
        )
        file_obj = getattr(console, "file", None)
        flush = getattr(file_obj, "flush", None)
        if callable(flush):
            flush()

    return _on_progress


def _verdict_exit_code(
    status: VerdictStatus | None,
    *,
    all_crashed: bool = False,
    judge_errors: int = 0,
) -> int:
    if status == "FAIL":
        return EXIT_FAIL
    if status == "INCONCLUSIVE":
        return EXIT_USAGE_OR_INCONCLUSIVE
    if status == "PASS":
        return EXIT_PASS
    if all_crashed:
        return EXIT_FAIL
    if judge_errors > 0:
        return EXIT_USAGE_OR_INCONCLUSIVE
    return EXIT_PASS


def _reconcile_fail_under_with_metrics(
    normalized_metrics: dict[str, dict[str, Any] | None] | None,
    default_metrics: Any,
    fail_under: Mapping[str, float],
    registry: Any,
) -> dict[str, dict[str, Any] | None] | None:
    """Reconcile per-metric `--fail-under METRIC=SCORE` with planned bundle metrics.

    `--fail-under METRIC=SCORE` gates aggregate metric means in `bundle_verdict`,
    not per-case thresholds. When a metric named in `--fail-under` also had a
    config threshold, clear that per-case threshold so the CLI flag overrides it
    instead of fighting it, and warn on any `--fail-under` metric not graded.
    """
    from google.agents.cli.eval._grade_verdict import matching_metric_name

    if normalized_metrics is not None:
        metric_names = list(normalized_metrics)
    elif isinstance(default_metrics, Mapping):
        metric_names = [str(k) for k in default_metrics]
    else:
        metric_names = [str(name) for name in default_metrics]

    updated = (
        {k: (dict(v) if v is not None else None) for k, v in normalized_metrics.items()}
        if normalized_metrics is not None
        else None
    )

    used: set[str] = set()
    for metric_name in metric_names:
        candidates = [metric_name]
        try:
            spec = registry.get(metric_name)
        except KeyError:
            spec = None
        if spec is not None:
            if getattr(spec, "name", None):
                candidates.append(str(spec.name))
            candidates.extend(str(a) for a in (getattr(spec, "aliases", ()) or ()))

        matched: str | None = None
        for candidate in candidates:
            matched = matching_metric_name(candidate, fail_under)
            if matched is not None:
                break
        if matched is None:
            continue
        used.add(matched)
        if updated is not None:
            cfg_entry = updated.get(metric_name)
            if isinstance(cfg_entry, dict) and "threshold" in cfg_entry:
                configured = cfg_entry.pop("threshold")
                flagged = float(fail_under[matched])
                if configured != flagged:
                    logging.info(
                        "--fail-under %g overrides the eval config threshold %g for %s.",
                        flagged,
                        configured,
                        metric_name,
                    )
                updated[metric_name] = cfg_entry or None

    unused = sorted(n for n in fail_under if n not in used)
    if unused:
        logging.warning(
            "Ignoring --fail-under for metric(s) that weren't graded: %s.",
            ", ".join(unused),
        )
    return updated


def _thread_lock_depths() -> dict[str, int]:
    depths = getattr(_BUNDLE_LOCK_STATE, "depths", None)
    if depths is None:
        depths = {}
        _BUNDLE_LOCK_STATE.depths = depths
    return depths


def _lock_contention_error(
    bundle_dir: Path,
    lock_path: Path,
    *,
    holder_operation: str | None = None,
) -> click.ClickException:
    run_label = bundle_dir.name
    detail = f" ({holder_operation})" if holder_operation else ""
    return click.ClickException(
        f"Run Bundle {run_label!r} is currently locked by another in-place write"
        f"{detail} ({lock_path}). Wait for it to finish and retry."
    )


def _release_bundle_file_lock(lock: filelock.FileLock) -> None:
    """Release the OS advisory lock (separate helper so tests can observe ordering)."""
    lock.release()


@contextlib.contextmanager
def bundle_write_lock(
    bundle_dir: Path, *, operation: str = "eval grade"
) -> Iterator[None]:
    """Acquire an exclusive OS advisory lock for in-place Run Bundle writes.

    Uses ``filelock.FileLock(timeout=0)`` so OS kernels release the lock
    automatically if the holder crashes (no stale-lock TOCTOU races or PID
    reuse bugs, and portable across POSIX and Windows). Reentrant on the same
    thread; fails fast across distinct threads and across processes.
    """
    resolved_dir = bundle_dir.resolve()
    lock_path = resolved_dir / BUNDLE_LOCK_FILE
    if lock_path.is_symlink():
        raise click.ClickException(
            f"Refusing to use symlinked bundle lock file: {lock_path}"
        )

    lock_key = os.path.normcase(str(lock_path))
    depths = _thread_lock_depths()
    if depths.get(lock_key, 0) > 0:
        depths[lock_key] += 1
        try:
            yield
        finally:
            depths[lock_key] -= 1
        return

    with _ACTIVE_BUNDLE_LOCKS_GUARD:
        holder_op = _ACTIVE_BUNDLE_LOCKS.get(lock_key)
        if holder_op is not None:
            raise _lock_contention_error(
                resolved_dir, lock_path, holder_operation=holder_op
            )
        _ACTIVE_BUNDLE_LOCKS[lock_key] = operation

    lock = filelock.FileLock(str(lock_path), timeout=0)
    try:
        if lock_path.is_symlink():
            raise click.ClickException(
                f"Refusing to use symlinked bundle lock file: {lock_path}"
            )
        try:
            lock.acquire(timeout=0)
        except filelock.Timeout as exc:
            raise _lock_contention_error(resolved_dir, lock_path) from exc
    except BaseException:
        with _ACTIVE_BUNDLE_LOCKS_GUARD:
            _ACTIVE_BUNDLE_LOCKS.pop(lock_key, None)
        raise

    depths[lock_key] = 1
    try:
        yield
    finally:
        remaining = depths.get(lock_key, 1) - 1
        if remaining <= 0:
            depths.pop(lock_key, None)
            try:
                _release_bundle_file_lock(lock)
            finally:
                with _ACTIVE_BUNDLE_LOCKS_GUARD:
                    _ACTIVE_BUNDLE_LOCKS.pop(lock_key, None)
        else:
            depths[lock_key] = remaining


def _validate_grade_source_state(
    resolved_bundle: Path,
    source_bundle: Any,
    *,
    index_file: str,
    allow_running: bool,
) -> tuple[Any, str]:
    """Read `run.json`, validate RUNNING/STOPPED state, and return `(run, effective_state)`."""
    source_run = source_bundle.run()
    source_state = str(source_run.state or "").upper()
    effective_state = source_state
    if source_state == "RUNNING" and not allow_running:
        # Lazy import: the eval readers are heavy and only a RUNNING bundle needs them.
        from google.agents.cli.eval._bundles import load_local_run_bundle

        loaded = load_local_run_bundle(resolved_bundle)
        if loaded is not None:
            effective_state = str(loaded.run.get("state") or "").upper()
    if effective_state == "RUNNING" and not allow_running:
        raise click.UsageError(
            f"Run Bundle {source_run.run_id!r} is still RUNNING; wait for it to finish before grading."
        )
    # Inference writes the index only when it finishes, so a run stopped mid-inference has nothing to grade.
    if effective_state == "STOPPED" and not (resolved_bundle / index_file).is_file():
        raise click.UsageError(
            f"Run Bundle {source_run.run_id!r} stopped before inference finished and has no "
            f"trajectories to grade. Run `agents-cli eval run --retry-errors {source_run.run_id}` "
            "to finish it."
        )
    return source_run, effective_state


def grade_bundle(
    bundle_dir: Path,
    *,
    metrics: Mapping[str, Mapping[str, Any] | None] | Sequence[str] | None = None,
    multi_trial_config: Mapping[str, Any] | None = None,
    custom_metrics: Mapping[str, Mapping[str, Any]] | None = None,
    config_path: Path | None = None,
    output_run: Path | None = None,
    fail_under: float | Mapping[str, float] | None = None,
    project: str | None = None,
    region: str | None = None,
    qps: float = DEFAULT_QPS,
    judge_client: Any | None = None,
    hosted_client: Any | None = None,
    progress_console: Console | None = None,
    concurrency: int | None = None,
    hosted_timeout_seconds: float | None = None,
    allow_running: bool = False,
) -> GradeOutcome:
    """Grade an RFC-1226 Run Bundle in place or into a self-contained copy."""
    bundle_io, grading, records, registry_lib, _ = _import_scorer()

    resolved_bundle = bundle_dir.resolve()
    if not (resolved_bundle / RUN_FILE).is_file():
        raise click.UsageError(
            f"Not a Run Bundle (missing {RUN_FILE}): {resolved_bundle}"
        )

    resolved_custom = (
        custom_metrics
        if custom_metrics is not None
        else load_bundle_custom_metrics(config_path)
    )
    if metrics is not None:
        requested_names: list[str] | None = (
            [str(k) for k in metrics]
            if isinstance(metrics, Mapping)
            else [str(name) for name in metrics]
        )
    else:
        requested_names = [str(k) for k in grading.DEFAULT_METRICS]

    cli_registry = build_cli_metric_registry(
        custom_metrics=resolved_custom or None,
        config_path=config_path,
        requested_metrics=requested_names,
    )
    normalized_metrics = _normalize_metrics_arg(
        metrics,
        registry=cli_registry,
    )
    if isinstance(fail_under, Mapping) and fail_under:
        normalized_metrics = _reconcile_fail_under_with_metrics(
            normalized_metrics,
            grading.DEFAULT_METRICS,
            cast(Mapping[str, float], fail_under),
            cli_registry,
        )
    normalized_metrics = _apply_default_judge_model(
        normalized_metrics,
        registry=cli_registry,
        registry_lib=registry_lib,
        default_model=_resolve_default_judge_model(),
    )
    try:
        planned = grading.plan_metrics(
            normalized_metrics
            if normalized_metrics is not None
            else grading.DEFAULT_METRICS,
            cli_registry,
        )
    except (KeyError, pydantic.ValidationError, ValueError) as exc:
        raise click.UsageError(f"Invalid metric configuration: {exc}") from exc

    needs_local_judge = any(
        m.uses_judge and m.client_kind == registry_lib.CLIENT_JUDGE for m in planned
    )
    needs_hosted = any(
        m.uses_judge and m.client_kind == registry_lib.CLIENT_HOSTED for m in planned
    )

    resolved_judge = judge_client
    if needs_local_judge and resolved_judge is None:
        resolved_judge = _default_judge_client(qps)

    resolved_hosted = hosted_client
    if needs_hosted and resolved_hosted is None:
        hosted_names = [
            m.name
            for m in planned
            if m.uses_judge and m.client_kind == registry_lib.CLIENT_HOSTED
        ]
        resolved_project = require_gcp_project_for_hosted_metrics(
            hosted_names, project=project
        )
        resolved_region = resolve_eval_region(region)
        call_timeout = (
            hosted_timeout_seconds
            if hosted_timeout_seconds is not None
            else DEFAULT_HOSTED_CALL_TIMEOUT_SECONDS
        )
        resolved_hosted = _VertexHostedClient(
            project=resolved_project,
            location=resolved_region,
            qps=qps,
            call_timeout_seconds=call_timeout,
            parallel_metrics=len(hosted_names),
        )

    source_bundle = bundle_io.Bundle(resolved_bundle)
    source_run, effective_state = _validate_grade_source_state(
        resolved_bundle,
        source_bundle,
        index_file=bundle_io.INDEX_FILE,
        allow_running=allow_running,
    )
    preliminary_in_place = output_run is None and grading.can_grade_in_place(
        source_bundle
    )
    out_parent: Path | None = None
    out_run_id: str | None = None
    if output_run is not None:
        raw_out = str(output_run)
        is_bare_run_id = (
            bool(raw_out)
            and raw_out not in (".", "..")
            and "/" not in raw_out
            and "\\" not in raw_out
            and not raw_out.startswith("~")
        )
        target_out = resolved_bundle.parent / raw_out if is_bare_run_id else output_run
        if target_out.is_symlink():
            raise click.UsageError(f"--output-run must not be a symlink: {output_run}")
        resolved_out = target_out.resolve()
        if resolved_out == resolved_bundle:
            raise click.UsageError(
                "--output-run must point to a different directory than the input bundle."
            )
        if resolved_out.exists() and (
            not resolved_out.is_dir() or any(resolved_out.iterdir())
        ):
            raise click.UsageError(
                f"--output-run target already exists and is not empty: {resolved_out}. "
                "Choose a new path or run ID."
            )
        out_parent = resolved_out.parent
        out_run_id = resolved_out.name

    effective_concurrency = _grading_concurrency(
        concurrency=concurrency,
        has_judges=any(m.uses_judge for m in planned),
        clients_injected=judge_client is not None or hosted_client is not None,
        qps=qps,
    )
    printer = (
        _make_progress_printer(progress_console) if progress_console is not None else None
    )
    engine = records.Engine(name="agents-cli", version=_cli_version())

    lock_cm: contextlib.AbstractContextManager[None] = (
        bundle_write_lock(resolved_bundle, operation="eval grade")
        if preliminary_in_place
        else contextlib.nullcontext()
    )
    with lock_cm:
        if preliminary_in_place:
            source_run, effective_state = _validate_grade_source_state(
                resolved_bundle,
                source_bundle,
                index_file=bundle_io.INDEX_FILE,
                allow_running=allow_running,
            )
            in_place = grading.can_grade_in_place(source_bundle)
        else:
            in_place = False

        resolved_mtc = multi_trial_config
        if resolved_mtc is not None:
            recorded_trials = (
                source_run.inference.trials_per_case
                if source_run.inference is not None
                else None
            )
            if recorded_trials is not None:
                resolved_mtc = _config.with_effective_trials(
                    resolved_mtc, trials=recorded_trials
                )

        is_running_in_place = in_place and effective_state == "RUNNING"
        hb_stop = threading.Event()
        hb_thread: threading.Thread | None = None

        def _stop_heartbeat() -> None:
            hb_stop.set()
            if hb_thread is not None and hb_thread is not threading.current_thread():
                hb_thread.join(timeout=5.0)

        if is_running_in_place:
            from google.agents.cli.eval import _bundle_writer

            def _hb_loop() -> None:
                while not hb_stop.wait(_bundle_writer.RUNNING_HEARTBEAT_SECONDS):
                    if not _bundle_writer.touch_running_heartbeat(resolved_bundle):
                        return

            hb_thread = threading.Thread(
                target=_hb_loop, name="eval-grade-heartbeat", daemon=True
            )
            hb_thread.start()

            def _on_progress(progress: Any) -> None:
                if printer is not None:
                    printer(progress)
                if (
                    progress.event == "metric_done"
                    and progress.completed < progress.total
                ):
                    _bundle_writer.touch_running_heartbeat(resolved_bundle)

            on_progress: Callable[[Any], None] | None = _on_progress
        else:
            on_progress = printer

        try:
            result = grading.grade_run(
                resolved_bundle,
                metrics=normalized_metrics,
                output_dir=out_parent,
                in_place=in_place,
                copy_trajectories=True,
                run_id=out_run_id,
                samples=resolved_mtc,
                fail_under=fail_under,
                registry=cli_registry,
                engine=engine,
                judge_client=resolved_judge,
                hosted_client=resolved_hosted,
                concurrency=effective_concurrency,
                on_progress=on_progress,
                on_grading_complete=_stop_heartbeat if is_running_in_place else None,
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        finally:
            _stop_heartbeat()

    return _build_grade_outcome(
        run_dir=result.run_dir,
        run=result.run,
        multirun_summary=result.multirun_summary,
        verdict=result.verdict,
        fail_under=fail_under,
    )


def _build_grade_outcome(
    *,
    run_dir: Path,
    run: Any,
    multirun_summary: dict[str, Any] | None,
    verdict: Any | None = None,
    fail_under: float | Mapping[str, float] | None = None,
) -> GradeOutcome:
    """Build the unified `GradeOutcome` from a graded Run Bundle and its `BundleVerdict`."""
    bundle_io, _, _, _, verdicts_mod = _import_scorer()

    counts = run.counts
    crashed_trials = (counts.agent_errors or 0) if counts is not None else 0
    judge_errors = (counts.judge_errors or 0) if counts is not None else 0
    run_state = str(run.state).upper() if getattr(run, "state", None) else None
    counts_map = counts.model_dump() if counts is not None else {}
    all_crashed = verdicts_mod.is_all_crashed_run(
        {"state": run_state, "counts": counts_map}
    )
    summary = multirun_summary or {}
    summary_metrics = tuple(summary.get("metrics") or ())

    decision = verdict
    if decision is None:
        bundle = bundle_io.Bundle(run_dir)
        run_grading = run.grading
        assert run_grading is not None
        decision = verdicts_mod.bundle_verdict(
            bundle.index(),
            bundle.annotations(),
            run_grading,
            judge_errors=judge_errors,
            summary_metrics=summary_metrics,
            fail_under=fail_under,
        )

    return GradeOutcome(
        run_id=run.run_id,
        bundle_dir=run_dir.resolve(),
        revision=run.revision or 1,
        status=decision.status,
        exit_code=_verdict_exit_code(
            decision.status, all_crashed=all_crashed, judge_errors=judge_errors
        ),
        total_cases=decision.total_cases,
        passed_cases=decision.passed_cases,
        failed_cases=decision.failed_cases,
        not_evaluated_cases=decision.not_evaluated_cases,
        crashed_trials=crashed_trials,
        judge_errors=judge_errors,
        metrics=summary_metrics,
        reasons=decision.reasons,
        multirun_summary=multirun_summary,
        run_state=run_state,
        all_crashed=all_crashed,
    )


def _build_retry_registry(
    resolved_bundle: Path,
    *,
    metrics: Mapping[str, Mapping[str, Any] | None] | Sequence[str] | None = None,
    custom_metrics: Mapping[str, Mapping[str, Any]] | None = None,
    config_path: Path | None = None,
) -> Any:
    """Build the CLI metric registry for retry planning or execution."""
    bundle_io, grading, _, _, _ = _import_scorer()
    resolved_custom = (
        custom_metrics
        if custom_metrics is not None
        else load_bundle_custom_metrics(config_path)
    )
    requested_names: list[str] | None = None
    if metrics is not None:
        requested_names = (
            [str(k) for k in metrics]
            if isinstance(metrics, Mapping)
            else [str(name) for name in metrics]
        )
    else:
        existing_run = bundle_io.Bundle(resolved_bundle).run()
        if existing_run.grading is not None and existing_run.grading.metrics:
            requested_names = [m.name for m in existing_run.grading.metrics]
        else:
            requested_names = [str(k) for k in grading.DEFAULT_METRICS]
    return build_cli_metric_registry(
        custom_metrics=resolved_custom or None,
        config_path=config_path,
        requested_metrics=requested_names,
    )


def plan_retry_bundle_grading(
    bundle_dir: Path,
    *,
    metrics: Mapping[str, Mapping[str, Any] | None] | Sequence[str] | None = None,
    custom_metrics: Mapping[str, Mapping[str, Any]] | None = None,
    config_path: Path | None = None,
    fail_under: float | Mapping[str, float] | None = None,
    retried_trajectory_ids: Sequence[str] = (),
) -> Any:
    """Inspect a Run Bundle to determine which score slots need grading on retry."""
    _, grading, _, _, _ = _import_scorer()
    resolved_bundle = bundle_dir.resolve()
    if not (resolved_bundle / RUN_FILE).is_file():
        raise click.UsageError(
            f"Not a Run Bundle (missing {RUN_FILE}): {resolved_bundle}"
        )
    cli_registry = _build_retry_registry(
        resolved_bundle,
        metrics=metrics,
        custom_metrics=custom_metrics,
        config_path=config_path,
    )
    normalized_metrics = _normalize_metrics_arg(
        metrics,
        registry=cli_registry,
    )
    try:
        return grading.plan_retry_grading(
            resolved_bundle,
            metrics=normalized_metrics,
            registry=cli_registry,
            retried_trajectory_ids=retried_trajectory_ids,
        )
    except (KeyError, pydantic.ValidationError, ValueError) as exc:
        raise click.UsageError(f"Invalid metric configuration: {exc}") from exc


def summarize_existing_bundle_outcome(
    bundle_dir: Path,
    *,
    fail_under: float | Mapping[str, float] | None = None,
) -> GradeOutcome:
    """Compute a `GradeOutcome` for an existing graded bundle without modifying disk."""
    bundle_io, _, _, _, verdicts = _import_scorer()
    resolved_bundle = bundle_dir.resolve()
    bundle = bundle_io.Bundle(resolved_bundle)
    run = bundle.run()
    summary = bundle.multirun_summary()
    if summary is None and run.grading is not None:
        summary = verdicts.build_multirun_summary(
            run, bundle.index(), bundle.annotations(), run.grading
        )
    return _build_grade_outcome(
        run_dir=resolved_bundle,
        run=run,
        multirun_summary=summary,
        fail_under=fail_under,
    )


def retry_grade_bundle(
    bundle_dir: Path,
    *,
    metrics: Mapping[str, Mapping[str, Any] | None] | Sequence[str] | None = None,
    multi_trial_config: Mapping[str, Any] | None = None,
    custom_metrics: Mapping[str, Mapping[str, Any]] | None = None,
    config_path: Path | None = None,
    fail_under: float | Mapping[str, float] | None = None,
    project: str | None = None,
    region: str | None = None,
    qps: float = DEFAULT_QPS,
    judge_client: Any | None = None,
    hosted_client: Any | None = None,
    hosted_timeout_seconds: float | None = None,
    retried_trajectory_ids: Sequence[str] = (),
    target_revision: int | None = None,
    target_n_retries: int | None = None,
) -> GradeOutcome:
    """Retry missing, `JUDGE_ERROR`, or `AGENT_ERROR` score slots in place."""
    bundle_io, grading, _, registry_lib, _ = _import_scorer()

    resolved_bundle = bundle_dir.resolve()
    if not (resolved_bundle / RUN_FILE).is_file():
        raise click.UsageError(
            f"Not a Run Bundle (missing {RUN_FILE}): {resolved_bundle}"
        )

    with bundle_write_lock(resolved_bundle, operation="eval run --retry-errors"):
        cli_registry = _build_retry_registry(
            resolved_bundle,
            metrics=metrics,
            custom_metrics=custom_metrics,
            config_path=config_path,
        )
        normalized_metrics = _normalize_metrics_arg(
            metrics,
            registry=cli_registry,
        )
        if (
            isinstance(fail_under, Mapping)
            and fail_under
            and normalized_metrics is not None
        ):
            normalized_metrics = _reconcile_fail_under_with_metrics(
                normalized_metrics,
                grading.DEFAULT_METRICS,
                cast(Mapping[str, float], fail_under),
                cli_registry,
            )
        normalized_metrics = _apply_default_judge_model(
            normalized_metrics,
            registry=cli_registry,
            registry_lib=registry_lib,
            default_model=_resolve_default_judge_model(),
        )
        try:
            plan = grading.plan_retry_grading(
                resolved_bundle,
                metrics=normalized_metrics,
                registry=cli_registry,
                retried_trajectory_ids=retried_trajectory_ids,
            )
        except (KeyError, pydantic.ValidationError, ValueError) as exc:
            raise click.UsageError(f"Invalid metric configuration: {exc}") from exc

        resolved_judge = judge_client
        if plan.needs_local_judge and resolved_judge is None:
            resolved_judge = _default_judge_client(qps)

        resolved_hosted = hosted_client
        if plan.needs_hosted and resolved_hosted is None:
            hosted_names = list(
                dict.fromkeys(
                    m.name
                    for ms in plan.slots_to_grade.values()
                    for m in ms
                    if m.uses_judge and m.client_kind == registry_lib.CLIENT_HOSTED
                )
            )
            resolved_project = require_gcp_project_for_hosted_metrics(
                hosted_names, project=project
            )
            resolved_region = resolve_eval_region(region)
            call_timeout = (
                hosted_timeout_seconds
                if hosted_timeout_seconds is not None
                else DEFAULT_HOSTED_CALL_TIMEOUT_SECONDS
            )
            resolved_hosted = _VertexHostedClient(
                project=resolved_project,
                location=resolved_region,
                qps=qps,
                call_timeout_seconds=call_timeout,
                parallel_metrics=len(hosted_names),
            )

        resolved_mtc = multi_trial_config
        if resolved_mtc is not None:
            existing_run = bundle_io.Bundle(resolved_bundle).run()
            recorded_trials = (
                existing_run.inference.trials_per_case
                if existing_run.inference is not None
                else None
            )
            if recorded_trials is not None:
                resolved_mtc = _config.with_effective_trials(
                    resolved_mtc, trials=recorded_trials
                )

        try:
            result = grading.retry_grade_run(
                resolved_bundle,
                metrics=normalized_metrics,
                samples=resolved_mtc,
                fail_under=fail_under,
                registry=cli_registry,
                judge_client=resolved_judge,
                hosted_client=resolved_hosted,
                retried_trajectory_ids=retried_trajectory_ids,
                target_revision=target_revision,
                target_n_retries=target_n_retries,
                concurrency=_grading_concurrency(
                    concurrency=None,
                    has_judges=any(
                        m.uses_judge for ms in plan.slots_to_grade.values() for m in ms
                    ),
                    clients_injected=judge_client is not None
                    or hosted_client is not None,
                    qps=qps,
                ),
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc

    return _build_grade_outcome(
        run_dir=result.run_dir,
        run=result.run,
        multirun_summary=result.multirun_summary,
        verdict=result.verdict,
        fail_under=fail_under,
    )


def print_grade_outcome(outcome: GradeOutcome, console: Console) -> None:
    """Render an LLM-friendly summary plus the single `RESULT:` verdict line."""
    console.print("\n[bold]Evaluation Summary[/bold]")
    if not outcome.metrics:
        console.print("  (no metrics graded)")
    for metric in outcome.metrics:
        name = str(metric.get("key", "unknown"))
        parts: list[str] = []
        if metric.get("mean") is not None:
            parts.append(f"mean={metric['mean']:.4f}")
        if metric.get("pass_rate") is not None:
            parts.append(f"pass_rate={metric['pass_rate']:.4f}")
        if metric.get("trials") is not None:
            parts.append(f"trials={metric['trials']}")
        detail = ", ".join(parts) if parts else "n/a"
        console.print(f"  {name}: {detail}", markup=False)
    console.print("")
    console.print(outcome.verdict_line, markup=False)


_DETAIL_LABEL_COL = 26
_DETAIL_VALUE_WIDTH = 80


def _format_content_text(content: Mapping[str, Any] | None) -> str | None:
    if not isinstance(content, Mapping):
        return None
    parts = content.get("parts")
    if not isinstance(parts, list):
        return None
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping) or part.get("thought") is True:
            continue
        text = part.get("text")
        if isinstance(text, str) and text.strip():
            chunks.append(text.strip())
    return "\n".join(chunks) if chunks else None


def _format_tool_calls(tool_calls: Sequence[Any]) -> str | None:
    if not tool_calls:
        return None
    lines: list[str] = []
    for call in tool_calls:
        name = getattr(call, "name", None) or "<unnamed>"
        args = getattr(call, "args", None)
        if args is None:
            lines.append(f"{name}()")
        else:
            args_str = json.dumps(args, ensure_ascii=False, sort_keys=True)
            lines.append(f"{name}({args_str})")
    return "\n".join(lines)


def _print_detail_field(console: Console, label: str, value: str) -> None:
    import textwrap

    wrapped_lines: list[str] = []
    for raw_line in value.splitlines() or ["(none)"]:
        wrapped = textwrap.wrap(raw_line, _DETAIL_VALUE_WIDTH) or [""]
        wrapped_lines.extend(wrapped)
    prefix = f"  {label}: ".ljust(_DETAIL_LABEL_COL)
    console.print(f"{prefix}{wrapped_lines[0]}", markup=False)
    indent = " " * len(prefix)
    for extra_line in wrapped_lines[1:]:
        console.print(f"{indent}{extra_line}", markup=False)


def _metric_name_from_key(key: str) -> str:
    return key.removeprefix("metric/")


def _annotation_display_status(ann: Any, records: Any) -> str:
    """Format a metric annotation's outcome without conflating `data.status == 'OK'` with PASS."""
    raw_status = ann.status
    if raw_status in (records.STATUS_JUDGE_ERROR, records.STATUS_NOT_APPLICABLE):
        return str(raw_status)
    if ann.verdict == records.VERDICT_POSITIVE:
        return "PASS"
    if ann.verdict == records.VERDICT_NEGATIVE:
        return "FAIL"
    if ann.verdict:
        return str(ann.verdict)
    if raw_status and raw_status != records.STATUS_OK:
        return str(raw_status)
    return "FINISHED"


def print_detailed_grade_outcome(bundle_dir: Path, console: Console) -> None:
    """Print per-case, per-metric, and per-turn details from a Run Bundle."""
    bundle_io, _, records, _, _ = _import_scorer()
    from google.agent_eval import turns as turns_lib

    bundle = bundle_io.Bundle(bundle_dir)
    run = bundle.run()
    entries = bundle.index()
    if not entries:
        return

    test_case_file = bundle.test_cases()
    cases_by_id = {tc.eval_case_id: tc for tc in test_case_file.test_cases}
    case_order = {
        tc.eval_case_id: idx for idx, tc in enumerate(test_case_file.test_cases)
    }
    thresholds_by_metric: dict[str, float | None] = {
        m.name: m.threshold for m in (run.grading.metrics if run.grading else ())
    }
    annotations_by_traj: dict[str, list[Any]] = {}
    for ann in bundle.annotations():
        annotations_by_traj.setdefault(ann.trajectory_id, []).append(ann)

    ordered_entries = sorted(
        entries,
        key=lambda e: (
            case_order.get(e.case_id, len(case_order)),
            e.case_id,
            e.trial_index,
        ),
    )
    trials_per_case = (
        (run.inference.trials_per_case or run.inference.samples)
        if run.inference is not None
        else None
    )
    dataset_label = (
        (run.dataset.id or run.dataset.name) if run.dataset is not None else None
    ) or run.run_id

    console.print("\n[bold]Detailed Evaluation Results[/bold]")
    for entry in ordered_entries:
        traj_anns = [
            a
            for a in annotations_by_traj.get(entry.trajectory_id, ())
            if a.step_number is None and a.key.startswith("metric/")
        ]
        # Precedence matches google-agent-eval verdicts: error/FAIL > JUDGE_ERROR > PASS > FINISHED.
        if entry.status != records.INDEX_OK:
            trial_status = entry.status
        elif any(a.verdict == records.VERDICT_NEGATIVE for a in traj_anns):
            trial_status = "FAIL"
        elif any(a.status == records.STATUS_JUDGE_ERROR for a in traj_anns):
            trial_status = records.STATUS_JUDGE_ERROR
        elif any(a.verdict == records.VERDICT_POSITIVE for a in traj_anns):
            trial_status = "PASS"
        else:
            trial_status = "FINISHED"

        trial_suffix = (
            f" (trial {entry.trial_index + 1}/{trials_per_case})"
            if trials_per_case and trials_per_case > 1
            else ""
        )
        console.print("=" * 68, markup=False)
        console.print(f"Eval Set: {dataset_label}", markup=False)
        console.print(
            f"Case:     {entry.case_id}{trial_suffix}  [{trial_status}]", markup=False
        )

        if entry.status != records.INDEX_OK:
            _print_detail_field(
                console,
                "error",
                entry.error or f"Trial ended with status {entry.status}.",
            )

        if traj_anns:
            console.print("-" * 68, markup=False)
            for ann in traj_anns:
                metric_name = _metric_name_from_key(ann.key)
                score_str = f"{ann.score:.4f}" if ann.score is not None else "n/a"
                data = ann.data if isinstance(ann.data, Mapping) else {}
                status_str = _annotation_display_status(ann, records)
                threshold = thresholds_by_metric.get(metric_name)
                thresh_part = (
                    f", threshold={threshold:.4f}" if threshold is not None else ""
                )
                console.print(
                    f"  Metric: {metric_name}  score={score_str}  status={status_str}{thresh_part}",
                    markup=False,
                )
                if ann.comment:
                    _print_detail_field(console, "rationale", ann.comment)
                rubrics = data.get("rubric_scores")
                if isinstance(rubrics, list):
                    for rubric in rubrics:
                        if not isinstance(rubric, Mapping):
                            continue
                        r_label = str(
                            rubric.get("rubric") or rubric.get("rubric_id") or "rubric"
                        )
                        r_score = rubric.get("score")
                        r_reason = (
                            rubric.get("rationale") or rubric.get("reasoning") or ""
                        )
                        r_val = f"score={r_score}" + (
                            f" ({r_reason})" if r_reason else ""
                        )
                        _print_detail_field(console, f"rubric[{r_label}]", r_val)

        if entry.path is None:
            continue
        try:
            trajectory = bundle.trajectory(entry, verify=False)
        except Exception as exc:
            _print_detail_field(console, "trajectory_error", str(exc))
            continue
        if trajectory is None:
            continue

        actual_turns = turns_lib.trajectory_turns(trajectory)
        if not actual_turns:
            continue
        test_case = cases_by_id.get(entry.case_id)
        ref_turns = test_case.reference_turns() if test_case is not None else None

        console.print("-" * 68, markup=False)
        console.print("Invocation Details:", markup=False)
        for idx, turn in enumerate(actual_turns):
            console.print(f"\nTurn {idx + 1} of {len(actual_turns)}", markup=False)
            ref = ref_turns[idx] if ref_turns and idx < len(ref_turns) else None
            if turn.user_text:
                _print_detail_field(console, "prompt", turn.user_text)
            if ref is not None:
                expected_resp = _format_content_text(ref.response)
                if expected_resp is not None:
                    _print_detail_field(console, "expected_response", expected_resp)
            actual_resp = turn.final_response_text
            if actual_resp:
                _print_detail_field(console, "actual_response", actual_resp)
            if ref is not None and ref.tool_calls is not None:
                expected_tools = _format_tool_calls(ref.tool_calls) or "(none)"
                _print_detail_field(console, "expected_tool_calls", expected_tools)
            actual_tools = _format_tool_calls(turn.tool_calls)
            if actual_tools is not None:
                _print_detail_field(console, "actual_tool_calls", actual_tools)
    console.print("", markup=False)
