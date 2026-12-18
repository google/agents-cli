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

"""LangChain trace generator — drop-in for `agents-cli eval generate`.

Produces the same EvaluationDataset shape the built-in `agents-cli eval generate`
emits, so `agents-cli eval grade` consumes the output unchanged.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import logging
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from _content import content_to_text

_TELEMETRY_ENV = "AGENTS_CLI_EVAL_TELEMETRY_PATH"
_TIMEOUT_ENV = "AGENTS_CLI_EVAL_TIMEOUT"
_RETRIES_ENV = "AGENTS_CLI_EVAL_RETRIES"


def _resolve_output_path(output: str) -> Path:
    p = Path(output)
    # A trailing separator signals a directory that does not exist yet, so
    # is_dir() alone misses it. Same rule as the built-in's `resolve_output_path`
    # (google/agents/cli/eval/_paths.py), including os.sep for `traces\` on Windows.
    if p.is_dir() or output.endswith(("/", os.sep)):
        p.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        return p / f"eval_dataset_{stamp}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _agent_name() -> str:
    default_name = "agent"
    manifest = Path(".agents-cli/manifest.yaml")
    if not manifest.exists():
        manifest = Path("agents-cli-manifest.yaml")
    if not manifest.exists():
        logging.warning(
            ".agents-cli/manifest.yaml not found; using %r as the agent name.",
            default_name,
        )
        return default_name
    try:
        import yaml

        data = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
        return data.get("name") or default_name
    except Exception as e:
        logging.warning(
            "Could not read the agent name from %s (%s); using %r.",
            manifest,
            e,
            default_name,
        )
        return default_name


def _user_prompt(turn: dict) -> str | None:
    # Walk newest-first so the most recent user message in the turn wins.
    for event in reversed(turn.get("events") or []):
        if event.get("author") == "user":
            for part in event.get("content", {}).get("parts") or []:
                if "text" in part:
                    return part["text"]
    return None


def _prompt_text(prompt: object) -> str | None:
    """Text of a case's top-level ``prompt`` (a Content: role + parts)."""
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, dict):
        for part in prompt.get("parts") or []:
            if isinstance(part, dict) and part.get("text"):
                return part["text"]
    return None


def _msg_attr(msg: object, name: str, default: Any = None) -> Any:
    val = getattr(msg, name, None)
    if val is None and isinstance(msg, dict):
        return msg.get(name, default)
    return default if val is None else val


def _parse_timeout(raw: str | None) -> float | None:
    if raw is None or not str(raw).strip():
        return None
    val = float(raw)
    return val if val > 0 else None


def _parse_retries(raw: str | None) -> int:
    if raw is None or not str(raw).strip():
        return 0
    return max(0, int(raw))


def _usage_metadata_from_message(msg: object) -> dict[str, int] | None:
    raw = _msg_attr(msg, "usage_metadata")
    if not isinstance(raw, dict):
        return None
    out: dict[str, int] = {}
    if raw.get("input_tokens") is not None:
        out["promptTokenCount"] = int(raw["input_tokens"])
    out_details = raw.get("output_token_details")
    reasoning: int | None = None
    if isinstance(out_details, dict) and out_details.get("reasoning") is not None:
        reasoning = int(out_details["reasoning"])
        out["thoughtsTokenCount"] = reasoning
    if raw.get("output_tokens") is not None:
        output_tokens = int(raw["output_tokens"])
        # LangChain's output_tokens already includes reasoning tokens.
        if reasoning is not None and reasoning <= output_tokens:
            output_tokens -= reasoning
        out["candidatesTokenCount"] = output_tokens
    in_details = raw.get("input_token_details")
    if isinstance(in_details, dict) and in_details.get("cache_read") is not None:
        out["cachedContentTokenCount"] = int(in_details["cache_read"])
    return out or None


