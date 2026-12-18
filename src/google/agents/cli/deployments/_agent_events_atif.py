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

"""Fold BigQuery Agent Analytics `agent_events` rows into an ATIF v1.8 trajectory (2.0 through `_atif2`).

Rows are the dicts the BigQuery client returns (or one JSON object per line of a
local file) in the schema `BigQueryAgentAnalyticsPlugin` (google-adk 2.14.0) writes.
JSON columns may arrive parsed or as strings. This is the reference the SQL view
must match.

Thought text is not separable: the plugin writes it into the response string like any
other text, so it lands in `message`, and thinking tokens count as completion tokens.
Streamed partial `LLM_RESPONSE` chunks are dropped in favour of the terminal row of
their span.

What the trajectory view reads, all under `extra` (`_atif2.to_atif2` moves some to fields and the
rest to `extensions["com.google.adk"]`, #741):

- `node` (name), `node_path`, `node_run` (the `@N` of the path), `route` (`from` the node
  name, `to` the route value as ADK recorded it): ADK 2.0 workflow nodes, from
  `attributes.adk.node` and `.route`. A step whose node name has two paths in its
  invocation gets none.
- `request` of a model step: `system_ref` and `tools_ref` (into the document's
  `extra.request_shared`, once per distinct text, at most 32 of each).
- `stop_reason` of an agent step, the codes atif-scan reads: `max_tokens` or `safety` when the
  row's `finish_reason` says so, else `error` for a failed step, `tool_use` for a step that
  called tools, `end_turn` for one that answered. The plugin records no other stop reason, so the
  last three are read from the step's shape.
- `metrics.extra.reasoning_tokens` (the thinking part of `completion_tokens`, 0 when the
  row's usage has the field empty) and `final_metrics.extra.total_reasoning_tokens`: only
  where the source splits them (ADK `usage_metadata`; LangChain `output_token_details`).
- `metrics.cost_usd` and `final_metrics.total_cost_usd` only when the caller passes `prices`
  (the rows carry no cost; the hub passes `pricing.price_of`), and a step only when its
  model is priced; otherwise `final_metrics.extra.cost_note` says why not.
- On a tool result, `extra.span_id` when a child session's row names it as its parent (an
  AgentTool child, `fold_tree`).
- `started_at`, `ended_at`, `duration_ms` of a model step (LLM_REQUEST to its response) and
  of each tool result's `extra` (TOOL_STARTING to its end); `duration_ms` is the row's
  `latency_ms.total_ms` when it has one.

Rows from the LangChain `BigQueryCallbackHandler` (langchain-google-community 5.1.1)
share the table but not the shape, so `_langchain_row` rewrites them first:

- A turn is a `trace_id` (every `invocation_id` is a run id, so a caller that reuses
  `metadata.trace_id` across turns merges them). A tool call pairs on its run id.
- Tokens sit in `attributes.usage`; the cache read is in `attributes.usage_metadata`.
- The user message is the last user message of the root chain's input, else of the
  trace's first `LLM_REQUEST`. `extra.span.agent` is the LangGraph node name.
- Tool rows carry no LLM run id, so a tool joins the turn's latest agent step. Parallel
  branches (fan-out) can put one branch's tool call on another branch's step.
- `graph_context()` rows with no `session_id` are dropped when other rows have one; pass
  it there too to keep them. Rows with no `session_id` at all raise: the app must pass it
  in `RunnableConfig.metadata`, and attach the handler with `graph_name=<root agent>`, or
  the agent name is `unknown-agent` and a failed run logs a root `CHAIN_ERROR` instead of
  `INVOCATION_ERROR`.
- Tool inputs arrive as `str(dict)` and results as `str(ToolMessage)`; `ast.literal_eval`
  and the unwrap below cannot be mirrored in BigQuery SQL, so the LangChain path of the
  SQL view will differ from this reference.
- `RETRIEVER_*` and `TEXT` rows are not folded and are noted in `extra.losses`.
"""

from __future__ import annotations

import ast
import datetime
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from ._atif import ATIF_SCHEMA_VERSION, request_extra, timing_extra
from ._atif2 import Child, to_atif2
from .pricing import (
    Price,
    Prices,
    normalize_usage,
    price_usage,
    pricing_metadata,
)

_SAFETY_FINISHES = frozenset(
    {"safety", "blocklist", "prohibited_content", "spii", "recitation", "image_safety"}
)

