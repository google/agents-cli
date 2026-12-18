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

"""ATIF 2.0 (Harbor RFC 0004, draft): the model, and the upgrade from what the fold writes.

Everything the repo knows about the 2.0 shape is in this file, so a change of the RFC is one
edit here. Pinned to ATIF 2.0 (harbor-framework/harbor PR 4134, commit d618a64). The
RFC has no JSON Schema, so the models below are read
from its TypeScript interfaces (sections III to VIII) and are the validator.

`to_atif2` takes the 1.8 document the fold writes (`_agent_events_atif`, after
`validate_and_normalize_atif`) and returns a `Trajectory`, or a `TrajectoryBundle` when the
hub holds the AgentTool children too. Its `extra` keys are this repo's, so they go under
`extensions["com.google.adk"]`, not Harbor's `com.harborframework.v1` (which only records the
version it came from). `_atif.validate_and_normalize_atif` also feeds it a 1.x document from
GCS or an extension (best effort: it maps the 1.x fields, and renames the extension to
`com.google.agents-cli.extra` because that `extra` is not ADK's). `parse_atif_version` is the
one place that reads an `ATIF-vX.Y` string.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

ATIF2_SCHEMA_VERSION = "ATIF-v2.0"
ADK_EXTENSION = "com.google.adk"
V1_EXTENSION = "com.harborframework.v1"

# `step.extra.stop_reason` of the 1.8 fold (atif-scan's codes) -> RFC 0004 `Step.stop_reason`.
_STOP_REASONS = {
    "end_turn": "completed",
    "tool_use": "tools",
    "max_tokens": "max_tokens",
    "safety": "refused",
    "error": "errored",
}
_EXT_KEY = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?|https?://\S+"
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _timestamp(value: str) -> str:
    try:
        datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(f"not an RFC 3339 timestamp: {value!r}") from e
    return value


class _Ext(_Model):
    """A container with `extensions`: each key a reverse-DNS name or a URL (RFC 0004 7.3)."""

    extensions: dict[str, dict[str, Any]] | None = None

    @field_validator("extensions")
    @classmethod
    def _keys(cls, value: dict[str, dict[str, Any]] | None):
        for key in value or {}:
            if not _EXT_KEY.fullmatch(key):
                raise ValueError(
                    f"extension key {key!r} is not a reverse-DNS name or a URL"
                )
        return value


class _Timed(_Ext):
    start_time: str | None = None
    end_time: str | None = None

    @field_validator("start_time", "end_time")
    @classmethod
    def _times(cls, value: str | None):
        return value if value is None else _timestamp(value)


class TruncationInfo(_Model):
    original_bytes: int | None = None
    strategy: Literal["head", "tail", "head_tail"] | None = None
    blob: dict[str, Any] | None = None


class MediaSource(_Model):
    media_type: str
    digest: str | None = None
    uri: str | None = None
    size_bytes: int | None = None
    filename: str | None = None
    duration_sec: float | None = None


class ReasoningContent(_Model):
    text: str | None = None
    summarized: bool | None = None
    signature: str | None = None


class ContentPart(_Ext):
    """One of text, reasoning, data, media (`source`) or an action marker (`action_id`)."""

    # Optional in the RFC (ATIF-E infers it from the payload); consolidated documents set it.
    type: (
        Literal[
            "text", "reasoning", "data", "image", "audio", "video", "document", "action"
        ]
        | None
    ) = None
    text: str | None = None
    reasoning: ReasoningContent | None = None
    data: dict[str, Any] | None = None
    source: MediaSource | None = None
    action_id: str | None = None
    truncated_fields: dict[str, TruncationInfo] | None = None

    @model_validator(mode="after")
    def _one_payload(self) -> ContentPart:
        payload = {
            "text": self.text,
            "reasoning": self.reasoning,
            "data": self.data,
            "source": self.source,
            "action_id": self.action_id,
        }
        given = [k for k, v in payload.items() if v is not None]
        want = (
            "source"
            if self.type in ("image", "audio", "video", "document")
            else self.type
            if self.type not in (None, "action")
            else "action_id"
            if self.type == "action"
            else given[0]
            if len(given) == 1
            else None
        )
        if given != [want]:
            raise ValueError(
                f"a {self.type} part holds {want} and nothing else, got {given}"
            )
        return self


class GranularTokenUsage(_Model):
    model_name: str | None = None
    modality: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    cost_usd: float | None = None


class ErrorInfo(_Ext):
    """Structured error payload (Harbor RFC 0004)."""

    code: str | None = None
    message: str | None = None


class StepMetrics(_Ext):
    input_tokens: int | None = Field(None, ge=0)
    output_tokens: int | None = Field(None, ge=0)
    cache_read_tokens: int | None = Field(None, ge=0)
    cache_write_tokens: int | None = Field(None, ge=0)
    reasoning_tokens: int | None = Field(None, ge=0)
    cost_usd: float | None = Field(None, ge=0)
    cost_source: str | None = None
    retry_count: int | None = None
    time_to_first_token_ms: float | None = None
    streaming_duration_ms: float | None = None
    duration_ms: float | None = Field(None, ge=0)
    response_id: str | None = None
    prompt_token_ids: list[int] | None = None
    completion_token_ids: list[int] | None = None
    logprobs: list[float] | None = None
    granular: list[GranularTokenUsage] | None = None

    @model_validator(mode="after")
    def _inclusive(self) -> StepMetrics:
        """The inclusive token invariant (RFC 0004 section 7.2)."""
        cached = (self.cache_read_tokens or 0) + (self.cache_write_tokens or 0)
        if self.input_tokens is not None and self.input_tokens < cached:
            raise ValueError("input_tokens is less than its cache tokens")
        if self.output_tokens is not None and self.output_tokens < (
            self.reasoning_tokens or 0
        ):
            raise ValueError("output_tokens is less than reasoning_tokens")
        return self


class FinalMetrics(_Ext):
    total_input_tokens: int | None = Field(None, ge=0)
    total_output_tokens: int | None = Field(None, ge=0)
    total_cache_read_tokens: int | None = Field(None, ge=0)
    total_cache_write_tokens: int | None = Field(None, ge=0)
    total_reasoning_tokens: int | None = Field(None, ge=0)
    total_cost_usd: float | None = Field(None, ge=0)
    cost_source: str | None = None
    total_steps: int | None = Field(None, ge=0)
    total_llm_calls: int | None = Field(None, ge=0)
    total_duration_ms: float | None = Field(None, ge=0)
    granular: list[GranularTokenUsage] | None = None


class ModelMetadata(_Ext):
    name: str | None = None
    provider: str | None = None
    version: str | None = None
    reasoning_effort: str | None = None
    reasoning_budget: float | None = None
    context_window_tokens: int | None = None
    supported_modalities: list[str] | None = None
    parameters: dict[str, Any] | None = None
    identifier: str | None = None


class AgentMetadata(_Ext):
    name: str = Field(min_length=1)
    version: str | None = None
    role: str | None = None
    identifier: str | None = None
    model: ModelMetadata | None = None
    system_instructions: str | None = None
    skills: list[dict[str, Any]] | None = None
    mcp_servers: list[dict[str, Any]] | None = None
    subagents: list[dict[str, Any]] | None = None
    tools: list[dict[str, Any]] | None = None
    truncated_fields: dict[str, TruncationInfo] | None = None


class ApprovalInfo(_Ext):
    decision: Literal["approved", "rejected", "timeout"]
    authority: Literal["user", "agent", "policy"]
    reason: str | None = None
    reviewer: str | None = None
    decision_time: str | None = None


class Action(_Timed):
    action_id: str = Field(min_length=1)
    event_ids: list[str] | None = None
    type: str | None = None
    parent_action_id: str | None = None
    executor: str | None = None
    environment_name: str | None = None
    task_id: str | None = None
    task_detached: bool | None = None
    errored: bool | None = None
    error: str | ErrorInfo | None = None
    name: str | None = None
    uri: str | None = None
    arguments: dict[str, Any] | None = None
    approval: ApprovalInfo | None = None
    output: list[ContentPart] | None = None
    canonical: dict[str, Any] | None = None
    model: ModelMetadata | None = None
    metrics: StepMetrics | None = None
    truncated_fields: dict[str, TruncationInfo] | None = None


class CompactionInfo(_Ext):
    trigger: str | None = None
    boundary: str | None = None
    event_id_start: str | None = None
    event_id_end: str | None = None
    step_id_start: int | None = None
    step_id_end: int | None = None
    summary: str | None = None
    tokens_before: int | None = None
    tokens_after: int | None = None
    compaction_trajectory_id: str | None = None


class Step(_Timed):
    step_id: int | None = Field(None, ge=1)
    event_ids: list[str] | None = None
    original_trajectory_id: str | None = None
    original_trajectory_reason: str | None = None
    source: Literal["system", "user", "agent"]
    agent_name: str | None = None
    model: ModelMetadata | None = None
    compaction: CompactionInfo | None = None
    content: list[ContentPart] | None = None
    actions: list[Action] | None = None
    citations: list[dict[str, Any]] | None = None
    error: str | ErrorInfo | None = None
    stop_reason: str | None = None
    metrics: StepMetrics | None = None
    truncated_fields: dict[str, TruncationInfo] | None = None

    @model_validator(mode="after")
    def _markers_name_actions(self) -> Step:
        """Every `{action_id}` marker names an action of the step, and ids are unique."""
        ids = [a.action_id for a in self.actions or []]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate action_id in a step")
        for part in self.content or []:
            if part.action_id is not None and part.action_id not in ids:
                raise ValueError(f"action marker {part.action_id!r} has no action")
        return self


class Trajectory(_Timed):
    schema_version: Literal["ATIF-v2.0"]
    schema_kind: Literal["trajectory"]
    session_id: str = Field(min_length=1)
    trajectory_id: str = Field(min_length=1)
    parent_trajectory_id: str | None = None
    parent_reason: str | None = None
    parent_event_id: str | None = None
    parent_action_id: str | None = None
    parent_step_id: int | None = None
    parent_steps_excluded: bool | None = None
    ancestor_trajectory_ids: list[str] | None = None
    child_trajectory_ids: list[str] | None = None
    trajectory_depth: int | None = None
    version: str | None = None
    title: str | None = None
    status: str | None = None
    error: str | ErrorInfo | None = None
    principal: dict[str, Any] | None = None
    agent: AgentMetadata
    environment: dict[str, Any] | None = None
    environments: list[dict[str, Any]] | None = None
    steps: list[Step]
    step_count: int | None = None
    first_step_id: int | None = Field(None, ge=1)
    final_metrics: FinalMetrics | None = None
    tags: list[str] | None = None
    notes: str | None = None
    truncated_fields: dict[str, TruncationInfo] | None = None

    @model_validator(mode="after")
    def _linear_steps(self) -> Trajectory:
        """Steps are 1..N with no gap (from `first_step_id` or `parent_step_id + 1` in Delta Mode)."""
        if self.first_step_id is not None:
            first = self.first_step_id
        elif self.parent_steps_excluded:
            first = (self.parent_step_id or 0) + 1
        else:
            first = 1
        for i, step in enumerate(self.steps):
            if step.step_id != first + i:
                raise ValueError(
                    f"steps[{i}].step_id is {step.step_id}, want {first + i}"
                )
        if self.step_count is not None and self.step_count != len(self.steps):
            raise ValueError("step_count is not len(steps)")
        ids = [a.action_id for s in self.steps for a in s.actions or []]
        if len(set(ids)) != len(ids):
            raise ValueError("action_id repeats within the trajectory")
        return self


class TrajectoryBundle(_Timed):
    schema_version: Literal["ATIF-v2.0"]
    schema_kind: Literal["bundle"]
    session_id: str = Field(min_length=1)
    trajectories: list[Trajectory] = Field(min_length=1)
    blobs: dict[str, str] | None = None
    final_metrics: FinalMetrics | None = None

    @model_validator(mode="after")
    def _lineage(self) -> TrajectoryBundle:
        """Root first, unique ids, one session, and every parent and parent action exists."""
        by_id = {t.trajectory_id: t for t in self.trajectories}
        actions = {
            t.trajectory_id: {a.action_id for s in t.steps for a in s.actions or []}
            for t in self.trajectories
        }
        if len(by_id) != len(self.trajectories):
            raise ValueError("duplicate trajectory_id in a bundle")
        if self.trajectories[0].parent_trajectory_id is not None:
            raise ValueError("the first trajectory of a bundle is the root")
        for t in self.trajectories:
            if t.session_id != self.session_id:
                raise ValueError(
                    f"{t.trajectory_id}: session_id differs from the bundle's"
                )
            if t.parent_trajectory_id is None:
                continue
            parent = by_id.get(t.parent_trajectory_id)
            if parent is None:
                raise ValueError(
                    f"{t.trajectory_id}: parent_trajectory_id is not in the bundle"
                )
            if (
                t.parent_action_id
                and t.parent_action_id not in actions[parent.trajectory_id]
            ):
                raise ValueError(
                    f"{t.trajectory_id}: parent_action_id is not in its parent"
                )
        return self


_DOCUMENT: TypeAdapter[Trajectory | TrajectoryBundle] = TypeAdapter(
    Annotated[Trajectory | TrajectoryBundle, Field(discriminator="schema_kind")]
)


def validate_atif2(doc: Mapping[str, Any]) -> Trajectory | TrajectoryBundle:
    """The parsed document, or `pydantic.ValidationError` naming the field."""
    return _DOCUMENT.validate_python(doc)


_VERSION = re.compile(r"ATIF-v(\d+)(?:\.(\d+))?")


def parse_atif_version(version: str) -> tuple[int, int] | None:
    """`(major, minor)` of `ATIF-v1.8`, or None when it is not an ATIF version (a bare `ATIF-v3` is minor 0)."""
    m = _VERSION.fullmatch(version)
    return (int(m[1]), int(m[2] or 0)) if m else None


def is_atif2(doc: Mapping[str, Any]) -> bool:
    """Any 2.x document: a newer minor is read as 2.0, best effort."""
    version = doc.get("schema_version")
    return isinstance(version, str) and (parse_atif_version(version) or (0,))[0] == 2


class Child(NamedTuple):
    """A 1.8 document of an AgentTool child, and the parent's tool call that ran it."""

    doc: Mapping[str, Any]
    parent_session_id: str
    parent_call_id: str