def _model_name_from_message(msg: object) -> str | None:
    meta = _msg_attr(msg, "response_metadata")
    if isinstance(meta, dict):
        for key in ("model_name", "model"):
            val = meta.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def _messages_to_events(
    messages: list[object], agent_name: str, prompt: str
) -> tuple[str, list[dict[str, Any]]]:
    """Extract final reply text and ADK-shaped telemetry events from LangGraph messages."""
    events: list[dict[str, Any]] = [
        {
            "author": "user",
            "content": {"role": "user", "parts": [{"text": prompt}]},
        }
    ]
    reply_text = ""
    for msg in messages:
        msg_type = str(_msg_attr(msg, "type", "") or _msg_attr(msg, "role", "")).lower()
        if msg_type in ("human", "user"):
            continue
        content = content_to_text(_msg_attr(msg, "content", ""))
        tool_call_id = _msg_attr(msg, "tool_call_id")
        if msg_type == "tool" or tool_call_id:
            events.append(
                {
                    "author": agent_name,
                    "content": {
                        "role": "user",
                        "parts": [
                            {
                                "function_response": {
                                    "id": str(tool_call_id) if tool_call_id else None,
                                    "name": str(_msg_attr(msg, "name") or ""),
                                    "response": {"result": content},
                                }
                            }
                        ],
                    },
                }
            )
            continue

        parts: list[dict[str, Any]] = []
        if content:
            parts.append({"text": content})
            reply_text = content
        raw_tool_calls = _msg_attr(msg, "tool_calls") or []
        for tc in raw_tool_calls:
            if isinstance(tc, dict) and tc.get("name"):
                parts.append(
                    {
                        "function_call": {
                            "id": tc.get("id"),
                            "name": tc["name"],
                            "args": dict(tc.get("args") or {}),
                        }
                    }
                )
        usage = _usage_metadata_from_message(msg)
        model_version = _model_name_from_message(msg)
        if parts or usage is not None or model_version is not None:
            ev: dict[str, Any] = {
                "author": agent_name,
                "content": {"role": "model", "parts": parts},
            }
            if usage is not None:
                ev["usageMetadata"] = usage
            if model_version is not None:
                ev["modelVersion"] = model_version
            events.append(ev)
    return reply_text, events