# Mirrors the plugin's _format_content and the eval view SQL (ResponseEvents CTE) for
# the pinned ADK version: parts join as `text: '...' | call: name | resp: name`.
_PART_PREFIXES = (
    "text: '",
    "call: ",
    "resp: ",
    "Executable code (",
    "Code execution result (",
)
# Order of events that can share a timestamp: a request before its response, a tool start before its end.
_RANK = {
    "USER_MESSAGE_RECEIVED": 0,
    "LLM_REQUEST": 1,
    "LLM_RESPONSE": 2,
    "LLM_ERROR": 2,
    "TOOL_STARTING": 3,
    "TOOL_COMPLETED": 4,
    "TOOL_ERROR": 4,
}
# Shared `agent_events` error event types: owned here and imported by
# `_local_traces.py`, checked against `trajectory_summaries.sql` and `_bq_trajectories.py`.
DIRECT_ERROR_EVENT_TYPES: tuple[str, ...] = (
    "LLM_ERROR",
    "TOOL_ERROR",
    "INVOCATION_ERROR",
)
# Harness and workflow node crashes write NODE_ERROR / AGENT_ERROR without an
# LLM_ERROR, TOOL_ERROR or INVOCATION_ERROR.
FALLBACK_ERROR_EVENT_TYPES: tuple[str, ...] = ("NODE_ERROR", "AGENT_ERROR")
ALL_ERROR_EVENT_TYPES: tuple[str, ...] = (
    *DIRECT_ERROR_EVENT_TYPES,
    *FALLBACK_ERROR_EVENT_TYPES,
)
INVOCATION_ERROR_EVENT_TYPES: tuple[str, ...] = (
    "INVOCATION_ERROR",
    *FALLBACK_ERROR_EVENT_TYPES,
)
_INVOCATION_ERRORS = INVOCATION_ERROR_EVENT_TYPES
_FOLDED = {*_RANK, "NODE_OUTPUT", "AGENT_TRANSFER", "AGENT_RESPONSE", *_INVOCATION_ERRORS}
_LIFECYCLE_PREFIXES = ("INVOCATION_", "AGENT_", "WORKFLOW_", "NODE_", "CHAIN_")
# `str(ToolMessage)` starts with `content=<repr>`: a quoted string, or a list of blocks.
_MESSAGE_CONTENT = re.compile(
    r"""^content=('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|\[.*?\])"""
    r"\s(?:name|id|tool_call_id|status|artifact)="
)
_LITERAL_MAX = 256 * 1024  # literal_eval of a larger input can use GBs of memory


# Bump with any change to what the fold returns: the hub's kept trajectories of an older
# version are not read (`_bq_trajectories._cache_file`).
# 8: fold ADK 2.x workflow NODE_OUTPUT steps and resolve node/node_path/route on them.
FOLD_VERSION = 8


def agent_events_to_atif(
    rows: Iterable[Any], *, agent_name: str | None = None, prices: Prices | None = None
) -> dict[str, Any]:
    """Return the ATIF trajectory for the rows of one session (dicts, or BigQuery Rows).

    Raises ValueError for malformed rows (naming the row index), no rows, rows of more
    than one session, or no foldable rows. Event types the fold does not
    know are ignored and noted in `extra.losses`. `prices` gives a model's `Price` on a
    step's date, for the cost of each step (see the module docstring).
    """
    return _fold(rows, agent_name, prices, frozenset())


def agent_events_to_atif2(
    rows: Iterable[Any],
    *,
    session_id: str | None = None,
    agent_name: str | None = None,
    prices: Prices | None = None,
) -> dict[str, Any]:
    """The ATIF 2.0 trajectory of a session, or a bundle with its AgentTool children.

    `session_id` names the root when the rows hold several sessions.
    """
    root, children = fold_tree(
        rows, session_id=session_id, agent_name=agent_name, prices=prices
    )
    return to_atif2(root, children)


def fold_tree(
    rows: Iterable[Any],
    *,
    session_id: str | None = None,
    agent_name: str | None = None,
    prices: Prices | None = None,
    link: bool = True,
) -> tuple[dict[str, Any], list[Child]]:
    """The 1.8 document of one session and the AgentTool children found in the same rows.

    A child session's `INVOCATION_COMPLETED` row carries the parent's `TOOL_COMPLETED` span
    id as its `parent_span_id` (research 691), so a child is linked only when the rows
    hold both and a tracer wrote that id; a child with no such row is not guessed from
    its text. `link=False` skips the children. Rows of one session fold as `agent_events_to_atif` does. With `session_id`, that
    session folds (or raises) and so do the sessions linked to it; other sessions that do not
    fold are skipped, and rows with no session id are dropped.
    """
    rows = list(rows)
    by_session: dict[Any, list[Any]] = {}
    for r in rows:
        sid = r.get("session_id") if hasattr(r, "get") else None
        if sid is not None and not isinstance(sid, str):
            continue  # a row of no usable session, like a null one
        by_session.setdefault(sid, []).append(r)
    if not link and session_id is not None:
        # The 1.8 read of one session: its rows alone, as `agent_events_to_atif` folds them.
        if session_id not in by_session:
            raise ValueError(f"agent_events: no rows of session {session_id}")
        return _fold(by_session[session_id], agent_name, prices, frozenset()), []
    if session_id is None and len({s for s in by_session if s is not None}) <= 1:
        usable = [r for rs in by_session.values() for r in rs]
        return _fold(usable, agent_name, prices, frozenset()), []
    by_session.pop(None, None)
    if session_id is not None and session_id not in by_session:
        raise ValueError(f"agent_events: no rows of session {session_id}")
    links = {
        sid: next(
            (
                r.get("parent_span_id")
                for r in rs
                if r.get("event_type") == "INVOCATION_COMPLETED"
                and r.get("parent_span_id")
            ),
            None,
        )
        for sid, rs in by_session.items()
    }
    spans = frozenset(v for v in links.values() if v)
    docs: dict[Any, dict[str, Any]] = {}
    for sid, rs in by_session.items():
        try:
            docs[sid] = _fold(rs, None, prices, spans)
        except ValueError:
            # With a named session, another session's rows must not stop it opening.
            if session_id is None or sid == session_id:
                raise
    calls = {
        res["extra"]["span_id"]: (sid, res["source_call_id"])
        for sid, doc in docs.items()
        for step in doc["steps"]
        for res in (step.get("observation") or {}).get("results", [])
        if (res.get("extra") or {}).get("span_id")
    }
    roots = [s for s in docs if links[s] not in calls]
    if session_id is None:
        if len(roots) != 1:
            raise ValueError(
                f"agent_events: rows of {len(by_session)} sessions: "
                f"{sorted(map(str, by_session))}"
            )
        session_id = roots[0]
    if agent_name:
        docs[session_id]["agent"]["name"] = agent_name
    children = [
        Child(docs[s], *calls[links[s]])
        for s in docs
        if s != session_id and links[s] in calls
    ]
    return docs[session_id], children


