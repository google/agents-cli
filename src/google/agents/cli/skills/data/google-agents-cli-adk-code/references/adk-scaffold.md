# ADK scaffold notes

The scaffold procedure, its approval gate and the flags live in the scaffold skill (call the Skill tool with `google-agents-cli-scaffold`) and in `agents-cli scaffold create --help`. This page holds the ADK part: which template, session storage, and which files are yours.

## Templates

| Spec choice | `--template` value | Notes |
|---|---|---|
| ADK Python (recommended) | `adk_python` | The default: `-y` without `--template` picks it. Serves A2A. |
| ADK Go | `adk_go` | Pass `--template adk_go` explicitly. Serves A2A. |
| ADK Java (experimental) | `adk_java` | Cloud Run only; in-memory sessions. Serves A2A. |
| ADK Kotlin (experimental) | `adk_kotlin` | Cloud Run only; in-memory sessions. Serves A2A. |
| ADK TypeScript (experimental) | `adk_ts` | Cloud Run only; in-memory sessions. Serves A2A. |

- `adk` is accepted as an alias for `adk_python`.
- `adk_python` and `adk_go` deploy to Agent Runtime and Cloud Run with `agents-cli deploy`. The experimental Java, Kotlin and TypeScript templates deploy to Cloud Run only and use in-memory sessions (omit `--session-type`).
- On `agent_runtime`, ADK templates manage sessions internally (omit `--session-type`). With `--deployment-target cloud_run`, ask which session storage (`in_memory`, `cloud_sql`, `agent_platform_sessions`) and pass `--session-type`. Recommend `in_memory` for a prototype, or `cloud_sql` when conversations must survive restarts and span instances. Without the flag, `-y` picks `in_memory`, which loses sessions on restart. With `agent_platform_sessions`, local `eval run` uses the managed store too and needs `aiplatform.reasoningEngines` list and create rights. <!-- remove when eval generate honors USE_IN_MEMORY_SESSION -->
- `--adk` is a Python quickstart (`adk_python`, Agent Runtime, prototype, no prompts). For Go use `--template adk_go --prototype --yes`.
- Live or voice agent: there is no template. Scaffold `adk_python`, then convert it (`adk-python-live.md`, section 2).
- `adk_python` ships the BigQuery Agent Analytics hook dormant in `app/agent.py` gated on `BQ_ANALYTICS=on` (`adk-observability.md`); enable it per environment with `agents-cli observability enable --environment <env>`.
- AI Studio instead of Gemini platform: in the generated `.env`, comment the `GOOGLE_*` lines and uncomment `GEMINI_API_KEY`.
- RAG, sandboxes, memory, OAuth, guardrails and triggers aren't templates or flags; they come from recipes (`recipes.md`).

## Python project (`adk_python`)

The agent directory (`app/` unless `--agent-directory` changed it, which may be nested such as `src/my_agent`; the `App` name must match its basename):
- Yours: `agent.py` (`root_agent`, its instruction, `app = App(root_agent=..., name="app")`), `tools.py` (function tools; create it) and `.env`.
- Template: `fast_api_app.py` (`get_fast_api_app(...)`, A2A and reasoning-engine routes) and `app_utils/` (`a2a.py`, `services.py`, `reasoning_engine_adapter.py`).
- `pyproject.toml` depends on `google-adk[gcp,otel-gcp,bigquery-analytics]`. Tests sit in `tests/unit/`, `tests/integration/` and `tests/eval/`; a prototype without a deployment target has no `deployment/terraform/`.
- The template defines its sample tools in `agent.py`. Replace them with your tools in `tools.py`, imported by `agent.py`.
- Keep the `root_agent` and `app` names: `fast_api_app.py` imports both.
- Keep `root_agent`'s `name` in sync with `create_params.root_agent_name` in the manifest. Telemetry reports it as `gen_ai.agent.name`, so renaming it in one place breaks trace lookups by name.
- Add `trigger_sources`, a `/feedback` route or a Live handler to the existing `fast_api_app.py`, keeping its current wiring.

## Go project (`adk_go`)

- Yours: `app/agent.go` (`NewRootAgent(ctx) (agent.Agent, error)`), `app/tools.go` (your tools, same `app` package; create it) and `app/agent_test.go`, which tests the sample tool; rewrite it with your tools.
- Template: `main.go` (launcher wiring), `observability.go`, `appurl.go` (base URL in the A2A card), `sessions/`, and the `Dockerfile`, whose `ENTRYPOINT` picks the sub-launchers per target.
- Eval files live in `eval/`, not `tests/eval/`; load tests in `e2e/load_test/`.

A remote template whose `manifest.yaml` says `language: go` renders on `adk_go`:
- It must use ADK Go v2 (`google.golang.org/adk/v2`); other versions are rejected. Its agent package exports `NewRootAgent(ctx context.Context) (agent.Agent, error)`.
- The project keeps the generated `main.go`, `main_test.go`, `go.mod`, `go.sum` and `Dockerfile`. The template's requirements merge into `go.mod` and `go.sum` (`replace` and `toolchain` directives aren't copied), then `go mod tidy` runs. If Go wasn't installed at create time, run `go mod tidy` once it is.
- A flat template's root `.go` files become the agent directory's package (`app/` by default); in other layouts root `.go` files aren't copied. A shipped Go package replaces the generated one at that path; a replaced `sessions/` must keep the API `main.go` calls (`sessions.NewService(ctx)`).
- The image copies only top-level folders that contain Go code, so files read at runtime belong inside one (or in `go:embed`). It builds with `CGO_ENABLED=0`.
- Deploy sends the values in `.env`: copy the variables from the template's `.env.example`.

## Experimental Java, Kotlin and TypeScript projects

- `adk_java`: edit `src/main/java/com/example/<project>/Agent.java` (keep `Main.java`, `A2AController.java`, `AppInfoController.java` and `./gradlew`). Eval files live in `eval/`. Full layout and API: `adk-java.md`.
- `adk_kotlin`: edit `src/main/kotlin/com/example/<project>/Agent.kt` (keep `Main.kt`, `A2aServer.kt` and `./gradlew`). Eval files live in `eval/`. Full layout and API: `adk-kotlin.md`.
- `adk_ts`: edit `app/agent.ts` (keep `app/server.ts`, `app/load-env.ts` and `dist/` build flow). Eval files live in `eval/`. Full layout and API: `adk-typescript.md`.
