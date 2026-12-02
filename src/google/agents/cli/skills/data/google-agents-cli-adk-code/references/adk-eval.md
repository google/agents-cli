# ADK eval notes

The eval loop, datasets, metrics and the scores gate live in the eval skill (call the Skill tool with `google-agents-cli-eval`). This page holds what differs for an ADK agent.

## `App` name

The `App` name must equal the agent directory's basename: `name="app"` for `app/`, `"my_agent"` for `src/my_agent`. The runner derives the app name from that path, so `name="flight_booking_assistant"` fails eval with "Session not found".

## How eval runs an ADK agent

`agents-cli eval generate` serves the agent over HTTP and drives ADK's `/apps/...` and `/run_sse` routes: Python boots `app/fast_api_app.py` when it exists, else `adk api_server`; Go runs `go run .`; Java and Kotlin run through the shipped Gradle wrapper (`./gradlew`); TypeScript runs its compiled `dist/app/server.js`. `--url` and `--app-name` expect the same route shape on a deployed agent. Eval files are in `tests/eval/` (Python) or `eval/` (Go, Java, Kotlin and TypeScript). Multi-turn eval cases with seeded history are not supported on Java and TypeScript yet (the ADK servers drop seeded events on session create, so `eval generate` fails those cases). Live agents: `adk-python-live.md`, section 11.

## Failures with an ADK cause

| Symptom | Fix |
|---|---|
| `KeyError` on the first turn | A state key the instruction reads isn't initialized. Set it in a `before_agent_callback` or write `{key?}` (`adk-python.md`, sections 1 and 8). |
| Agent skips tools or calls the wrong one | Fix tool docstrings and the instruction. To force one call, use a `before_model_callback`, not `mode="ANY"` in `generate_content_config` (`adk-python.md`, section 12). |
| "Session not found" | `App` name mismatch (above). |
| Old behavior after an edit or an env change, or "Cannot reuse the existing server" | A local server from an interrupted run is still up with the old code and env: `agents-cli run --stop-server`, then rerun. <!-- remove when the CLI stops its server on interrupt --> |
| `Session create failed: 400` "cannot include event actions" | ADK 2.11 servers reject state seeded through an event's `state_delta`. Until the CLI seeds it as session state, give the case its context in the user message. <!-- remove when eval generate seeds state as session state --> |
| A case that stops at a confirmation pause has no final response | Grade it on the tool call in the trace with a code metric. The resume message: `adk-python.md`, section 5. |

## Session store during local eval

Local `eval run` and `eval generate` set `USE_IN_MEMORY_SESSION=false`, so the agent uses its configured session store. With `agent_platform_sessions` that store lists or creates an Agent Runtime instance: a 403 on `aiplatform.reasoningEngines` comes from here. To evaluate on in-memory sessions, run `agents-cli run --start-server "hi"`, then `agents-cli eval run --url http://127.0.0.1:<port it printed> --app-name <agent directory>`, then `agents-cli run --stop-server`. <!-- remove when eval generate honors USE_IN_MEMORY_SESSION -->

## Port an ADK evalset

`agents-cli eval` doesn't read ADK's `*.evalset.json` or `test_config.json`. Write a new dataset file in the eval skill's format (its `references/dataset_schema.md`) and keep the original as it is. For each entry in the evalset's `eval_cases`:

- `eval_id` becomes `eval_case_id`.
- One invocation in `conversation`: its `user_content` becomes `prompt`, and its `final_response` becomes `reference.response` (keep it only for a metric that reads `reference`).
- Several invocations: write `agent_data` with one turn per invocation, holding the `user_content` as a `user` event and the `final_response` as an event whose `author` is the agent's name. The last turn holds only the last `user_content`; the last `final_response` becomes `reference.response`.
- `intermediate_data.tool_uses` has no inference-input field: grade tool use with `multi_turn_tool_use_quality` instead of a fixed call list.
- `session_input.state` becomes `state_delta` on the first event in `agent_data.turns` (`dataset_schema.md`, *Types*); see *Failures* above for ADK 2.11 servers. A single-turn case with state becomes a one-turn `agent_data` whose user event carries it.
- Rebuild `test_config.json` thresholds as the pass bar for the new metrics, agreed with the user.

## Measure tokens and latency

For the cost loop in the eval skill's `references/hillclimb.md`, *Measure tokens and latency*: a fixed set of train inputs, 3 runs each, before and after the change.

- Tokens: start a server with `agents-cli run --start-server "hi"`, then send each input with `agents-cli run -v "<input>"`. Sum `promptTokenCount`, `candidatesTokenCount` and `thoughtsTokenCount` from each model event's `usageMetadata`, and note `cachedContentTokenCount`. Caching and compaction only show on multi-turn sessions: follow up with `agents-cli run -v --session-id <id it printed> "<next turn>"`.
- The server keeps sessions in memory and doesn't reload code: restart it after each code edit (`agents-cli run --stop-server`, then `--start-server`). Stop it before a plain `eval run`, which refuses a server with in-memory sessions; `eval run --url http://127.0.0.1:<port> --app-name <agent directory>` grades against it instead.
- Latency: time those `agents-cli run` calls against the running server, so start-up isn't counted.