def _fold(
    rows: Iterable[Any],
    agent_name: str | None,
    prices: Prices | None,
    link_spans: frozenset[Any],
) -> dict[str, Any]:
    parsed = [_parse_row(i, r) for i, r in enumerate(rows)]
    if not parsed:
        raise ValueError("agent_events: no rows")
    langchain = any(lc for _, lc in parsed)
    requests = _first_requests([r for r, _ in parsed]) if langchain else {}
    ordered = sorted(
        (_langchain_row(r, requests) if langchain else r for r, _ in parsed),
        key=lambda r: (r["timestamp"], _RANK.get(r["event_type"], 5), r["index"]),
    )
    sessions = {r.get("session_id") for r in ordered}
    if sessions == {None}:
        hint = (
            " (LangChain: pass session_id in RunnableConfig.metadata)"
            if langchain
            else ""
        )
        raise ValueError(f"agent_events: rows have no session_id{hint}")
    if langchain and len(sessions) > 1 and None in sessions:
        # `graph_context()` rows carry no session_id unless the app passes it there too.
        ordered = [r for r in ordered if r.get("session_id") is not None]
        sessions.discard(None)
    if len(sessions) > 1:
        raise ValueError(
            f"agent_events: rows of {len(sessions)} sessions: {sorted(map(str, sessions))}"
        )
    seen: set[Any] = set()
    rows = []
    for r in ordered:
        # LangChain rows have no event_id; a run logs each event type once, and a trace
        # shows one root error (`graph_context()` and the graph both log it).
        key = r["event_id"]
        if not key and langchain and r.get("span_id"):
            key = (r["event_type"], r["span_id"])
        if langchain and r["event_type"] == "INVOCATION_ERROR":
            key = (r["event_type"], r["invocation_id"])
        if key and key in seen:
            continue  # an at-least-once write retry
        seen.add(key)
        rows.append(r)
    rows = _terminal_llm_rows(rows)

    # AGENT_RESPONSE repeats the LLM_RESPONSE text, so it only counts without one for its agent.
    llm_agents = {
        (r["invocation_id"], r["agent"])
        for r in rows
        if r["event_type"] == "LLM_RESPONSE"
    }
    # USER_MESSAGE_RECEIVED already records the user's prompt for its invocation.
    user_invocations = {
        r["invocation_id"]
        for r in rows
        if r["event_type"] == "USER_MESSAGE_RECEIVED" and r["invocation_id"] is not None
    }
    # Any tool or LLM error hides INVOCATION_ERROR, even a handled one.
    failed_invocations = {
        r["invocation_id"] for r in rows if r["event_type"] in ("LLM_ERROR", "TOOL_ERROR")
    }

    nodes = _node_paths(rows)
    texts = _fingerprinted_texts(rows)
    shared: dict[str, dict[str, Any]] = {}
    requests: dict[Any, dict[str, Any]] = {}  # LLM span id -> its LLM_REQUEST row
    routes: list[tuple[dict[str, Any], Any]] = []
    steps: list[dict[str, Any]] = []
    models: dict[str | None, str] = {}  # LLM span id -> model, set by LLM_REQUEST
    last_step: dict[tuple, dict[str, Any]] = {}  # (invocation, agent span) -> agent step
    last_in_invocation: dict[str | None, dict[str, Any]] = {}
    calls: dict[Any, tuple[dict[str, Any], str]] = {}  # tool key -> (step, call id)
    started: dict[Any, datetime.datetime] = {}  # tool key -> its TOOL_STARTING time
    open_calls: dict[tuple[Any, Any], list[Any]] = {}  # (invocation, tool) -> keys
    node_output_events: set[tuple[Any, str]] = set()
    losses: set[str] = set()

    def add(row, source, message, **fields) -> dict[str, Any]:
        step: dict[str, Any] = {
            "step_id": len(steps) + 1,
            "timestamp": row["timestamp"].isoformat(),
        }
        step.update(source=source, message=message, **fields)
        extra = {"invocation_id": row["invocation_id"]}
        if source == "agent":
            extra["span"] = {"agent": row["agent"]}
        step["extra"] = {k: v for k, v in extra.items() if v}
        steps.append(step)
        if row.get("is_truncated"):
            losses.add("truncated_content")
        if source == "agent":
            last_in_invocation[row["invocation_id"]] = step
        return step

    def agent_step(row) -> dict[str, Any]:
        key = (row["invocation_id"], row.get("parent_span_id"))
        if key not in last_step:
            last_step[key] = add(row, "agent", "")
        return last_step[key]

    for row in rows:
        kind = row["event_type"]
        content, attrs = row["content"], row["attributes"]
        key = (row["invocation_id"], row.get("parent_span_id"))
        if kind not in _FOLDED and not kind.startswith(_LIFECYCLE_PREFIXES):
            losses.add("ignored_event_types")
        if (route := _adk(attrs).get("route")) is not None:
            routes.append((row, route))

        if kind == "USER_MESSAGE_RECEIVED":
            text = "\n".join(
                p["text"] for p in row["content_parts"] if p.get("text")
            ) or content.get("text_summary")
            if not text:
                losses.add("message_content")
            add(row, "user", text or "")
        elif kind == "LLM_REQUEST":
            if attrs.get("model"):
                models[row.get("span_id")] = attrs["model"]
            if row.get("span_id"):
                requests[row["span_id"]] = row
        elif kind in ("LLM_RESPONSE", "AGENT_RESPONSE"):
            path = _node_of(row)
            if kind == "AGENT_RESPONSE":
                author = attrs.get("source_event_author") or row["agent"]
                if author == "user":
                    # Agent response events with author="user" echo the user message; never an agent step.
                    if row["invocation_id"] in user_invocations:
                        continue
                    text = row.get("joined_text")
                    if text is None:
                        text = _response_text(content.get("response"))
                    if (
                        row["invocation_id"] is None
                        and steps
                        and steps[-1]["source"] == "user"
                        and steps[-1]["message"] == (text or "")
                    ):
                        continue
                    if row["content_null"]:
                        losses.add("message_content")
                    add(row, "user", text or "")
                    continue
                if (row["invocation_id"], author) in llm_agents:
                    continue
                if path and (row["invocation_id"], _node_name(path)) in llm_agents:
                    continue
                if (
                    isinstance(src_id := _adk(attrs).get("source_event_id"), str)
                    and (row["invocation_id"], src_id) in node_output_events
                ):
                    continue
            if row["content_null"]:
                losses.add("message_content")
            text = row.get("joined_text")
            if text is None:
                text = _response_text(content.get("response"))
            # A response with no text and an error message is an empty reply, e.g. a safety block.
            error = None if text else row.get("error_message")
            step = add(row, "agent", text or error or "")
            if error:
                step["extra"]["error"] = error
            if kind == "AGENT_RESPONSE":
                step["extra"]["span"] = {
                    "agent": attrs.get("source_event_author") or row["agent"]
                }
                if path:
                    _set_node_extra(step["extra"], path)
            last_step[key] = step
            if kind == "LLM_RESPONSE":
                if model := models.get(row.get("span_id")):
                    step["model_name"] = model
                if metrics := _metrics(
                    attrs.get("usage_metadata"),
                    content.get("usage"),
                    model=step.get("model_name"),
                ):
                    step["metrics"] = metrics
                if stop := _finish_stop(attrs.get("finish_reason")):
                    step["extra"]["stop_reason"] = stop
                _model_call(
                    step, requests.get(row.get("span_id") or ""), row, shared, texts
                )
        elif kind == "NODE_OUTPUT":
            path = _node_of(row)
            node_name = _node_name(path) if path else (row["agent"] or "")
            if node_name and (row["invocation_id"], node_name) in llm_agents:
                continue
            if "text_summary" in content:
                text = content.get("text_summary") or ""
            elif row["content_null"] or not content:
                text = ""
            else:
                text = _text(content)
            step = add(row, "agent", text)
            if node_name or row["agent"]:
                step["extra"]["span"] = {"agent": node_name or row["agent"]}
            if path:
                _set_node_extra(step["extra"], path)
            if isinstance(src_id := _adk(attrs).get("source_event_id"), str) and src_id:
                node_output_events.add((row["invocation_id"], src_id))
            last_step[key] = step
        elif kind == "LLM_ERROR":
            error = row.get("error_message") or "LLM_ERROR"
            step = add(row, "agent", error)
            step["extra"]["error"] = error
            step["extra"]["stop_reason"] = "error"
            _model_call(step, requests.get(row.get("span_id") or ""), row, shared, texts)
            last_step[key] = step
        elif kind in ("TOOL_STARTING", "TOOL_COMPLETED", "TOOL_ERROR"):
            # Without a span id, pair on the invocation and tool name.
            call_key = row.get("span_id") or (row["invocation_id"], content.get("tool"))
            pending = open_calls.setdefault(
                (row["invocation_id"], content.get("tool")), []
            )
            # An AgentTool child clears the parent's span, so its result row has no span id
            # or another one; it pairs with the oldest open call of that tool.
            if kind != "TOOL_STARTING" and call_key not in calls and pending:
                call_key = pending[0]
            if call_key not in calls or (
                kind == "TOOL_STARTING" and not row.get("span_id")
            ):
                step = agent_step(row)
                args = content.get("args")
                call_id = (
                    row.get("span_id")
                    or f"call-{step['step_id']}-{len(step.get('tool_calls', ())) + 1}"
                )
                step.setdefault("tool_calls", []).append(
                    {
                        "tool_call_id": call_id,
                        "function_name": content.get("tool") or "",
                        "arguments": args if isinstance(args, dict) else {},
                    }
                )
                calls[call_key] = (step, call_id)
                pending.append(call_key)
                if kind == "TOOL_STARTING":
                    started[call_key] = row["timestamp"]
            if kind != "TOOL_STARTING":
                if call_key in pending:
                    pending.remove(call_key)
                step, call_id = calls[call_key]
                result: dict[str, Any] = {
                    "source_call_id": call_id,
                    "content": _text(content.get("result")),
                }
                if kind == "TOOL_ERROR":
                    error = row.get("error_message") or "TOOL_ERROR"
                    result["content"] = row.get("error_message") or ""
                    # `error` feeds list rows; the viewer only reads `is_error`.
                    result["extra"] = {"error": error, "is_error": True}
                if row.get("span_id") in link_spans:
                    result.setdefault("extra", {})["span_id"] = row["span_id"]
                begin = started.get(call_key)
                result.setdefault("extra", {}).update(
                    timing_extra(
                        begin.isoformat() if begin else None,
                        row["timestamp"].isoformat(),
                        _total_ms(row),
                    )
                )
                step.setdefault("observation", {"results": []})["results"].append(result)
        elif kind == "AGENT_TRANSFER":
            # The transfer row sits on the invocation's root span, not the agent's.
            step = last_in_invocation.get(row["invocation_id"]) or agent_step(row)
            step["extra"]["transfer"] = {
                "from": content.get("from_agent"),
                "to": content.get("to_agent"),
            }
        elif (
            kind in _INVOCATION_ERRORS and row["invocation_id"] not in failed_invocations
        ):
            failed_invocations.add(row["invocation_id"])
            error = row.get("error_message") or kind
            add(row, "system", error)["extra"]["error"] = error

    if not steps:
        raise ValueError("agent_events: no foldable rows")
    _place_in_nodes(steps, nodes, routes)
    _stop_reasons(steps)
    pricing_meta = _price(steps, prices)
    agent: dict[str, Any] = {
        "name": agent_name or _root_agent(rows[0]),
        "version": "unknown",
    }
    if model := next(iter(models.values()), None):
        agent["model_name"] = model
    doc: dict[str, Any] = {
        "schema_version": ATIF_SCHEMA_VERSION,
        "session_id": rows[0]["session_id"],
        "agent": agent,
        "steps": steps,
        "final_metrics": final_metrics(steps, pricing=pricing_meta),
    }
    doc_extra: dict[str, Any] = {}
    if shared:
        doc_extra["request_shared"] = shared
    if losses:
        doc_extra["losses"] = sorted(losses)
    if doc_extra:
        doc["extra"] = doc_extra
    return doc


