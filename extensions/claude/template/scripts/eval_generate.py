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

"""Generate eval traces for `agents-cli eval generate`.

Output is the EvaluationDataset shape `agents-cli eval grade` reads, with tool
calls as `function_call` / `function_response` parts.
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

# `app` may not be installed as a package, so import it from the project root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TELEMETRY_ENV = "AGENTS_CLI_EVAL_TELEMETRY_PATH"
_TIMEOUT_ENV = "AGENTS_CLI_EVAL_TIMEOUT"
_RETRIES_ENV = "AGENTS_CLI_EVAL_RETRIES"


def _resolve_output_path(output: str) -> Path:
    p = Path(output)
    # A trailing separator means a directory that may not exist yet.
    if p.is_dir() or output.endswith(("/", os.sep)):
        p.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        return p / f"eval_dataset_{stamp}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _user_prompt(turn: dict) -> str | None:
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


def _agent_events(
    agent_name: str,
    reply: str,
    tool_calls: list[dict[str, Any]],
    *,
    usage_metadata: dict[str, int] | None = None,
    model_version: str | None = None,
) -> list[dict]:
    """The agent's side of a turn: each tool call and result, then the reply.

    A subagent's calls follow the call that delegated to them.
    """
    events = _call_events(agent_name, None, tool_calls)
    final_event: dict[str, Any] = {
        "author": agent_name,
        "content": {"role": "model", "parts": [{"text": reply}]},
    }
    if usage_metadata is not None:
        final_event["usageMetadata"] = usage_metadata
    if model_version is not None:
        final_event["modelVersion"] = model_version
    events.append(final_event)
    return events


def _call_events(
    agent_name: str, parent: str | None, tool_calls: list[dict[str, Any]]
) -> list[dict]:
    events: list[dict] = []
    for call in tool_calls:
        if call.get("parent") != parent:
            continue
        author = call.get("agent", agent_name)
        events.append(
            {
                "author": author,
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "function_call": {
                                "id": call["id"],
                                "name": call["name"],
                                "args": call["args"],
                            }
                        }
                    ],
                },
            }
        )
        events.append(
            {
                "author": author,
                "content": {
                    "role": "user",
                    "parts": [
                        {
                            "function_response": {
                                "id": call["id"],
                                "name": call["name"],
                                "response": {"result": call.get("result", "")},
                            }
                        }
                    ],
                },
            }
        )
        events.extend(_call_events(agent_name, call["id"], tool_calls))
    return events


async def _tool_declarations(options: Any) -> list[dict]:
    """Function declarations for the agent's tools.

    External MCP servers are skipped; built-in tools get a name-only declaration.
    """
    import anyio
    from mcp import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    declarations: list[dict] = []
    for server_name, config in (options.mcp_servers or {}).items():
        if not isinstance(config, dict) or config.get("type") != "sdk":
            continue
        server = config["instance"]
        async with create_client_server_memory_streams() as (client, served):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    server.run, *served, server.create_initialization_options()
                )
                async with ClientSession(*client) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                tg.cancel_scope.cancel()
        declarations.extend(
            {
                "name": f"mcp__{server_name}__{tool.name}",
                "description": tool.description or "",
                "parameters": tool.model_dump(by_alias=True)["inputSchema"],
            }
            for tool in listed.tools
        )
    if isinstance(options.tools, list):
        declarations.extend({"name": name} for name in options.tools)
    return declarations


def agents_metadata(options: Any, agent_name: str) -> dict:
    """`agent_data.agents` for the traces: instructions and tools per agent.

    Tool metrics grade calls against these; on failure this warns and returns {}.
    """
    import anyio

    try:
        declarations = anyio.run(_tool_declarations, options)
    except Exception as e:
        logging.warning(
            "Could not list the agent's tools (%s: %s); traces will omit "
            "agent_data.agents -- tool metrics will degrade.",
            type(e).__name__,
            e,
        )
        return {}
    config: dict[str, Any] = {"agent_id": agent_name, "agent_type": "ClaudeAgent"}
    if isinstance(options.system_prompt, str):
        config["instruction"] = options.system_prompt
    if declarations:
        config["tools"] = [{"function_declarations": declarations}]
    agents = {agent_name: config}
    subagents = options.agents or {}
    if subagents:
        config["sub_agents"] = list(subagents)
    by_name = {d["name"]: d for d in declarations}
    for name, definition in subagents.items():
        sub: dict[str, Any] = {
            "agent_id": name,
            "agent_type": "ClaudeAgent",
            "description": definition.description,
            "instruction": definition.prompt,
        }
        # A subagent without its own tool list gets all of the agent's tools.
        tools = (
            declarations
            if definition.tools is None
            else [by_name.get(tool, {"name": tool}) for tool in definition.tools]
        )
        if tools:
            sub["tools"] = [{"function_declarations": tools}]
        agents[name] = sub
    return agents


def _usage_metadata_from_result(result: Any) -> dict[str, int] | None:
    if result is None:
        return None
    usage = getattr(result, "usage", None)
    if isinstance(usage, Mapping) and usage:
        out: dict[str, int] = {}
        input_keys = (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
        if any(usage.get(k) is not None for k in input_keys):
            out["promptTokenCount"] = sum(int(usage.get(k) or 0) for k in input_keys)
        if usage.get("output_tokens") is not None:
            out["candidatesTokenCount"] = int(usage["output_tokens"])
        if usage.get("cache_read_input_tokens") is not None:
            out["cachedContentTokenCount"] = int(usage["cache_read_input_tokens"])
        if out:
            return out
    model_usage = getattr(result, "model_usage", None)
    if isinstance(model_usage, Mapping) and model_usage:
        prompt = 0
        candidates = 0
        cached = 0
        has_prompt = False
        has_candidates = False
        has_cached = False
        input_keys_camel = (
            "inputTokens",
            "cacheReadInputTokens",
            "cacheCreationInputTokens",
        )
        for entry in model_usage.values():
            if not isinstance(entry, Mapping):
                continue
            if any(entry.get(k) is not None for k in input_keys_camel):
                has_prompt = True
                prompt += sum(int(entry.get(k) or 0) for k in input_keys_camel)
            if entry.get("outputTokens") is not None:
                has_candidates = True
                candidates += int(entry["outputTokens"])
            if entry.get("cacheReadInputTokens") is not None:
                has_cached = True
                cached += int(entry["cacheReadInputTokens"])
        out = {}
        if has_prompt:
            out["promptTokenCount"] = prompt
        if has_candidates:
            out["candidatesTokenCount"] = candidates
        if has_cached:
            out["cachedContentTokenCount"] = cached
        return out or None
    return None


def _model_version_from_result(result: Any, root_agent: Any) -> str | None:
    model_usage = getattr(result, "model_usage", None) if result is not None else None
    if isinstance(model_usage, Mapping):
        for key, entry in model_usage.items():
            if isinstance(entry, Mapping):
                canonical = entry.get("canonicalModel")
                if isinstance(canonical, str) and canonical:
                    return canonical
            if isinstance(key, str) and key:
                return key
    model = getattr(root_agent, "model", None)
    return model if isinstance(model, str) and model else None


def _fill_case(
    case: dict,
    agent_name: str,
    infer: Callable[[str, str], tuple[str, list[dict[str, Any]]]],
    agents: dict | None,
    *,
    infer_with_events: Callable[
        [str, str], tuple[str, list[dict[str, Any]], list[dict[str, Any]], float]
    ]
    | None = None,
) -> list[dict[str, Any]]:
    """Run one case through the agent and write its replies into it."""

    def _run_turn(
        prompt: str, conv_id: str
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], float]:
        if infer_with_events is not None:
            return infer_with_events(prompt, conv_id)
        started = time.perf_counter()
        text, calls = infer(prompt, conv_id)
        dur = round(time.perf_counter() - started, 6)
        tel_events = [
            {
                "author": "user",
                "content": {"role": "user", "parts": [{"text": prompt}]},
            },
            *_agent_events(agent_name, text, calls),
        ]
        return text, calls, tel_events, dur

    agent_data = case.setdefault("agent_data", {})
    if agents:
        agent_data.setdefault("agents", agents)
    turns = agent_data.setdefault("turns", [])
    reply: str | None = None
    conversation_id = uuid.uuid4().hex
    case_telemetry_turns: list[dict[str, Any]] = []

    for t_idx, turn in enumerate(turns):
        prompt = _user_prompt(turn)
        if prompt is None:
            continue
        reply, tool_calls, tel_events, dur = _run_turn(prompt, conversation_id)
        case_telemetry_turns.append(
            {"turn_index": t_idx, "duration_seconds": dur, "events": tel_events}
        )
        turn.setdefault("events", []).extend(
            _agent_events(agent_name, reply, tool_calls)
        )

    # A prompt-shaped case has no turns: the reply becomes turn 0.
    if not turns:
        prompt = _prompt_text(case.get("prompt"))
        if prompt is not None:
            reply, tool_calls, tel_events, dur = _run_turn(prompt, conversation_id)
            case_telemetry_turns.append(
                {"turn_index": 0, "duration_seconds": dur, "events": tel_events}
            )
            turns.append({"events": _agent_events(agent_name, reply, tool_calls)})

    for index, turn in enumerate(turns):
        turn.setdefault("turn_index", index)
        turn.setdefault("turn_id", f"turn_{index}")

    if reply is not None:
        case.setdefault("responses", []).append(
            {"response": {"role": "model", "parts": [{"text": reply}]}}
        )
    return case_telemetry_turns


def generate_traces(
    dataset: dict,
    agent_name: str,
    infer: Callable[[str, str], tuple[str, list[dict[str, Any]]]],
    agents: dict | None = None,
    *,
    infer_with_events: Callable[
        [str, str], tuple[str, list[dict[str, Any]], list[dict[str, Any]], float]
    ]
    | None = None,
    telemetry_out: list[dict[str, Any]] | None = None,
) -> tuple[dict, list[tuple[int, str]]]:
    """Fill each eval case with the agent's replies.

    Returns the dataset with the cases that succeeded, and `(index, error)` for
    each case that failed. `eval grade` rejects a trace whose turns lack
    `turn_index`/`turn_id` and scores nothing without `responses`.
    """
    succeeded: list[dict] = []
    failures: list[tuple[int, str]] = []
    for index, case in enumerate(dataset.get("eval_cases") or []):
        try:
            case_telemetry = _fill_case(
                case,
                agent_name,
                infer,
                agents,
                infer_with_events=infer_with_events,
            )
        except Exception as e:
            logging.warning("Eval case %d failed: %s", index, e)
            failures.append((index, f"{type(e).__name__}: {e}"))
            continue
        succeeded.append(case)
        if telemetry_out is not None:
            telemetry_out.append(
                {
                    "eval_case_id": (
                        case.get("eval_case_id")
                        or case.get("eval_id")
                        or case.get("id")
                        or f"case_{index}"
                    ),
                    "turns": case_telemetry,
                }
            )
    return {**dataset, "eval_cases": succeeded}, failures


def _parse_timeout(raw: str | None) -> float | None:
    if raw is None or not str(raw).strip():
        return None
    val = float(raw)
    return val if val > 0 else None


def _parse_retries(raw: str | None) -> int:
    if raw is None or not str(raw).strip():
        return 0
    return max(0, int(raw))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default="tests/eval/datasets/basic-dataset.json")
    parser.add_argument("--output", "-o", default="artifacts/traces/")
    # `eval run` forwards these flags, so accept them.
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
        # The built-in queries ADK's /run_sse, which this A2A-only server lacks.
        print(
            "claude: --url is not supported; this project's `eval generate` runs "
            "the agent in process. Run it without --url to evaluate the local code.",
            file=sys.stderr,
        )
        return 2

    import anyio
    from dotenv import load_dotenv

    # .env first: app.agent's tool lists depend on flags such as MEMORY_BANK_ENABLED.
    load_dotenv()
    from app.agent import root_agent
    from app.app_utils.claude import run_turn
    from app.app_utils.settings import AGENT_NAME

    timeout = _parse_timeout(args.timeout)
    retries = _parse_retries(args.retries)

    async def _timed_turn(prompt: str, conversation_id: str) -> Any:
        if timeout is not None:
            with anyio.fail_after(timeout):
                return await run_turn(prompt, root_agent, conversation_id)
        return await run_turn(prompt, root_agent, conversation_id)

    def _run_turn_with_policy(prompt: str, conversation_id: str) -> Any:
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                return anyio.run(_timed_turn, prompt, conversation_id)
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

    def infer(prompt: str, conversation_id: str) -> tuple[str, list[dict[str, Any]]]:
        reply = _run_turn_with_policy(prompt, conversation_id)
        return reply.text, reply.tool_calls + reply.subagent_calls

    def infer_with_events(
        prompt: str, conversation_id: str
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], float]:
        started = time.perf_counter()
        reply = _run_turn_with_policy(prompt, conversation_id)
        elapsed = round(time.perf_counter() - started, 6)
        tool_calls = reply.tool_calls + reply.subagent_calls
        result_msg = getattr(reply, "result", None)
        usage = _usage_metadata_from_result(result_msg)
        model_version = _model_version_from_result(result_msg, root_agent)
        tel_events = [
            {
                "author": "user",
                "content": {"role": "user", "parts": [{"text": prompt}]},
            },
            *_agent_events(
                AGENT_NAME,
                reply.text,
                tool_calls,
                usage_metadata=usage,
                model_version=model_version,
            ),
        ]
        return reply.text, tool_calls, tel_events, elapsed

    raw = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    telemetry_path = os.environ.get(_TELEMETRY_ENV)
    telemetry_cases: list[dict[str, Any]] | None = [] if telemetry_path else None
    out, failures = generate_traces(
        raw,
        AGENT_NAME,
        infer,
        agents_metadata(root_agent, AGENT_NAME),
        infer_with_events=infer_with_events if telemetry_path else None,
        telemetry_out=telemetry_cases,
    )
    n_cases = len(raw.get("eval_cases") or [])
    n_succeeded = n_cases - len(failures)
    if failures:
        print(
            f"\nInference summary: {n_succeeded}/{n_cases} succeeded, "
            f"{len(failures)} failed.",
            file=sys.stderr,
        )
        for index, error in failures:
            print(f"  case {index}: {error}", file=sys.stderr)
    if n_cases and not n_succeeded:
        print(
            f"No artifact written: 0 of {n_cases} cases produced output.",
            file=sys.stderr,
        )
        return 1
    out_path = _resolve_output_path(args.output)
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    if telemetry_path and telemetry_cases is not None:
        tel_dest = Path(telemetry_path)
        tel_dest.parent.mkdir(parents=True, exist_ok=True)
        tel_dest.write_text(
            json.dumps({"cases": telemetry_cases}, indent=2), encoding="utf-8"
        )
    print(f"[claude-generate] wrote {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
