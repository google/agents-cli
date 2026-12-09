# ADK Python API

Checked against `google-adk` 2.11.0, the version the scaffold lock pins. Items marked 2.x are newer than most training data.

## Contents

1. Agents and composition
2. Delegation and task mode (2.x)
3. Models
4. Tools
5. Human in the loop
6. State, sessions, artifacts, memory
7. Cost levers
8. Callbacks and plugins
9. A2A and A2UI
10. Event-driven agents
11. Managed agents (2.4+)
12. Forcing a tool call

## 1. Agents and composition

`Agent` is an alias of `LlmAgent` (`google.adk.agents`). A parent reads a sub-agent's `description` to decide whether to delegate.

- `{key}` in an instruction reads session state and raises `KeyError` when the key is missing; `{key?}` substitutes an empty string. Initialize required keys in a `before_agent_callback` (section 8). For literal braces write `\{key}` or `${key}` (2.10+, kept as written, backslash included); `{{key}}` still substitutes.
- `output_schema=MyModel` (Pydantic) works alongside `tools`. A `gemini-*` model on Gemini platform enforces the schema natively; elsewhere ADK adds a `set_model_response` tool for the final answer. `ctx.state[output_key]` then holds a dict. If the model keeps calling its tool instead of answering, stop tool calls once the tool results it needs are in the request (a `before_model_callback` that sets `tool_config` to `mode="NONE"`, as section 12 sets `"ANY"`), or split the tool step and the typed answer into two agents.
- Rules that steer the model's decisions (scope, what counts as an answer, what to refuse) belong in its instruction even when a tool, callback or node also checks them; fixed rules go in `static_instruction` (section 7).
- `SequentialAgent`, `ParallelAgent` and `LoopAgent` are deprecated in 2.x in favor of a graph `Workflow` (`adk-python-workflows.md`); start new code on `Workflow`. The edges, with `START` and `JoinNode` from `google.adk.workflow`:
  - chain: `[(START, a), (a, b), (b, c)]`
  - fan-out with join: `[(START, (a, b)), ((a, b), join), (join, c)]`, where `join = JoinNode(name="join")`
  - loop: `[(START, step), (step, check), (check, step, "again"), (check, done, "exit")]`

  Keep the old agents only for an orchestrated block that must sit under an `LlmAgent` as a sub-agent: a `Workflow` can't be an `LlmAgent` sub-agent yet.

An agent instance can have only one parent. Build sub-agents with factory functions and call them: `sub_agents=[create_researcher()]`. A module-level instance reused in two trees raises "agent already has a parent"; passing the function itself raises `ValidationError: Input should be a valid dictionary or instance of BaseAgent`.

## 2. Delegation and task mode (2.x)

- `sub_agents=[...]`: the model transfers control to a sub-agent, chosen by its `description`.
- `AgentTool(agent)` (`from google.adk.tools import AgentTool`): call an agent as a tool; the parent keeps control.
- Task mode: set `mode` on a sub-agent for schema-typed delegation. The coordinator gets a `request_task_{name}` tool; the sub-agent returns typed output through an injected `finish_task` tool.

```python
from pydantic import BaseModel

class ResearchOutput(BaseModel):
    summary: str

researcher = Agent(
    name="researcher",
    model="gemini-4-hydrogen",
    mode="task",                        # 'chat' (default) | 'task' | 'single_turn'
    output_schema=ResearchOutput,
    description="Researches a topic.",  # required for delegation
    instruction="Research the topic, then call finish_task.",
)
coordinator = Agent(name="coordinator", model="gemini-4-hydrogen", sub_agents=[researcher])
```

`task` is multi-turn with structured I/O; `single_turn` runs without a user turn. With no schemas set, the defaults are `goal`/`background` in and `result` out. Task delegation is off inside a graph `Workflow`; there `mode="task"` makes a stage run its own turns until it completes.

## 3. Models