def _adk(attrs: Mapping[str, Any]) -> Mapping[str, Any]:
    adk = attrs.get("adk")
    return adk if isinstance(adk, Mapping) else {}


def _node_name(path: str) -> str:
    return path.rsplit("/", 1)[-1].split("@", 1)[0]


def _node_of(row: Mapping[str, Any]) -> str | None:
    node: Any = _adk(row["attributes"]).get("node")
    path = node.get("path") if isinstance(node, Mapping) else None
    return path if isinstance(path, str) and path else None


def _node_paths(rows: list[dict[str, Any]]) -> dict[tuple[Any, str], str | None]:
    """(invocation, node name) -> the `adk.node` path (ADK 2.0 workflow) seen for it.

    The plugin writes `adk.node` only on rows made from an ADK event (a node's output, its
    first observation), not on its model and tool rows, so those steps join by the name
    that ends the path (`flow@1/billing@1` is `billing`). A name with more than one path in
    an invocation (a loop, or the same name under another parent) is None: a step is left
    without a node rather than put in the wrong one.
    """
    out: dict[tuple[Any, str], str | None] = {}
    for r in rows:
        if path := _node_of(r):
            key = (r["invocation_id"], _node_name(path))
            out[key] = path if out.get(key, path) == path else None
    return out


def _set_node_extra(extra: dict[str, Any], path: str) -> str:
    name = _node_name(path)
    extra["node"] = name
    extra["node_path"] = path
    run = path.rsplit("/", 1)[-1].partition("@")[2]
    if run.isascii() and run.isdigit():
        extra["node_run"] = int(run)
    return name