def generate_traces(
    dataset: dict,
    agent_name: str,
    infer: Callable[[str], str],
    *,
    infer_with_events: Callable[[str], tuple[str, list[dict[str, Any]], float]]
    | None = None,
    telemetry_out: list[dict[str, Any]] | None = None,
    on_case_start: Callable[[], None] | None = None,
) -> dict:
    """Fill each eval case with the agent's replies. Returns the same shape.

    Matches what `eval grade` (the Eval Service in Gemini platform) requires of a trace:
    every turn carries `turn_index`/`turn_id`, and the case carries the final
    reply under `responses`. Without those the service rejects the file with
    `turns[0].turn_index: Required field is not set` or scores nothing because
    the response candidate is empty.

    Handles both input shapes: a case with a top-level `prompt`, and a case
    whose `agent_data.turns` end in a user event.
    """

    def _run_turn(prompt: str) -> tuple[str, list[dict[str, Any]], float]:
        if infer_with_events is not None:
            return infer_with_events(prompt)
        started = time.perf_counter()
        text = infer(prompt)
        dur = round(time.perf_counter() - started, 6)
        return (
            text,
            [
                {
                    "author": "user",
                    "content": {"role": "user", "parts": [{"text": prompt}]},
                },
                {
                    "author": agent_name,
                    "content": {"role": "model", "parts": [{"text": text}]},
                },
            ],
            dur,
        )

    for case_idx, case in enumerate(dataset.get("eval_cases") or []):
        if on_case_start is not None:
            on_case_start()
        agent_data = case.setdefault("agent_data", {})
        turns = agent_data.setdefault("turns", [])
        reply: str | None = None
        case_telemetry_turns: list[dict[str, Any]] = []

        for t_idx, turn in enumerate(turns):
            prompt = _user_prompt(turn)
            if prompt is None:
                continue
            reply, tel_events, dur = _run_turn(prompt)
            case_telemetry_turns.append(
                {"turn_index": t_idx, "duration_seconds": dur, "events": tel_events}
            )
            turn.setdefault("events", []).append(
                {
                    "author": agent_name,
                    "content": {"role": "model", "parts": [{"text": reply}]},
                }
            )

        # A prompt-shaped case has no turns to extend: the prompt stays where it
        # is and the reply becomes turn 0, which is what the built-in generate
        # produces for the same input.
        if not turns:
            prompt = _prompt_text(case.get("prompt"))
            if prompt is not None:
                reply, tel_events, dur = _run_turn(prompt)
                case_telemetry_turns.append(
                    {"turn_index": 0, "duration_seconds": dur, "events": tel_events}
                )
                turns.append(
                    {
                        "events": [
                            {
                                "author": agent_name,
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": reply}],
                                },
                            }
                        ]
                    }
                )

        for index, turn in enumerate(turns):
            turn.setdefault("turn_index", index)
            turn.setdefault("turn_id", f"turn_{index}")

        if reply is not None:
            case.setdefault("responses", []).append(
                {"response": {"role": "model", "parts": [{"text": reply}]}}
            )

        if telemetry_out is not None:
            telemetry_out.append(
                {
                    "eval_case_id": (
                        case.get("eval_case_id")
                        or case.get("eval_id")
                        or case.get("id")
                        or f"case_{case_idx}"
                    ),
                    "turns": case_telemetry_turns,
                }
            )
    return dataset


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    # Same defaults as the built-in, so bare `eval generate` works here too.
    parser.add_argument("--dataset", default="tests/eval/datasets/basic-dataset.json")
    parser.add_argument("--output", "-o", default="artifacts/traces/")
    # An override replaces the built-in, so it has to accept the built-in's argv:
    # `eval run` forwards these, and argparse would otherwise exit 2 on them.
    parser.add_argument("--url", default=None)
    parser.add_argument("--app-name", default=None, help="Ignored; no server here.")
    parser.add_argument(
        "--concurrency", default=None, help="Ignored; cases run in order."
    )
    parser.add_argument(
        "--timeout",
        default=os.environ.get(_TIMEOUT_ENV),
        help="Per-turn timeout in seconds (also read from AGENTS_CLI_EVAL_TIMEOUT).",
    )
    parser.add_argument(
        "--retries",
        default=os.environ.get(_RETRIES_ENV),
        help="Retries per failed turn (also read from AGENTS_CLI_EVAL_RETRIES).",
    )
    parser.add_argument(
        "--format", default=None, help="Ignored; outputs EvaluationDataset JSON."
    )
    parser.add_argument(
        "--header", action="append", default=[], help="Ignored; no server."
    )
    args = parser.parse_args()

    if args.url:
        print(
            "langchain: --url is not supported; this project's `eval generate` invokes "
            "the graph in process. To query a deployed agent, bypass the override: "
            "AGENTS_CLI_DISABLE_OVERRIDES=1 agents-cli eval generate --url ...",
            file=sys.stderr,
        )
        return 2

    from app.agent import root_agent

    agent_name = _agent_name()
    timeout = _parse_timeout(args.timeout)
    retries = _parse_retries(args.retries)
    case_agent: Any = None

    def _prepare_case_agent() -> None:
        nonlocal case_agent
        agent = root_agent
        if getattr(agent, "store", None) is None and hasattr(agent, "copy"):
            from langgraph.store.memory import InMemoryStore

            agent = agent.copy(update={"store": InMemoryStore()})
        case_agent = agent

    def _invoke_with_policy(agent: Any, prompt: str) -> dict[str, Any]:
        payload = {"messages": [{"role": "user", "content": prompt}]}
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                if timeout is None:
                    return agent.invoke(payload)
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                future = pool.submit(agent.invoke, payload)
                try:
                    return future.result(timeout=timeout)
                finally:
                    pool.shutdown(wait=False, cancel_futures=True)
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    logging.warning(
                        "Turn failed (attempt %d/%d): %s; retrying.",
                        attempt + 1,
                        retries + 1,
                        exc,
                    )
        assert last_exc is not None
        raise last_exc

    def infer_with_events(prompt: str) -> tuple[str, list[dict[str, Any]], float]:
        if case_agent is None:
            _prepare_case_agent()
        started = time.perf_counter()
        result = _invoke_with_policy(case_agent, prompt)
        elapsed = round(time.perf_counter() - started, 6)
        messages = list(result.get("messages") or [])
        reply_text, events = _messages_to_events(messages, agent_name, prompt)
        if not reply_text and messages:
            last = messages[-1]
            # getattr handles LangChain BaseMessage objects; fall back to dict access
            # for plain dicts. Avoid calling .get() on a BaseMessage (no such method).
            content = getattr(last, "content", None)
            if content is None and isinstance(last, dict):
                content = last.get("content", "")
            reply_text = content_to_text(content)
        return reply_text, events, elapsed

    def infer(prompt: str) -> str:
        return infer_with_events(prompt)[0]

    raw = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    telemetry_path = os.environ.get(_TELEMETRY_ENV)
    telemetry_cases: list[dict[str, Any]] | None = [] if telemetry_path else None
    out = generate_traces(
        raw,
        agent_name,
        infer,
        infer_with_events=infer_with_events if telemetry_path else None,
        telemetry_out=telemetry_cases,
        on_case_start=_prepare_case_agent,
    )
    out_path = _resolve_output_path(args.output)
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    if telemetry_path and telemetry_cases is not None:
        tel_dest = Path(telemetry_path)
        tel_dest.parent.mkdir(parents=True, exist_ok=True)
        tel_dest.write_text(
            json.dumps({"cases": telemetry_cases}, indent=2), encoding="utf-8"
        )
    print(f"[langchain-generate] wrote {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