- AI Studio: in `.env`, comment the `GOOGLE_*` lines and set `GEMINI_API_KEY`. Gemini platform: `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `GOOGLE_GENAI_USE_ENTERPRISE=true`.
- The scaffold wraps the model in `Gemini(model=MODEL, retry_options=...)` (`from google.adk.models import Gemini`). A stalled call hangs the turn until the client gives up; bound it with `generate_content_config=types.GenerateContentConfig(http_options=types.HttpOptions(timeout=60_000))` (milliseconds) on the agent. `Gemini(..., client_kwargs={"location": "us-central1"})` pins one agent's region without touching `GOOGLE_CLOUD_LOCATION`.
- Other providers: `LiteLlm` (`google.adk.models.lite_llm`).

## 4. Tools

Put function tools you write in `tools.py` beside `agent.py` and import them there. ADK sends a function tool's docstring to the model; leave `tool_context: ToolContext` out of it.

```python
from google.adk.tools import ToolContext

async def my_tool(query: str, tool_context: ToolContext) -> dict:
    """Looks up records matching the query."""
    if not query.strip():
        return {"status": "error", "message": "The query is empty: ask the user what to look up."}
    tool_context.state["last_query"] = query  # also: actions, save_artifact, search_memory
    return {"status": "success"}
```

Return every failure as a dict like the error branch above: bad input, a missing key or record, an unreachable source, and a search with no hit above its relevance floor (say so; don't return loosely matching text). An exception a tool raises ends the run unless an `on_tool_error_callback` (section 8) returns a dict in its place.

Skills the agent loads at runtime: `SkillToolset(skills=[load_skill_from_dir(path)])` (`from google.adk.tools.skill_toolset import SkillToolset`, `from google.adk.skills import load_skill_from_dir`) gives the model tools to list and load `SKILL.md` folders. Rebinding them mid-session: look it up in the topic index of `recipes.md`.

Built-ins. Import the tool instance, not its module (`from google.adk.tools import load_web_page` gives the module):

```python
from google.adk.tools import google_search
from google.adk.tools import VertexAiSearchTool
from google.adk.tools.load_web_page import load_web_page
from google.adk.code_executors import BuiltInCodeExecutor

search = VertexAiSearchTool(data_store_id="projects/P/locations/L/collections/default_collection/dataStores/DS")
agent = Agent(tools=[load_web_page], code_executor=BuiltInCodeExecutor(), ...)
```

`google_search` is model-internal grounding, not a function tool. On the same agent as function tools it disables automatic function calling for all of them. Put it on its own sub-agent and wrap that in `AgentTool`, as [deep-search](https://github.com/google/adk-recipes/tree/main/core/python/deep-search) does.

Confirmation before a tool runs:

```python
from google.adk.tools import FunctionTool

sensitive_tool = FunctionTool(delete_record, require_confirmation=True)

def needs_approval(amount: float, **kwargs) -> bool:
    return amount > 1000

transfer_tool = FunctionTool(transfer_money, require_confirmation=needs_approval)
```

Auth inside a function tool: `tool_context.request_credential(AuthConfig(...))`, then `tool_context.get_auth_response(AuthConfig(...))`. OAuth user consent: study the matching recipe (`recipes.md`). OpenAPI specs: `OpenAPIToolset` (llms.txt).

MCP needs the `mcp` extra: scaffolded projects ship `google-adk[gcp,otel-gcp,bigquery-analytics]`, so add `mcp` and re-sync.

A local server: `McpToolset(connection_params=StdioConnectionParams(server_params=StdioServerParameters(command=..., args=[...])), tool_filter=[...])`, with `StdioServerParameters` from `mcp`.

```python
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams

# Private Cloud Run MCP server. ID tokens expire in about an hour, so mint one
# per call with header_provider; a static headers dict goes stale.
# The audience is the service root, not /mcp.
from google.auth.transport.requests import Request
from google.oauth2.id_token import fetch_id_token

remote = McpToolset(
    connection_params=StreamableHTTPConnectionParams(url=f"{MCP_SERVER_URL}/mcp"),
    header_provider=lambda ctx: {
        "Authorization": f"Bearer {fetch_id_token(Request(), MCP_SERVER_URL)}"
    },
)
```

MCP paths must be absolute, the agent definition must stay synchronous for deployment, and npm-based servers need Node in the Dockerfile.

## 5. Human in the loop

Pausing a run for user input is a runtime feature. Enable it on the `App`:

```python
from google.adk.apps import App, ResumabilityConfig

app = App(name="app", root_agent=root_agent,
          resumability_config=ResumabilityConfig(is_resumable=True))