def _place_in_nodes(
    steps: list[dict[str, Any]],
    nodes: Mapping[tuple[Any, str], str | None],
    routes: list[tuple[dict[str, Any], Any]],
) -> None:
    """Set `extra.node` (name), `extra.node_path` and `extra.node_run` (the `@N` of the path)
    on the steps of a workflow node, and `extra.route` on a node's last step when its
    output chose a route."""
    last: dict[tuple[Any, str], dict[str, Any]] = {}
    last_by_path: dict[tuple[Any, str], dict[str, Any]] = {}
    for step in steps:
        extra = step["extra"]
        inv_id = extra.get("invocation_id")
        existing_path = extra.get("node_path")
        existing_node = extra.get("node")
        if existing_path and existing_node:
            last_by_path[inv_id, existing_path] = step
            last[inv_id, existing_node] = step
            continue
        agent: str | None = (extra.get("span") or {}).get("agent")
        path = nodes.get((inv_id, agent)) if agent else None
        if not agent or not path:
            continue
        _set_node_extra(extra, path)
        last_by_path[inv_id, path] = step
        last[inv_id, agent] = step
    for row, route in routes:
        path = _node_of(row)
        if not path or not isinstance(route, str | int | bool | list):
            continue
        name = _node_name(path)
        step = last_by_path.get((row["invocation_id"], path)) or last.get(
            (row["invocation_id"], name)
        )
        if step is not None:
            step["extra"]["route"] = {"from": name, "to": route}


def _total_ms(row: Mapping[str, Any]) -> int | None:
    latency = _json(row.get("latency_ms"))
    value = latency.get("total_ms") if isinstance(latency, Mapping) else None
    if isinstance(value, int) and not isinstance(value, bool):
        return max(0, value)
    return None


def _model_call(
    step: dict[str, Any],
    request: dict[str, Any] | None,
    response: dict[str, Any],
    shared: dict[str, dict[str, Any]],
    texts: Mapping[tuple[str, str], Any],
) -> None:
    """Add the call's times and what it was asked to the model step."""
    extra = step["extra"]
    begin = request["timestamp"].isoformat() if request else None
    extra.update(
        timing_extra(begin, response["timestamp"].isoformat(), _total_ms(response))
    )
    if request and (detail := _request_detail(request, shared, texts)):
        extra["request"] = detail


