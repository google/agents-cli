# ADK Python graph Workflow API

Requires `google-adk >= 2.0.0` and Python >= 3.11. Use a `Workflow` for chains, fan-out, loops, routing, per-node retries and HITL pauses; it replaces the deprecated `SequentialAgent`, `ParallelAgent` and `LoopAgent`. A `Workflow` also runs as a Live agent when its stages use a Live model (`adk-python-live.md`). Docs: https://adk.dev/workflows/index.md, https://adk.dev/graphs/routes/index.md, https://adk.dev/graphs/human-input/index.md.

## Contents

1. Workflow and nodes
2. Function nodes
3. Edges and routing
4. LLM agent nodes
5. Parallelism
6. Human in the loop
7. Context, state, dynamic nodes
8. Retries and validation

## 1. Workflow and nodes

```python
from google.adk.workflow import Workflow

def greet(node_input: str) -> str:
  return f"Hello, {node_input}!"

root_agent = Workflow(
    name="greeter",
    edges=[('START', greet)],
    # Optional: input_schema, output_schema, state_schema (Pydantic models),
    # rerun_on_resume=True, max_concurrency=None, retry_config=None,
    # timeout=None (seconds), wait_for_output=False
)
```

Put functions, agents, tools, `BaseNode` subclasses and other `Workflow`s straight into edges; ADK wraps them. Only an `LlmAgent` node defaults to `rerun_on_resume=True`.

## 2. Function nodes

Parameters resolve by name: `ctx` is the `Context`, `node_input` is the predecessor's output, any other name reads `ctx.state[name]`. Dict inputs are converted to the Pydantic type in the hint, including `list[Model]` and `dict[str, Model]`.

```python
from typing import Any

from google.adk.agents.context import Context
from google.adk.events.event import Event

def classify(ctx: Context, node_input: Any, user_name: str):
  if "urgent" in str(node_input):
    return Event(output=node_input, route="urgent")
  return Event(output=node_input, route="normal", state={"processed": True})
```

Return values: a value becomes `Event(output=value)` and triggers successors; `None` emits nothing; an `Event` is used as is; a generator yields events.

Rules that bite:
- Emit at most one output per node run: a second `Event(output=...)` raises `ValueError`.
- A generator node's `return value` is dropped. Yield the output instead.
- `{node_input}` in an LLM node's instruction is read as a missing state key and raises `KeyError`. The node input reaches the agent as its user message.
- An LLM node runs `single_turn` with `include_contents="none"` by default, so it sees only its input. An explicit `mode="chat"` agent can only follow `START`.

`node_input` type by predecessor: `START` gives `types.Content` unless `input_schema` is set; an `LlmAgent` gives `types.Content`, or a `dict` with `output_schema`; a `JoinNode` gives `dict` keyed by predecessor name; a parallel worker gives a `list`.

```python
from google.adk.workflow import node, FunctionNode, RetryConfig

@node(name="custom", rerun_on_resume=True)
async def my_async(node_input: str) -> str:
  return node_input

fn = FunctionNode(
    func=my_func,               # keyword-only
    retry_config=RetryConfig(max_attempts=3),
    timeout=30.0,
    parameter_binding='state',  # or 'node_input'
)
```

## 3. Edges and routing

```python
from google.adk.workflow import JoinNode

edges = [('START', a), (a, b), (b, c)]                     # chain

edges = [
    ('START', classifier),
    (classifier, success_handler, "success"),               # route value
    (classifier, error_handler, "error"),
    (classifier, fallback_handler, '__DEFAULT__'),           # no route matched
]

join = JoinNode(name="merge")
edges = [('START', (branch_a, branch_b)), ((branch_a, branch_b), join), (join, final)]
# join output: {"branch_a": ..., "branch_b": ...}

edges = [('START', process), (process, check),
         (check, process, "continue"), (check, finish, "exit")]  # loops need a routed edge
```

Route values are `str`, `bool` or `int`. `Event(output=x, route=["a", "b"])` fans out to several routes; `(node, target, ["x", "y"])` matches either.

## 4. LLM agent nodes

```python
from google.adk.agents import LlmAgent
from pydantic import BaseModel

class DraftOutput(BaseModel):
  title: str
  content: str

writer = LlmAgent(
    name="writer",
    model="gemini-4-hydrogen",
    instruction="Write a draft based on the user's request.",
    output_schema=DraftOutput,
    output_key="draft",
)
agent = Workflow(name="pipeline", edges=[('START', writer), (writer, process_draft)])
```