```

- Let the model ask: add `request_input` (`from google.adk.tools import request_input`) to `tools`.
- Gate inside a tool: `tool_context.request_confirmation(hint="Approve this transfer?")`, or `FunctionTool(..., require_confirmation=...)`.
- Wait for an external result: wrap the function in `LongRunningFunctionTool(fn)`.
- Read the reply from `ctx.resume_inputs` (on `ToolContext` and `CallbackContext`). Graph workflows use the node form (`adk-python-workflows.md`).
- A client answers a confirmation pause with a user message holding a `FunctionResponse` with the paused call's `id`, `name="adk_request_confirmation"` and `response={"confirmed": True}` (or `False`).

## 6. State, sessions, artifacts, memory

State prefixes: `user:` (across sessions), `app:` (all users), `temp:` (one invocation). The scaffold picks the session service from the deployment target (`adk-deploy.md`).

Roll a session back to before an invocation (restores session state and artifacts, not `user:`/`app:` state):

```python
from google.adk.runners import InMemoryRunner

runner = InMemoryRunner(agent=root_agent, app_name="my_app")
await runner.rewind_async(
    user_id=user_id,
    session_id=session.id,
    rewind_before_invocation_id=invocation_id,
)
```

Artifacts: a `user:` filename prefix on `tool_context.save_artifact` persists across sessions.

Memory Bank (managed cross-session memory). Wiring it into the served app: `adk-deploy.md`, *Sessions, artifacts, memory*. Full setup: [cross-session-memory](https://github.com/google/adk-recipes/tree/main/core/python/cross-session-memory).

```python
from google.adk.agents.callback_context import CallbackContext
from google.adk.tools.preload_memory_tool import PreloadMemoryTool

# PreloadMemoryTool injects memories each turn; LoadMemoryTool lets the model fetch on demand.
root_agent = Agent(
    ...,
    tools=[PreloadMemoryTool()],
    after_agent_callback=generate_memories_callback,
)

async def generate_memories_callback(callback_context: CallbackContext):
    """Sends the session to Memory Bank. add_events_to_memory(events=...) sends a subset."""
    await callback_context.add_session_to_memory()
    return None
```

Local memory: `InMemoryMemoryService` forgets on restart. `SqliteMemoryService` (2.11, `google.adk.memory`) persists to a file: pass `memory_service_uri="sqlite:///memory.db"` to the scaffold's `get_fast_api_app(...)` call, or `--memory_service_uri` to `adk web`. Use Memory Bank in production.

## 7. Cost levers

`App` (`google.adk.apps`) wraps the root agent with app-wide config; keep its name equal to the agent directory (`adk-eval.md`). To run it in code, pass `app=` to `Runner` or `InMemoryRunner` rather than `agent=`, so plugins and app config apply (example in `adk-deploy.md`, BigQuery remote function). Resumability is section 5.

Measure each lever before keeping it: call the Skill tool with `google-agents-cli-eval` and follow its `references/hillclimb.md`, *Cost or latency goal*; count tokens as `adk-eval.md`, *Measure tokens and latency*, shows. Change the model tier only with the user's agreement.

- Implicit caching: Gemini 2.5 and later discount a repeated prompt prefix with no config. A `{key}` in `instruction` whose value changes breaks that prefix.
- `static_instruction` on `Agent`: sent verbatim as the system instruction. Once set, `instruction` moves to a user turn before the latest message, so put fixed rules in `static_instruction` and `{key}` parts in `instruction`.
- `ContextCacheConfig` on `App`: explicit Gemini caches of the system instruction, tools and earlier turns. Not supported on `gemini-4-hydrogen` (which uses implicit caching only, 4,096-token minimum). On models that support it, caching starts on a session's second turn, once the prefix reaches 4,096 tokens on Gemini 3 (2,048 on 2.5). `min_tokens` skips it when the previous prompt was smaller, `ttl_seconds` is the cache lifetime (billed as storage) and `cache_intervals` caps invocations per cache before a refresh. It pays for long static instructions or tool schemas over many turns, not for short prompts, single turns or low traffic. Claude and LiteLLM models use the same config to mark cache breakpoints.
- `EventsCompactionConfig`: `token_threshold` with `event_retention_size` summarizes when a prompt crosses the threshold; `compaction_interval` with `overlap_size` summarizes every N invocations. Each summary calls the root agent's model unless you pass a cheaper `summarizer`, and changes the history, which invalidates the explicit cache.
- Thinking: on Gemini 3 and 4 set `thinking_level`; thinking tokens bill as output. `gemini-4-hydrogen` defaults to `high` and takes `low`, `medium`, `high` or `xhigh` (`minimal` returns HTTP 400). Leave `thinking_budget` to Gemini 2.5: Gemini 3 deprecates it, Gemini 4 rejects it with HTTP 400, and setting both is an error. A `BuiltInPlanner`'s `thinking_config` overrides this one.

```python
from google.adk.apps import App
from google.adk.agents.context_cache_config import ContextCacheConfig