def _fingerprinted_texts(rows: list[dict[str, Any]]) -> dict[tuple[str, str], Any]:
    """The BigQuery read sends a system text and a tool list once per fingerprint
    (`system_fp`/`system_text`, `tools_fp`/`tools_json`): fingerprint -> text."""
    out: dict[tuple[str, str], Any] = {}
    for r in rows:
        if r.get("system_fp") and isinstance(r.get("system_text"), str):
            out["s", str(r["system_fp"])] = r["system_text"]
        if r.get("tools_fp") and isinstance(r.get("tools_json"), str):
            tools = _json(r["tools_json"])
            if isinstance(tools, list):
                out["t", str(r["tools_fp"])] = tools
    return out


def _request_detail(
    row: Mapping[str, Any],
    shared: dict[str, dict[str, Any]],
    texts: Mapping[tuple[str, str], Any],
) -> dict[str, Any] | None:
    """`extra.request` from an LLM_REQUEST row: the system text and the tool names and
    descriptions, from `content.system_prompt` and `attributes.tools` (a local row) or the
    fingerprinted columns (the BigQuery read). Odd shapes give None, never an error."""
    try:
        listed = row["attributes"].get("tools") or texts.get(
            ("t", str(row.get("tools_fp")))
        )
        tools = []
        for t in listed if isinstance(listed, list) else []:
            if isinstance(t, Mapping) and isinstance(t.get("name"), str) and t["name"]:
                desc = t.get("description")
                tools.append((t["name"], desc if isinstance(desc, str) else ""))
        system = row["content"].get("system_prompt") or texts.get(
            ("s", str(row.get("system_fp")))
        )
        return request_extra(system if isinstance(system, str) else None, tools, shared)
    except (TypeError, ValueError, AttributeError, RecursionError):
        return None


def _parse_row(i: int, row: Any) -> tuple[dict[str, Any], bool]:
    """Return the row with parsed columns, and whether it looks like a LangChain row."""
    # A BigQuery Row has keys() and indexing but is not a Mapping.
    if not hasattr(row, "keys"):
        raise ValueError(f"agent_events: row {i} is not an object")
    row = dict(row)
    try:
        timestamp = timestamp_of(row["timestamp"])
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as e:
        raise ValueError(
            f"agent_events: row {i} has a missing or invalid timestamp"
        ) from e
    if not isinstance(row.get("event_type"), str) or not row["event_type"]:
        raise ValueError(f"agent_events: row {i} has no event_type")
    attrs = _json(row.get("attributes"))
    if attrs is None:
        attrs = {}
    elif not isinstance(attrs, dict):
        raise ValueError(
            f"agent_events: row {i} has attributes that are not a JSON object"
        )
    parts = row.get("content_parts") or []
    if not isinstance(parts, list) or not all(isinstance(p, dict) for p in parts):
        raise ValueError(
            f"agent_events: row {i} has content_parts that are not a list of objects"
        )
    raw = _json(row.get("content"))
    # ADK writes some content (AGENT_STARTING's instruction, NODE_OUTPUT) as a non-object JSON value.
    if raw is not None and not isinstance(raw, dict):
        if isinstance(row.get("content"), str) or row["event_type"] == "NODE_OUTPUT":
            raw = {"text_summary": _text(raw)}
        else:
            raise ValueError(
                f"agent_events: row {i} has content that is not a JSON object"
            )
    content = raw or {}
    checked = {
        **{
            c: row.get(c)
            for c in (
                "agent",
                "invocation_id",
                "span_id",
                "parent_span_id",
                "error_message",
            )
        },
        "content.text_summary": content.get("text_summary"),
        "content.tool": content.get("tool"),
        **{f"content_parts[{j}].text": p.get("text") for j, p in enumerate(parts)},
    }
    for name, value in checked.items():
        if value is not None and not isinstance(value, str):
            raise ValueError(f"agent_events: row {i} has a non-string {name}")
    langchain = "usage" in attrs or "langgraph" in attrs
    if langchain and not isinstance(attrs.get("tool_name"), str | None):
        raise ValueError(f"agent_events: row {i} has a non-string attributes.tool_name")
    return {
        **row,
        "index": i,
        "timestamp": timestamp,
        "event_type": row["event_type"],
        "event_id": row.get("event_id") or "",
        "invocation_id": row.get("invocation_id"),
        "agent": row.get("agent"),
        "attributes": attrs,
        "content": content,
        "content_null": raw is None,
        "content_parts": parts,
    }, langchain


def _first_requests(rows: list[dict[str, Any]]) -> dict[Any, Any]:
    """Each trace's first LLM_REQUEST messages, the fallback source of the user text."""
    out: dict[Any, Any] = {}
    for r in sorted(rows, key=lambda r: (r["timestamp"], r["index"])):
        if r["event_type"] == "LLM_REQUEST":
            out.setdefault(r.get("trace_id"), r["content"].get("messages"))
    return out