# --- upgrade from the fold's 1.8 document ---------------------------------------------


def _z(value: Any) -> str | None:
    """`value` as UTC RFC 3339 with a `Z`."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.UTC)
    return moment.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")


def _ms(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    delta = datetime.datetime.fromisoformat(end.replace("Z", "+00:00")) - (
        datetime.datetime.fromisoformat(start.replace("Z", "+00:00"))
    )
    return max(0.0, delta.total_seconds() * 1000)


def _text_parts(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        return [{"type": "text", "text": value}] if value else []
    parts = []
    for p in value if isinstance(value, list) else []:
        if not isinstance(p, Mapping):
            continue
        if p.get("type") in ("image", "audio") and isinstance(p.get("source"), Mapping):
            src = dict(p["source"])
            if "path" in src:  # v1.6 and v1.8 `path` is `uri` in 2.0
                src["uri"] = src.pop("path")
            parts.append({"type": p["type"], "source": src})
        elif isinstance(p.get("text"), str):
            parts.append({"type": "text", "text": p["text"]})
    return parts


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _adk_ext(
    extra: Mapping[str, Any], drop: Sequence[str] = ()
) -> dict[str, dict[str, Any]] | None:
    kept = {k: v for k, v in extra.items() if k not in drop}
    return {ADK_EXTENSION: kept} if kept else None


def _metrics(m: Mapping[str, Any]) -> dict[str, Any]:
    extra = _map(m.get("extra"))
    out: dict[str, Any] = {}
    for new, old in (
        ("input_tokens", "prompt_tokens"),
        ("output_tokens", "completion_tokens"),
        ("cache_read_tokens", "cached_tokens"),
        ("cost_usd", "cost_usd"),
    ):
        if m.get(old) is not None:
            out[new] = m[old]
    for key in ("reasoning_tokens", "cost_source"):
        if extra.get(key) is not None:
            out[key] = extra[key]
    return out


def _extra_failed(extra: Mapping[str, Any]) -> bool:
    """True when a 1.x `extra` mapping marks a step or observation as failed."""
    return bool(
        extra.get("is_error")
        or extra.get("error")
        or str(extra.get("status") or "").lower() == "failed"
    )


def _action(
    call: Mapping[str, Any], results: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    action: dict[str, Any] = {
        "action_id": call["tool_call_id"],
        "type": "tool",
        "name": call.get("function_name") or "unknown",
        "arguments": call.get("arguments") or {},
    }
    output: list[dict[str, Any]] = []
    spent: dict[str, Any] = {}
    for r in results:
        output += _text_parts(r.get("content"))
        extra = _map(r.get("extra"))
        if _extra_failed(extra):
            action["errored"] = True
        if started := _z(extra.get("started_at")):
            action["start_time"] = started
        if ended := _z(extra.get("ended_at")):
            action["end_time"] = ended
        spent.update(
            {
                k: v
                for k, v in extra.items()
                if k not in ("started_at", "ended_at", "is_error")
            }
        )
    if results:
        action["output"] = output
    if ext := _adk_ext({**(call.get("extra") or {}), **spent}):
        action["extensions"] = ext
    return action


def _step(s: Mapping[str, Any]) -> dict[str, Any]:
    extra = _map(s.get("extra"))
    when = _z(s.get("timestamp"))
    start = _z(extra.get("started_at")) or when
    end = _z(extra.get("ended_at")) or when
    out: dict[str, Any] = {"step_id": s["step_id"], "source": s["source"]}
    if start:
        out["start_time"] = start
    if end:
        out["end_time"] = end
    if s.get("model_name"):
        out["model"] = {"name": s["model_name"]}
    content = []
    if s.get("reasoning_content"):
        content.append(
            {"type": "reasoning", "reasoning": {"text": s["reasoning_content"]}}
        )
    content += _text_parts(s.get("message"))
    calls = [c for c in s.get("tool_calls") or [] if isinstance(c, Mapping)]
    results = [
        r
        for r in (s.get("observation") or {}).get("results") or []
        if isinstance(r, Mapping)
    ]
    by_call: dict[Any, list[Mapping[str, Any]]] = {}
    for r in results:
        by_call.setdefault(r.get("source_call_id"), []).append(r)
    actions = [_action(c, by_call.pop(c["tool_call_id"], [])) for c in calls]
    # A result with no call (a non-tool observation) is an internal action (RFC 0004-C row 17).
    for i, orphan in enumerate(r for rs in by_call.values() for r in rs):
        orphan_extra = _map(orphan.get("extra"))
        orphan_act: dict[str, Any] = {
            "action_id": f"{s['step_id']}-obs-{i + 1}",
            "type": "internal",
            "name": "observation",
            "output": _text_parts(orphan.get("content")),
        }
        if _extra_failed(orphan_extra):
            orphan_act["errored"] = True
        actions.append(orphan_act)
    content += [{"type": "action", "action_id": a["action_id"]} for a in actions]
    # A step ends when its last action does (RFC 0004 6.2, rule R2).
    ended = [a["end_time"] for a in actions if a.get("end_time")]
    if ended and (not end or max(ended) > end):
        out["end_time"] = max(ended)
    if content:
        out["content"] = content
    if actions:
        out["actions"] = actions
    if reason := _STOP_REASONS.get(str(extra.get("stop_reason"))):
        out["stop_reason"] = reason
    err = extra.get("error")
    if isinstance(err, str) and err:
        out["error"] = err
    elif err and not isinstance(err, bool):
        out["error"] = str(err)
    elif _extra_failed(extra):
        if out.setdefault("stop_reason", "errored") != "errored":
            out["error"] = "failed"
    if isinstance(s.get("metrics"), Mapping) and (m := _metrics(s["metrics"])):
        out["metrics"] = m
    ext = _adk_ext(extra, ("started_at", "ended_at", "stop_reason", "error"))
    if ext:
        out["extensions"] = ext
    return out


def _final_metrics(
    v1: Mapping[str, Any], steps: list[dict[str, Any]], notes: Mapping[str, Any]
) -> dict[str, Any]:
    extra = _map(v1.get("extra"))
    out: dict[str, Any] = {}
    for new, old in (
        ("total_input_tokens", "total_prompt_tokens"),
        ("total_output_tokens", "total_completion_tokens"),
        ("total_cache_read_tokens", "total_cached_tokens"),
        ("total_cost_usd", "total_cost_usd"),
    ):
        if v1.get(old) is not None:
            out[new] = v1[old]
    for new, old in (
        ("total_reasoning_tokens", "total_reasoning_tokens"),
        ("cost_source", "cost_source"),
    ):
        if extra.get(old) is not None:
            out[new] = extra[old]
    out["total_steps"] = len(steps)
    out["total_llm_calls"] = sum(1 for s in steps if s.get("metrics"))
    starts = [s["start_time"] for s in steps if s.get("start_time")]
    ends = [s["end_time"] for s in steps if s.get("end_time")]
    if (ms := _ms(min(starts, default=None), max(ends, default=None))) is not None:
        out["total_duration_ms"] = ms
    adk_ext: dict[str, Any] = {}
    if note := extra.get("cost_note"):
        adk_ext["cost_note"] = note
    if pricing := extra.get("pricing"):
        adk_ext["pricing"] = pricing
    if adk_ext:
        out["extensions"] = {ADK_EXTENSION: adk_ext}
    return out


def _trajectory(
    doc: Mapping[str, Any], trajectory_id: str, session_id: str | None = None
) -> dict[str, Any]:
    steps = [_step(s) for s in doc.get("steps") or [] if isinstance(s, Mapping)]
    v1_agent = _map(doc.get("agent"))
    agent: dict[str, Any] = {"name": v1_agent.get("name") or "unknown-agent"}
    if v1_agent.get("version"):
        agent["version"] = v1_agent["version"]
    if v1_agent.get("model_name"):
        agent["model"] = {"name": v1_agent["model_name"]}
    if isinstance(v1_agent.get("extra"), Mapping) and (
        ext := _adk_ext(v1_agent["extra"])
    ):
        agent["extensions"] = ext
    extra = _map(doc.get("extra"))
    out: dict[str, Any] = {
        "schema_version": ATIF2_SCHEMA_VERSION,
        "schema_kind": "trajectory",
        "session_id": session_id or doc["session_id"],
        "trajectory_id": trajectory_id,
        "trajectory_depth": 0,
        "ancestor_trajectory_ids": [],
        "agent": agent,
        "steps": steps,
        "step_count": len(steps),
    }
    starts = [s["start_time"] for s in steps if s.get("start_time")]
    ends = [s["end_time"] for s in steps if s.get("end_time")]
    if starts:
        out["start_time"] = min(starts)
    if ends:
        out["end_time"] = max(ends)
    out["final_metrics"] = _final_metrics(_map(doc.get("final_metrics")), steps, extra)
    if isinstance(doc.get("notes"), str):
        out["notes"] = doc["notes"]
    adk = dict(extra)
    if session_id:  # a child: its own session id, as the bundle shares the root's
        adk["session_id"] = doc["session_id"]
    out["extensions"] = {
        V1_EXTENSION: {"schema_version": doc.get("schema_version")},
        **(_adk_ext(adk) or {}),
    }
    return out


def _sum_final(trajectories: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    keys = (
        "total_input_tokens",
        "total_output_tokens",
        "total_cache_read_tokens",
        "total_cache_write_tokens",
        "total_reasoning_tokens",
        "total_cost_usd",
        "total_steps",
        "total_llm_calls",
    )
    out: dict[str, Any] = {}
    for t in trajectories:
        for k in keys:
            if (v := (t.get("final_metrics") or {}).get(k)) is not None:
                out[k] = out.get(k, 0) + v
    # A sum over only some trajectories would read as the whole.
    for k in ("total_cost_usd", "total_reasoning_tokens"):
        if any((t.get("final_metrics") or {}).get(k) is None for t in trajectories):
            out.pop(k, None)
    return out


def to_atif2(doc: Mapping[str, Any], children: Sequence[Child] = ()) -> dict[str, Any]:
    """The 2.0 `Trajectory` of the fold's 1.8 `doc`, or a `TrajectoryBundle` with `children`.

    A child is its own trajectory (`trajectory_id` is its session id, `session_id` is the
    root's), linked by `parent_trajectory_id`, `parent_reason: "subagent"` and the parent's
    `parent_action_id`, whose action gets `canonical.subagent`. A child whose parent is
    not in the tree is dropped.
    Raises ValueError when the result is not a valid 2.0 document.
    """
    root = _trajectory(doc, doc["session_id"])
    if not children:
        _check(root)
        return root
    trajectories = {root["trajectory_id"]: root}
    pending = list(children)
    while pending:
        later = []
        for c in pending:
            parent = trajectories.get(c.parent_session_id)
            if parent is None:
                later.append(c)
                continue
            _link(trajectories, parent, c, root["session_id"])
        if len(later) == len(pending):
            break  # the rest hang off sessions that are not here
        pending = later
    bundle: dict[str, Any] = {
        "schema_version": ATIF2_SCHEMA_VERSION,
        "schema_kind": "bundle",
        "session_id": root["session_id"],
        "trajectories": list(trajectories.values()),
    }
    # Native steps only: a child's steps are its own, never copies of the parent's.
    bundle["final_metrics"] = _sum_final(bundle["trajectories"])
    for k in ("start_time", "end_time"):
        if (v := root.get(k)) is not None:
            bundle[k] = v
    _check(bundle)
    return bundle


def _link(
    trajectories: dict[str, dict[str, Any]],
    parent: dict[str, Any],
    child: Child,
    session_id: str,
) -> None:
    sub = _trajectory(child.doc, str(child.doc["session_id"]), session_id)
    sub.update(
        parent_trajectory_id=parent["trajectory_id"],
        parent_reason="subagent",
        parent_action_id=child.parent_call_id,
        ancestor_trajectory_ids=[
            *parent["ancestor_trajectory_ids"],
            parent["trajectory_id"],
        ],
        trajectory_depth=parent["trajectory_depth"] + 1,
    )
    for step in parent["steps"]:
        for action in step.get("actions", []):
            if action["action_id"] == child.parent_call_id:
                sub["parent_step_id"] = step["step_id"]
                action["canonical"] = {
                    "type": "subagent",
                    "subagent": {
                        "trajectory_id": sub["trajectory_id"],
                        "agent_name": sub["agent"]["name"],
                    },
                }
    parent.setdefault("child_trajectory_ids", []).append(sub["trajectory_id"])
    trajectories[sub["trajectory_id"]] = sub


def _check(doc: Mapping[str, Any]) -> None:
    try:
        validate_atif2(doc)
    except ValidationError as e:
        raise ValueError(f"not a valid {ATIF2_SCHEMA_VERSION} document: {e}") from e