app = App(
    name="app",
    root_agent=root_agent,
    # Explicit caching (Gemini 3 / Claude / LiteLLM; not gemini-4-hydrogen).
    # Gemini 3 caches nothing below 4,096 tokens; raise min_tokens to skip small prompts.
    context_cache_config=ContextCacheConfig(
        min_tokens=4096, ttl_seconds=1800, cache_intervals=10,
    ),
)
```

For sessions that outgrow the context window, use compaction instead of the explicit cache:

```python
from google.adk.apps import App
from google.adk.apps.app import EventsCompactionConfig
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.models import Gemini

app = App(
    name="app",
    root_agent=root_agent,
    # Token-based compaction copes with large pasted inputs better than a turn count.
    events_compaction_config=EventsCompactionConfig(
        token_threshold=32000,
        event_retention_size=5,
        summarizer=LlmEventSummarizer(llm=Gemini(model="gemini-3.5-flash-lite")),  # cheaper flash-lite tier (no Gemini 4 lite model yet)
    ),
)
```

```python
from google.adk.agents import Agent
from google.genai import types

root_agent = Agent(
    name="my_agent",                              # keep the scaffolded root agent name
    model=Gemini(model="gemini-4-hydrogen"),
    static_instruction=FIXED_RULES,               # stable, cacheable prefix
    instruction="The user's plan is {plan?}.",    # per turn, outside the prefix
    generate_content_config=types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_level="low"),
    ),
)
```

## 8. Callbacks and plugins

ADK passes callback arguments by keyword, so the parameter names must match exactly.

```python
from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools import BaseTool, ToolContext
from google.genai import types as genai_types

async def before_agent_callback(callback_context: CallbackContext) -> None:
    callback_context.state["started"] = True

async def after_agent_callback(callback_context: CallbackContext) -> genai_types.Content | None:
    return None  # or Content to replace the agent's output

async def before_model_callback(callback_context: CallbackContext, llm_request: LlmRequest) -> LlmResponse | None:
    return None  # or an LlmResponse to skip the model call

async def after_model_callback(callback_context: CallbackContext, llm_response: LlmResponse) -> LlmResponse | None:
    return None  # or a modified LlmResponse

async def before_tool_callback(tool: BaseTool, args: dict, tool_context: ToolContext) -> dict | None:
    return None  # or a dict used as the tool result, skipping the tool

async def after_tool_callback(tool: BaseTool, args: dict, tool_context: ToolContext, tool_response: dict) -> dict | None:
    return None  # or a modified result
```

Initialize every state key an instruction template reads in `before_agent_callback` (`if key not in callback_context.state: ...`), so the first turn has no `KeyError`.

Guardrails: filter input in `before_model_callback` and output in `after_model_callback`; return an `LlmResponse` to block or replace. Grade them with the `safety` metric.

Plugins apply one hook set to every agent, model call and tool under a `Runner`, and run before agent-level callbacks.

```python
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.apps import App

class MyPlugin(BasePlugin):
    async def before_model_callback(self, *, callback_context, llm_request):
        return None

app = App(name="app", root_agent=root_agent, plugins=[MyPlugin()])
```

`on_model_error_callback(callback_context, llm_request, error)` and `on_tool_error_callback(tool, args, tool_context, error)` also work on an `LlmAgent`; returning `None` lets the error propagate. A plugin's tool hooks name the arguments `tool_args` instead of `args`, and `result` instead of `tool_response` in `after_tool_callback`. Plugin-only hooks: `on_user_message_callback`, `before_run_callback`, `after_run_callback`, `on_event_callback`. Built-ins live in `google.adk.plugins`; `BigQueryAgentAnalyticsPlugin` is in `adk-observability.md`.

## 9. A2A and A2UI

The `adk_python` template already serves A2A; keep the generated wiring. To call a remote A2A agent, use `RemoteA2aAgent(name=..., description=..., agent_card=f"{url}{AGENT_CARD_WELL_KNOWN_PATH}")`, both from `google.adk.agents.remote_a2a_agent`.

A2UI (declarative UI over A2A, public preview, `a2ui-agent-sdk`): https://adk.dev/integrations/a2ui/index.md.

## 10. Event-driven agents

`trigger_sources` adds `/apps/{app}/trigger/pubsub` and `/apps/{app}/trigger/eventarc` to the FastAPI app. They decode base64 and CloudEvents, create one session per event, cap concurrency and retry with backoff. The scaffolded `fast_api_app.py` doesn't pass it; add it to the existing `get_fast_api_app(...)` call:

```python
from google.adk.cli.fast_api import get_fast_api_app

app = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=False,
    trigger_sources=["pubsub", "eventarc"],
)
```

Local equivalent: `adk api_server --trigger_sources "pubsub,eventarc" path/to/agent`. Tune with `ADK_TRIGGER_MAX_CONCURRENT` (default 10), `ADK_TRIGGER_MAX_RETRIES` (3), `ADK_TRIGGER_RETRY_BASE_DELAY` (1.0 s) and `ADK_TRIGGER_RETRY_MAX_DELAY` (30.0 s).

- Trigger sessions are in-memory unless you configure `DatabaseSessionService`. Pub/Sub and Eventarc allow 10 minutes per event.
- Schedules: Cloud Scheduler publishes to a Pub/Sub topic whose push subscription targets the trigger route. No scheduling code.
- Non-GCP sources: `adk api_server --auto_create_session` and the `/run` endpoint.
- How each deployment target exposes these routes: `adk-deploy.md`. Worked example: [ambient-expense-agent](https://github.com/google/adk-recipes/tree/main/core/python/ambient-expense-agent).

## 11. Managed agents (2.4+)

`ManagedAgent` connects to a Google-hosted agent (for example the Antigravity agent) through the Managed Agents API. Reasoning, tools and execution run server-side, so there's no sandbox to run. It is a `BaseAgent`. Wrap it in your ADK agent: with `mode="single_turn"` in an `Agent`'s `sub_agents`, ADK adds it to that agent's tools, and the parent keeps your own tools and fixed steps. It also works as a workflow node or `root_agent`.

```python
from google import genai
from google.adk.agents import Agent, ManagedAgent
from google.adk.tools import google_search

# Creating an agent is a google-genai call; ManagedAgent has no create().
client = genai.Client()
if "researcher" not in {a.id for a in (client.agents.list().agents or [])}:
    client.agents.create(
        id="researcher", base_agent="antigravity-preview-05-2026",
        system_instruction="Answer with fresh, grounded info from the web.",
    )

managed = ManagedAgent(
    name="researcher", agent_id="researcher",
    description="Researches a question on the web and returns a cited answer.",
    environment={"type": "remote"},
    tools=[google_search],  # server-side tools only
    mode="single_turn",  # becomes a tool of the parent
)

root_agent = Agent(
    name="my_agent",  # keep the scaffolded root agent name
    model="gemini-4-hydrogen",
    instruction="Answer account questions with lookup_account. Send open research questions to researcher.",
    tools=[lookup_account],  # your own tools stay in the parent
    sub_agents=[managed],
)
```

- Backends: the Gemini API (`GEMINI_API_KEY`) or Gemini platform (ADC; the API is served only from `global`, which `ManagedAgent` enforces). They behave slightly differently, so test on your target.
- On the `ManagedAgent`, client-side tools (Python callables, `McpToolset`) raise `NotImplementedError`; put them on the parent. ADK built-ins, raw `types.Tool` configs and `RemoteMcpServer` work.
- Agent ids must be unique and can't start with reserved prefixes such as `gemini-` or `google-`.

## 12. Forcing a tool call

A model, especially a thinking one, may answer without calling a tool. Fix the tool docstring and the instruction first. To force a call, set `llm_request.config.tool_config` to `mode="ANY"` with `allowed_function_names` from a `before_model_callback`, and only until that tool's result is in `llm_request.contents`. `ANY` in `generate_content_config` forces a call on every turn, so the agent never gives a final answer. Don't force calls on an agent with `output_schema`: where the schema is enforced natively, the API rejects forced calls with `400 INVALID_ARGUMENT`.