def _langchain_row(r: dict[str, Any], requests: dict[Any, Any]) -> dict[str, Any]:
    """Rewrite a LangChain row into the ADK-shaped row the fold reads."""
    kind, content, attrs = r["event_type"], r["content"], r["attributes"]
    out = {**r, "invocation_id": r.get("trace_id") or r["invocation_id"]}
    if not r.get("parent_span_id"):
        if kind == "CHAIN_ERROR":
            return {**out, "event_type": "INVOCATION_ERROR"}
        # `graph_context()` logs an INVOCATION_STARTING whose data is not the input.
        data = _json(content.get("data"))
        if kind in ("CHAIN_START", "INVOCATION_STARTING") and (
            isinstance(data, dict) and "messages" in data
        ):
            text = _last_human(data["messages"]) or _last_human(
                requests.get(r.get("trace_id"))
            )
            return {
                **out,
                "event_type": "USER_MESSAGE_RECEIVED",
                "content": {"text_summary": text},
                "content_parts": [],
            }
    # Tool rows hang under their node, not the LLM run; one agent step per turn holds them.
    out["parent_span_id"] = None
    if kind == "LLM_RESPONSE":
        usage = attrs.get("usage") if isinstance(attrs.get("usage"), dict) else {}
        meta = attrs.get("usage_metadata")
        details = meta.get("input_token_details") if isinstance(meta, dict) else None
        out_details = meta.get("output_token_details") if isinstance(meta, dict) else None
        out["joined_text"] = _text(content.get("response"))
        out["content"] = {
            **content,
            "usage": {
                "prompt": usage.get("prompt_tokens"),
                "completion": usage.get("completion_tokens"),
                "cached": details.get("cache_read")
                if isinstance(details, dict)
                else None,
                "cache_write": (
                    details.get("cache_creation") or details.get("cache_write")
                )
                if isinstance(details, dict)
                else None,
                "reasoning": out_details.get("reasoning")
                if isinstance(out_details, dict)
                else None,
            },
        }
    elif kind.startswith("TOOL_"):
        out["content"] = content = {**content}
        content["tool"] = content.get("tool") or attrs.get("tool_name")
        if kind == "TOOL_STARTING":
            raw = content.get("input")
            args = raw if isinstance(raw, dict) else _literal(str(raw))
            content["args"] = (
                args if isinstance(args, dict) else {} if raw is None else {"input": raw}
            )
        elif kind == "TOOL_COMPLETED":
            content["result"] = _message_text(content.get("result"))
    return out


def _literal(value: str, *, capped: bool = True) -> Any:
    """The tool input arrives as `str(dict)`, a Python literal rather than JSON."""
    if capped and len(value) > _LITERAL_MAX:
        return None
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        pass
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None


def _message_text(value: Any) -> Any:
    """A tool result arrives as `str(ToolMessage)`; return its `content` when it is one."""
    m = _MESSAGE_CONTENT.match(value) if isinstance(value, str) else None
    # A quoted string is cheap to parse at any size; only a block list needs the cap.
    quoted = m and m.group(1)[0] in "'\""
    content = _literal(m.group(1), capped=not quoted) if m else None
    if isinstance(content, list):
        return _text(content)
    return content if isinstance(content, str) else value


def _last_human(messages: Any) -> str:
    """The text of the last user message, for dict messages (a repr string has no role)."""
    for m in reversed(messages if isinstance(messages, list) else []):
        if isinstance(m, dict) and m.get("role", m.get("type")) in ("user", "human"):
            c = m.get("content")
            if isinstance(c, list):
                c = "\n".join(
                    b["text"] for b in c if isinstance(b, dict) and b.get("text")
                )
            return c if isinstance(c, str) else ""
    return ""


def _terminal_llm_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold streamed LLM_RESPONSE chunks: keep a span's terminal rows; with none, one row
    holding the joined delta text and the last chunk's metrics."""
    by_span: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if r["event_type"] == "LLM_RESPONSE" and r.get("span_id"):
            by_span.setdefault(r["span_id"], []).append(r)
    replace: dict[int, dict[str, Any] | None] = {}
    for chunks in by_span.values():
        terminal = [
            c
            for c in chunks
            if c["attributes"].get("finish_reason")
            or c["attributes"].get("cache_type")
            or "joined_text" in c  # a LangChain row is one whole response
        ]
        if terminal:
            replace.update(
                {id(c): None for c in chunks if all(c is not t for t in terminal)}
            )
            continue
        joined = "".join(_response_text(c["content"].get("response")) for c in chunks)
        replace.update({id(c): None for c in chunks[:-1]})
        replace[id(chunks[-1])] = {**chunks[-1], "joined_text": joined}
    return [r for r in (replace.get(id(r), r) for r in rows) if r is not None]


def timestamp_of(value: Any) -> datetime.datetime:
    if isinstance(value, int | float):
        return datetime.datetime.fromtimestamp(value, datetime.UTC)
    if not isinstance(value, datetime.datetime):
        value = datetime.datetime.fromisoformat(str(value))
    return value if value.tzinfo else value.replace(tzinfo=datetime.UTC)


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _root_agent(row: Mapping[str, Any]) -> str:
    return row["attributes"].get("root_agent_name") or row.get("agent") or "unknown-agent"


def _response_text(response: Any) -> str:
    """Return the text parts of a `format_content` string, dropping call/resp markers.

    A text part that itself contains ` | call: ` (or another prefix) is cut there.
    """
    if not isinstance(response, str):
        return ""
    pieces: list[str] = []
    for piece in response.split(" | "):
        if not pieces or piece.startswith(_PART_PREFIXES) or piece == "other":
            pieces.append(piece)
        else:
            pieces[-1] += " | " + piece  # the text itself held the delimiter
    texts = [
        p.removeprefix("text: '").removesuffix("'")
        for p in pieces
        if p.startswith("text: '")
    ]
    return "\n".join(texts)


def _finish_stop(value: Any) -> str | None:
    """`max_tokens` or `safety` from a row's `finish_reason` (`FinishReason.MAX_TOKENS`)."""
    code = str(value).rsplit(".", 1)[-1].lower() if value else ""
    if code == "max_tokens":
        return code
    return "safety" if code in _SAFETY_FINISHES else None


