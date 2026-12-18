# Eval dataset schema

- [Two kinds of dataset](#two-kinds-of-dataset)
- [Dataset identity and native evalsets](#dataset-identity-and-native-evalsets)
- [Types](#types)
- [Single-turn case](#single-turn-case)
- [Multi-turn and multi-agent case](#multi-turn-and-multi-agent-case)
- [Per-case session ID and initial state](#per-case-session-id-and-initial-state)
- [Per-case rubrics](#per-case-rubrics)
- [Common mistakes](#common-mistakes)

The format is the Gemini platform eval SDK's `EvaluationDataset`. The authoritative definitions are in [`types/evals.py`](https://github.com/googleapis/python-aiplatform/blob/main/agentplatform/_genai/types/evals.py) and [`types/common.py`](https://github.com/googleapis/python-aiplatform/blob/main/agentplatform/_genai/types/common.py).

## Two kinds of dataset

- Inference input, for `eval generate` and `eval run`: each case has either a top-level `prompt` (one user message), or `agent_data` whose turns end with a user message (prior turns are history; the agent answers the last one). You write these.
- Grading input, for `eval grade`: complete traces with the agent's replies and tool calls. `eval generate` writes these; you don't.

`eval generate` runs each case in a new session, all under one fixed user ID (`eval-cli-user`), several cases at a time (`--concurrency`). So user-scoped state (ADK: `user:` keys), memory and per-user files one case writes are visible to the others. Keep cases independent of that, and test memory across sessions in its own dataset run with `--concurrency 1`.

## Dataset identity and native evalsets

`eval run`, `eval generate`, and `eval dataset list` / `show` read two JSON layouts natively:

1. **Standard `eval_cases` JSON** (below): optional top-level `dataset_id` (or `id`) sets the URL-safe ID, `name` sets the display name shown in Command Center and `eval dataset list`, and `description` describes the suite. If `dataset_id` is omitted, a URL-safe `name` or the filename stem becomes the ID.
2. **Native `*.evalset.json`**: top-level `eval_set_id` (URL-safe ID), optional display `name` and `description`, and `eval_cases[]` where each case has:
   - `eval_id`: case ID
   - `conversation[]`: ordered turns, each with `user_content`, optional `invocation_id`, optional `final_response` (reference answer), optional `intermediate_data` (`tool_uses: [{"name", "args"}]` or `invocation_events`), and optional `rubrics` (`{"rubric_id", "rubric_content": {"text_property": "..."}}`)
   - optional `session_input` (`app_name`, `user_id`, `session_id`, `state`) and `final_session_state`
   - `conversation_scenario` (LLM text user simulator) runs over HTTP `/run_sse` (refused only with `--replay history`); `user_simulator_config.type: llm_audio` needs ADK's in-process evaluator.

```json
{
  "eval_set_id": "support_suite",
  "name": "Support Voice Suite",
  "description": "Core single- and multi-turn support checks.",
  "eval_cases": [
    {
      "eval_id": "lookup_order",
      "conversation": [
        {
          "invocation_id": "turn_0",
          "user_content": {"role": "user", "parts": [{"text": "Where is order 42?"}]},
          "final_response": {"role": "model", "parts": [{"text": "Order 42 shipped yesterday."}]},
          "intermediate_data": {"tool_uses": [{"name": "get_order", "args": {"order_id": "42"}}]}
        }
      ]
    }
  ]
}
```

Verify discovery and canonical IDs with `agents-cli eval dataset list` and `agents-cli eval dataset show <dataset_id>`.

### Dataset discovery paths

By default, `eval dataset list` / `show` and Agent Command Center discover datasets in these locations (skipping `.git`, `.venv`, `node_modules`, `artifacts`, `.adk`, `.agents-cli`, and build caches):

- All `*.json` files recursively under `tests/eval/datasets/` and `eval/datasets/` (supports nested `tests/eval/datasets/<agent>/*.json`).
- Nested dataset `*.json` files recursively under `evals/` and `eval/` (such as `evals/<agent>/dataset.json`). Plain `*.json` files there must contain a top-level cases key (`eval_cases`, `evalCases`, `cases`, or `test_cases`); non-dataset configs or result files like `test_config.json`, `session_input.json`, or commented `tsconfig.json` are silently ignored.
- All `*.evalset.json` and `*.test.json` files at the repo root and recursively under `<agent_directory>/`, `tests/`, `eval/`, `evals/`, `eval_sets/`, and `test_files/`.

To configure extra dataset directories for both CLI and Agent Command Center, set `eval.dataset_dirs` (repo-relative paths) in `.agents-cli/manifest.yaml` (or `[tool.agents-cli.eval] dataset_dirs` in legacy `pyproject.toml`). You can also pass repeatable `--dataset-dir <path>` flags to `agents-cli eval dataset list` and `agents-cli eval dataset show` (relative paths are resolved against the current working directory).

## Types

```
EvaluationDataset
└── eval_cases: list[EvalCase]

EvalCase
├── eval_case_id: str
├── prompt: Content                       # single-turn user query
├── responses: list[ResponseCandidate]    # single-turn model response(s)
├── reference: ResponseCandidate          # ground truth, for final_response_match
├── context: str | Content                # source text, for grounding
├── agent_data: AgentData                 # multi-turn trajectory
├── session: Session                      # optional session_id, state, user_id, app_name
├── session_id: str                       # top-level shorthand for session.session_id
├── initial_state: dict[str, Any]         # top-level shorthand for session.state
├── rubric_groups: dict[str, RubricGroup] # per-case rubrics
└── (extra fields allowed)                # for custom metrics

Session
├── session_id: str                       # fixed session ID (POST .../sessions body)
├── state: dict[str, Any]                 # initial session state
├── user_id: str                          # overrides default eval-cli-user
└── app_name: str                         # ADK app name hint

ResponseCandidate
└── response: Content

AgentData
├── agents: dict[str, AgentConfig]
└── turns: list[ConversationTurn]

ConversationTurn
├── turn_index: int                       # 0-based
└── events: list[AgentEvent]

AgentEvent
├── author: str                           # "user", an agent id, or "tool"
├── content: Content
└── state_delta: dict[str, Any]           # session state to seed
```

In inference input, `eval generate` seeds every event's `state_delta` into the case's new session before it sends the last user message, so instructions and tools that read session state see it (on ADK, a `{key}` in the instruction). Put state on the first event of `agent_data.turns`; a single-turn case that needs state uses a one-turn `agent_data` whose user event carries `state_delta`, not `prompt`. On ADK, check the framework skill's eval notes first: ADK 2.11 servers reject seeded state. <!-- remove when eval generate seeds state as session state -->

`responses` and `reference` wrap a `Content` in a `ResponseCandidate`: `"reference": {"response": {"role": "model", "parts": [...]}}`. `prompt` and event `content` are bare `Content`.

## Single-turn case

```json
{
  "eval_cases": [
    {
      "eval_case_id": "capital_of_france",
      "prompt": {"role": "user", "parts": [{"text": "What is the capital of France?"}]},
      "reference": {"response": {"role": "model", "parts": [{"text": "Paris"}]}}
    }
  ]
}
```

`eval generate` fills `responses`. Add `reference` only for `final_response_match` or a judge that reads it.

## Multi-turn and multi-agent case

`agents` declares every participant; `turns` is the conversation in order. For one agent, keep one entry in `agents`.

```json
{
  "eval_cases": [
    {
      "eval_case_id": "flight_booking_via_specialist",
      "agent_data": {
        "agents": {
          "router": {"agent_id": "router", "instruction": "Route requests to the right specialist."},
          "flight_bot": {"agent_id": "flight_bot", "instruction": "Search and book flights."}
        },
        "turns": [
          {
            "turn_index": 0,
            "events": [
              {"author": "user", "content": {"parts": [{"text": "Book a flight to NYC"}]}},
              {"author": "router", "content": {"parts": [{"text": "Routing to flight_bot."}]}}
            ]
          },
          {
            "turn_index": 1,
            "events": [
              {"author": "flight_bot", "content": {"parts": [{"function_call": {"name": "search_flights", "args": {"destination": "NYC"}}}]}},
              {"author": "flight_bot", "content": {"parts": [{"function_response": {"name": "search_flights", "response": {"id": "AA123", "price": 320}}}]}},
              {"author": "flight_bot", "content": {"parts": [{"text": "Found AA123 to NYC for $320."}]}}
            ]
          }
        ]
      }
    }
  ]
}
```

As inference input, end `turns` on a user event.

## Per-case session ID and initial state

Set an explicit session ID or seed initial session state on any case when the agent keys state off `ctx.session.id` or reads session state keys at turn 0. Three forms are accepted and normalized into `session`:

1. Top-level shorthand: `session_id` (non-empty string) and `initial_state` (JSON object).
2. Canonical object: `session: {"session_id", "state", "user_id", "app_name"}`.
3. ADK alias: `session_input` (or `sessionInput`).

When multiple forms appear on the same case, `session.*` takes precedence over `session_input.*`, which takes precedence over top-level `session_id` and `initial_state` (state keys merge with the same precedence).

```json
{
  "eval_cases": [
    {
      "eval_case_id": "claim_status_lookup",
      "session_id": "claim-2026-0042",
      "initial_state": {"claim_id": "CLM-42", "tier": "priority"},
      "prompt": {"role": "user", "parts": [{"text": "What is the status of my claim?"}]}
    },
    {
      "eval_case_id": "claim_with_user",
      "session": {
        "session_id": "claim-2026-0099",
        "user_id": "adjuster-7",
        "app_name": "claims_app",
        "state": {"claim_id": "CLM-99"}
      },
      "prompt": {"role": "user", "parts": [{"text": "Summarize claim CLM-99."}]}
    }
  ]
}
```

When `session_id` is set, `eval run` and `eval generate` create the session via `POST /apps/{app}/users/{user}/sessions` with `{"session_id": ..., "state": ..., "events": ...}` (values containing `/`, `\`, or control characters, or equal to `.` or `..`, are rejected). `agents-cli` never deletes existing sessions on the server:

- When `session_id` is set without `user_id`, `agents-cli` scopes `user_id` per run, case, trial, and retry so `ctx.session.id` matches the requested ID while multi-trial runs stay parallel and re-runs never collide with existing sessions.
- When both `user_id` and `session_id` are set, both are sent verbatim; if that session already exists on the server, HTTP 409 fails the case clearly without deleting server state.

## Per-case rubrics

`rubric_groups` attaches criteria to one case. A managed rubric metric grades each rubric pass or fail, and the score is the fraction passed. Write them on the inference dataset; `eval generate` carries them onto the trace.

```json
{
  "eval_case_id": "booking_confirmation",
  "prompt": {"role": "user", "parts": [{"text": "Book my flight to Paris."}]},
  "rubric_groups": {
    "booking_rubrics": {
      "rubrics": [
        {"rubric_id": "confirmation_check", "content": {"property": {"description": "The model must confirm the booking and provide a reference number."}}}
      ]
    }
  }
}
```

List the metric in `metrics_to_run`. With more than one group per case, select one with `rubric_group_key` (`metrics-guide.md`, *Built-in metric parameters*). Results carry `rubric_verdicts` per metric.

Which metrics read `rubric_groups`:
- Single-turn managed rubric metrics, such as `final_response_quality`, grade them. They return a 400 on a case with 2 or more turns.
- `multi_turn_task_success`, `multi_turn_trajectory_quality` and `multi_turn_tool_use_quality` accept multi-turn cases but ignore `rubric_groups` (`multi_turn_task_success` accepts the key and grades its own rubrics).
- The scaffolded `custom_response_quality` judge ignores them.
- On a multi-turn case, only a local code metric that reads `instance['rubric_groups']` grades them (`metrics-guide.md`, *Code metrics*, has one).

Service constraints:
- A key missing from the case: 400 `rubric_group_key '<name>' not found in instance.rubric_groups`.
- Several groups and no key: 400 `Multiple rubric groups provided in instance but no rubric_group_key specified in metric spec`.
- Metrics apply to every case, so keep single-turn and multi-turn cases in separate dataset and config pairs.

## Common mistakes

| Mistake | Fix |
|---|---|
| `role="assistant"` | `role="model"` |
| Missing `turn_index` | Sequential, 0-based |
| Tool output as text | Wrap it in a `function_response` part |
| `prompt` for a multi-turn case | `agent_data` with the turns |
| `prompt` and `agent_data` in one case | One or the other |