Set `output_schema` on every LLM node (a node with tools that keeps calling them instead of answering: `adk-python.md`, section 1). Without it the output is `types.Content`, which breaks typed function nodes and fails to serialize through a `JoinNode` or a database session. Type node I/O with Pydantic models rather than raw dicts for the same reason.

`event.output` is internal; only the message (`event.content`) renders in the web UI. A function node with a user-facing result yields both:

```python
def final_output(node_input: str):
  yield Event(message=node_input)
  yield Event(output=node_input)
```

## 5. Parallelism

```python
@node(parallel_worker=True)
def process_item(node_input: int) -> int:
  return node_input * 2  # [1, 2, 3] -> [2, 4, 6], order kept
```

A parallel worker takes a list, runs one copy per item (named `{name}@{index}`) and outputs a list. An LLM agent works the same way, one model call per item:

```python
summarize_each = node(summarizer, parallel_worker=True, max_parallel_workers=4)
```

`max_parallel_workers` caps how many items run at once (unset means no cap) and needs `parallel_worker=True`. Set `output_schema` on the agent so each item's output stays typed (section 4). For different branches, fan out to a tuple and converge on a `JoinNode` (section 3).

## 6. Human in the loop

Resumability is enabled on the `App` (`adk-python.md`, section 5). Inside a workflow a node yields `RequestInput` and reads replies from `ctx.resume_inputs`, keyed by `interrupt_id`:

```python
from google.adk.events.request_input import RequestInput

async def multi_step(ctx: Context, node_input: str):
  if "ask_name" not in ctx.resume_inputs:
    yield RequestInput(interrupt_id="ask_name", message="Name?")
    return
  yield Event(output={"name": ctx.resume_inputs["ask_name"]})
```

- `rerun_on_resume=False` (function default): the reply becomes the node's output.
- `rerun_on_resume=True` (LLM default): the node reruns with `ctx.resume_inputs` filled.
- In a loop, make the id unique per iteration (`f"review_{count}"`) or the node restarts forever.
- A tool in the edges with `require_confirmation` (section 4 of `adk-python.md`) pauses with a `RequestInput` (2.11). Resume it with a `ToolConfirmation` reply such as `{"confirmed": true}`.

## 7. Context, state, dynamic nodes

`Context` exposes `state`, `session`, `node_path`, `run_id`, `attempt_count` (1-based), `resume_inputs`, `interrupt_ids`, and settable `output` and `route`.

Write state through the event (`Event(output=x, state={"key": x})`), which is persisted and replayable. Assigning `ctx.state[...]` is a side effect that can be lost on replay. `Event.output` must be JSON-serializable; Pydantic outputs are dumped with `model_dump()`, so `ctx.state.get(key)` returns a dict: rebuild with `MyModel(**data)`.

Schedule nodes at run time. This loop runs the items one after another; for concurrency use a parallel worker (section 5):

```python
async def orchestrator(ctx: Context, node_input: list) -> list:
  # Sequential: each run_node is awaited before the next starts
  return [await ctx.run_node(process_item, node_input=item) for item in node_input]
```

The calling node needs `rerun_on_resume=True`. `use_as_output=True` makes the child's output the node's output.

Custom nodes: subclass `Node` and implement `run_node_impl(*, ctx, node_input)` as an async generator, or subclass `BaseNode` and implement `_run_impl`.

## 8. Retries and validation

`RetryConfig` takes `max_attempts` (`None` means 5; 1 means no retry), `initial_delay` (1.0), `max_delay` (60.0), `backoff_factor` (2.0), `jitter` (1.0) and `exceptions` (types to retry; `None` retries all). The graph is validated when built: every cycle needs a routed edge, and a node takes at most one `__DEFAULT__` route.

Imports: `Workflow`, `Edge`, `FunctionNode`, `JoinNode`, `BaseNode`, `START`, `Node`, `node`, `RetryConfig`, `NodeTimeoutError` and `DEFAULT_ROUTE` all come from `google.adk.workflow`.

Unit-test the graph's deterministic parts with `InMemoryRunner(app=App(name=..., root_agent=workflow))` and assert on `event.output`; grade LLM behavior with eval.