def _stop_reasons(steps: list[dict[str, Any]]) -> None:
    """Give each agent step that has none a `stop_reason` read from its shape."""
    for step in steps:
        extra = step["extra"]
        if step["source"] != "agent" or "stop_reason" in extra:
            continue
        if extra.get("error"):
            extra["stop_reason"] = "error"
        elif step.get("tool_calls"):
            extra["stop_reason"] = "tool_use"
        elif step["message"]:
            extra["stop_reason"] = "end_turn"


def _day(timestamp: Any) -> datetime.date | None:
    try:
        return timestamp_of(timestamp).astimezone(datetime.UTC).date()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _price(steps: list[dict[str, Any]], prices: Prices | None) -> dict[str, Any] | None:
    """`metrics.cost_usd` of each model step whose model is priced, as an estimate."""
    used: list[Price] = []
    for step in steps:
        m = step.get("metrics")
        rate = (
            prices(step["model_name"], _day(step.get("timestamp")))
            if prices and m and step.get("model_name")
            else None
        )
        if rate and m:
            tok = normalize_usage(
                m,
                dialect="atif1",
                model=step.get("model_name"),
            )
            if tok is None:
                continue
            m["cost_usd"] = price_usage(tok, rate).total_usd
            m.setdefault("extra", {})["cost_source"] = "estimated"
            if rate.provider_source or rate.snapshot_date or rate.skus:
                used.append(rate)
    return pricing_metadata(used)


def _int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def _metrics(
    usage: Any, fallback: Any, *, model: str | None = None
) -> dict[str, Any] | None:
    usage_map = usage if isinstance(usage, Mapping) else {}
    fallback_map = fallback if isinstance(fallback, Mapping) else {}
    tok = normalize_usage(usage_map, dialect="auto", model=model)
    from_primary = tok is not None
    if tok is None:
        tok = normalize_usage(fallback_map, dialect="openai", model=model)
    if tok is None:
        return None

    metrics: dict[str, Any] = {
        "prompt_tokens": tok.total_input,
        "completion_tokens": tok.total_output,
    }
    has_gemini_keys = any(
        _int(usage_map.get(k)) is not None
        for k in (
            "prompt_token_count",
            "promptTokenCount",
            "tool_use_prompt_token_count",
            "toolUsePromptTokenCount",
            "candidates_token_count",
            "candidatesTokenCount",
        )
    )
    if from_primary:
        in_details = usage_map.get("input_token_details")
        prompt_details = usage_map.get("prompt_tokens_details")
        out_details = usage_map.get("output_token_details")
        comp_details = usage_map.get("completion_tokens_details")
        has_cached = (
            any(
                _int(usage_map.get(k)) is not None
                for k in (
                    "cached_content_token_count",
                    "cachedContentTokenCount",
                    "cache_read_input_tokens",
                    "cacheReadInputTokens",
                )
            )
            or (
                isinstance(in_details, Mapping)
                and _int(in_details.get("cache_read")) is not None
            )
            or (
                isinstance(prompt_details, Mapping)
                and _int(prompt_details.get("cached_tokens")) is not None
            )
        )
        has_reasoning = (
            has_gemini_keys
            or any(
                _int(usage_map.get(k)) is not None
                for k in (
                    "thoughts_token_count",
                    "thoughtsTokenCount",
                    "reasoning_tokens",
                    "thinking_tokens",
                    "reasoningTokens",
                )
            )
            or (
                isinstance(out_details, Mapping)
                and _int(out_details.get("reasoning")) is not None
            )
            or (
                isinstance(comp_details, Mapping)
                and _int(comp_details.get("reasoning_tokens")) is not None
            )
        )
    else:
        has_cached = _int(fallback_map.get("cached")) is not None
        has_reasoning = _int(fallback_map.get("reasoning")) is not None

    if has_cached or tok.cache_read > 0:
        metrics["cached_tokens"] = tok.cache_read
    extra: dict[str, Any] = {}
    if has_reasoning and tok.reasoning <= tok.total_output:
        extra["reasoning_tokens"] = tok.reasoning
    if tok.cache_write > 0:
        extra["cache_write_tokens"] = tok.cache_write
    if extra:
        metrics["extra"] = extra
    return metrics


def final_metrics(
    steps: list[dict[str, Any]], *, pricing: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    all_metrics = [s["metrics"] for s in steps if s.get("metrics")]
    out: dict[str, Any] = {
        "total_prompt_tokens": sum(m["prompt_tokens"] for m in all_metrics),
        "total_completion_tokens": sum(m["completion_tokens"] for m in all_metrics),
        "total_cached_tokens": sum(m.get("cached_tokens", 0) for m in all_metrics),
        "total_steps": len(steps),
    }
    extra: dict[str, Any] = {}
    # A total over only some of the steps would read as the whole.
    if all_metrics and all("reasoning_tokens" in m.get("extra", {}) for m in all_metrics):
        extra["total_reasoning_tokens"] = sum(
            m["extra"]["reasoning_tokens"] for m in all_metrics
        )
    if all_metrics and all("cost_usd" in m for m in all_metrics):
        out["total_cost_usd"] = sum(m["cost_usd"] for m in all_metrics)
        extra["cost_source"] = "estimated"
    elif all_metrics:
        models = sorted(
            {
                s.get("model_name") or "unknown"
                for s in steps
                if s.get("metrics") and "cost_usd" not in s["metrics"]
            }
        )
        extra["cost_note"] = "Total cost left out: no price for " + ", ".join(models)
    if pricing and all_metrics:
        extra["pricing"] = dict(pricing)
    if extra:
        out["extra"] = extra
    return out
