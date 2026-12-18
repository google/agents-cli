# ADK eval notes

The eval loop, datasets, metrics and the scores gate live in the eval skill (call the Skill tool with `google-agents-cli-eval`). This page holds what differs for an ADK agent.

## `App` name

The `App` name must equal the agent directory's basename: `name="app"` for `app/`, `"my_agent"` for `src/my_agent`. The runner derives the app name from that path, so `name="flight_booking_assistant"` fails eval with "Session not found".

## How eval runs an ADK agent

`agents-cli eval generate` serves the agent over HTTP and drives ADK's `/apps/...` and `/run_sse` routes: Python boots `app/fast_api_app.py` when it exists, else `adk api_server`; Go runs `go run .`; Java and Kotlin run through the shipped Gradle wrapper (`./gradlew`); TypeScript runs its compiled `dist/app/server.js`. `--url` and `--app-name` expect the same route shape on a deployed agent. Eval files are in `tests/eval/` (Python) or `eval/` (Go, Java, Kotlin and TypeScript). Multi-turn eval cases with seeded history are not supported on Java and TypeScript yet (the ADK servers drop seeded events on session create, so `eval generate` fails those cases). Live agents: `adk-python-live.md`, section 11.

### Multi-agent repositories

Local auto-boot (`agents-cli eval run -C .`) boots the manifest's configured `agent_directory` (typically `app/`) or a bare directory holding one Python ADK agent. A repository root with multiple `root_agent` folders (such as `agents/<name>/agent.py` or `acc/<name>/agent.py`) has no unique agent to boot, so `-C .` cannot auto-boot it.

Start `adk api_server` for the parent directory and pass `--url` and `--app-name` (works with both `agents-cli eval run` and `agents-cli eval generate`):

```bash
adk api_server <agents_dir> --port <port>
agents-cli eval run --url http://127.0.0.1:<port> --app-name <name> -d <dataset>
```

When `adk api_server` serves multiple apps, `GET /list-apps` returns more than one name. If `--app-name` is omitted, `--url` matches `GET /list-apps` against local hints (`session_input.app_name` from the dataset, then the project's configured `agent_directory` or bare ADK folder name) and falls back to `app` if hosted. Pass `--app-name <name>` (the agent subfolder's basename) to target the right agent explicitly.

In a bare (unmanifested) repository with no parent `.agents-cli/manifest.yaml` or `[tool.agents-cli]` config in `pyproject.toml`, you can instead auto-boot one agent subfolder directly:

```bash
agents-cli eval run -C agents/<name> -d <dataset>
```

Do not use `-C agents/<name>` inside a manifested repository: project discovery walks up parent folders and boots the parent manifest's configured `agent_directory` instead of `<name>`.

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

## ADK evalsets and `test_config.json`

`agents-cli eval run` reads ADK `*.evalset.json` datasets and a sibling `test_config.json` (`criteria`, `multi_run_config`, `parallelism`) directly in HTTP replay mode (`dataset_schema.md`, *Dataset identity and native evalsets*).

Deferred fields that fail fast in HTTP replay mode:
- `user_simulator_config` (`type: llm_audio`, or `conversation_scenario` under `--replay history`): use default HTTP text simulation, static `conversation` entries, or ADK's in-process evaluator.
- `live_model_config`: use `--mode adk_live --format legacy`.
- Python dotted-path `custom_metrics` in `test_config.json`: define custom metrics in `eval_config.yaml` (`metrics-guide.md`) or run ADK's in-process evaluator.

## Measure tokens and latency

`agents-cli eval run` writes a Run Bundle under `artifacts/runs/<run_id>/` that already records per-case tokens (`usage` in `trajectories/index.jsonl` and `token_usage` in `scores.jsonl`) and per-turn latency (`duration_seconds` and `invocation_duration`) with `--trials 3` for noise checks (`hillclimb.md`, *Measure tokens and latency*).

For ad-hoc single-prompt checks outside `eval run`:

- Tokens: start a server with `agents-cli run --start-server "hi"`, then send each input with `agents-cli run -v "<input>"`. Sum `promptTokenCount`, `candidatesTokenCount` and `thoughtsTokenCount` from each model event's `usageMetadata`, and note `cachedContentTokenCount`. Caching and compaction only show on multi-turn sessions: follow up with `agents-cli run -v --session-id <id it printed> "<next turn>"`.
- The server keeps sessions in memory and doesn't reload code: restart it after each code edit (`agents-cli run --stop-server`, then `--start-server`). Stop it before a plain `eval run`, which refuses a server with in-memory sessions; `eval run --url http://127.0.0.1:<port> --app-name <agent directory>` grades against it instead.
- Latency: time those `agents-cli run` calls against the running server, so start-up isn't counted.
