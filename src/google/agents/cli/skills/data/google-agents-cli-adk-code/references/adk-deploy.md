# ADK deploy notes

Target choice, the approval gate, infrastructure, secrets and IAM live in the deploy skill (call the Skill tool with `google-agents-cli-deploy`). This page holds what the ADK templates add.

## What the container serves

ADK Python (`adk_python`): `uvicorn app.fast_api_app:app` on every target. `get_fast_api_app(...)` serves `/run_sse`, `/apps/...` and `/run_live`, and the lifespan mounts A2A under `/a2a/{app_name}`. On Agent Runtime, `attach_reasoning_engine_routes(app)` adds an adapter that builds an `AdkApp` to answer `:streamQuery` and `:query` for the console playground and ADK registration with Gemini. There is no top-level `AdkApp` entrypoint.

ADK Go (`adk_go`): the `main.go` binary serves the ADK API at the root, the card at `/.well-known/agent-card.json` and A2A JSON-RPC at `/a2a/v1/invoke`. On Agent Runtime the `agentengine` sub-launcher is the counterpart of Python's adapter, and there is no `webui`.

ADK Java, Kotlin and TypeScript deploy to Cloud Run only. TypeScript serves the agent card and A2A JSON-RPC under `/a2a/{app_name}`, like Python. Java and Kotlin serve the card at the root and JSON-RPC at `/a2a/remote/v1/message:send`, which accepts only the non-streaming `message/send` method.

## Sessions, artifacts, memory

- Agent Runtime: `app_utils/services.py` starts with in-memory sessions and switches to `VertexAiSessionService` when Agent Runtime injects `GOOGLE_CLOUD_AGENT_ENGINE_ID`. You write no session code.
- Cloud Run and GKE: `app_utils/services.py` builds the session service from the scaffold's session type: in memory (lost on restart), Cloud SQL, or Agent Runtime sessions (`agentengine://{resource_name}`). Change it there, not in `fast_api_app.py`. Pick the type with `--session-type` when the target is added (`scaffold create`, or `scaffold enhance` with `--deployment-target`):
  - `in_memory` (default): a prototype or local dev; lost on instance or pod restart.
  - `cloud_sql`: production. Postgres 15 with IAM auth: a Unix socket volume mount in `service.tf` on Cloud Run, a Cloud SQL proxy sidecar in the pod on GKE.
  - `agent_platform_sessions`: managed sessions on Agent Platform. Local `eval run` then needs `aiplatform.reasoningEngines` list and create rights. <!-- remove when eval generate honors USE_IN_MEMORY_SESSION -->
- Artifacts use `GcsArtifactService` when `LOGS_BUCKET_NAME` is set, else `InMemoryArtifactService`.
- Memory Bank: the scaffold wires no memory service, so `PreloadMemoryTool` and `add_session_to_memory` use in-memory storage on every target. The template serves three paths, and each needs the memory service: `get_fast_api_app(..., memory_service_uri="agentengine://projects/P/locations/L/reasoningEngines/ID")` and the A2A `Runner(..., memory_service=...)` in `fast_api_app.py`, and `AdkApp(..., memory_service_builder=...)` in `app_utils/reasoning_engine_adapter.py`. Build the service once in `app_utils/services.py`, as the session service is. <!-- remove when the template wires a memory service --> On Agent Runtime, build it from the injected `GOOGLE_CLOUD_AGENT_ENGINE_ID` and `GOOGLE_CLOUD_AGENT_ENGINE_LOCATION`; a bare ID takes its region from `GOOGLE_CLOUD_LOCATION`, which the scaffold sets to `global`. Cloud Run and GKE need an Agent Runtime instance too. Each instance has an empty Memory Bank; set `memory_bank_config` through `context_spec` only to choose what it extracts. Full pattern: [cross-session-memory](https://github.com/google/adk-recipes/tree/main/core/python/cross-session-memory).

## Data residency

`GOOGLE_CLOUD_LOCATION` is the model's location, `global` in the scaffold. To keep processing in a region or jurisdiction, set it to the region or to `eu` or `us` in two places: `.env`, which local runs and `agents-cli deploy` read, and the `env` block in `deployment/terraform/*/service.tf`, which Terraform and the CI/CD pipeline deploy. With Agent Runtime sessions on Cloud Run or GKE (`agent_platform_sessions`), Python's `app_utils/services.py` places the session engine at `GOOGLE_CLOUD_AGENT_ENGINE_LOCATION`, else a non-`global` `GOOGLE_CLOUD_LOCATION`, else `us-east1`: set `GOOGLE_CLOUD_AGENT_ENGINE_LOCATION` to the region, since `eu` and `us` aren't regions. <!-- remove when the template places sessions in the deploy region -->

## Agent Runtime class methods

When the manifest's `framework:` is `google-adk`, `agents-cli deploy` declares the ADK `class_methods` contract on the engine. The platform SDK, the console playground and ADK registration with Gemini read it to call the engine. Python takes the list from `AdkApp.register_operations`; Go declares `async_create_session`, `async_get_session`, `async_list_sessions`, `async_delete_session`, `async_stream_query` and `streaming_agent_run_with_events`.

Any other framework value drops the class methods, and with them the console playground and ADK registration. To change the label (`deploy --framework`, plus Terraform's own copy), call the Skill tool with `google-agents-cli-deploy`.

## Event-driven agents

Python adds the routes with `trigger_sources` (`adk-python.md`, section 10); Go starts the `pubsub` or `eventarc` sub-launcher (`adk-go.md`, section 7). Point the deploy skill's Terraform trigger at `/apps/{app_name}/trigger/pubsub` or `/trigger/eventarc`. On Agent Runtime they sit behind the `/api` passthrough. Cloud Run is the simplest target for unauthenticated trigger sources.

## BigQuery remote function

The deploy skill holds the batch-inference contract, the `POST /bq` route and the Terraform (call the Skill tool with `google-agents-cli-deploy`). Fill its `invoke_agent` for ADK Python:

```python
from google.adk.runners import InMemoryRunner
from google.genai import types

from app.agent import app as adk_app  # the ADK App; `app` in fast_api_app.py is FastAPI

runner = InMemoryRunner(app=adk_app)


async def invoke_agent(text: str, user_id: str) -> str:
    session = await runner.session_service.create_session(app_name=adk_app.name, user_id=user_id)
    reply = ""
    async for event in runner.run_async(
        user_id=user_id, session_id=session.id,
        new_message=types.Content(role="user", parts=[types.Part(text=text)]),
    ):
        if event.is_final_response() and event.content and event.content.parts:
            reply = event.content.parts[0].text or ""
    return reply
```

ADK Go has no FastAPI app: build your own mux with `adkrest.NewServer` mounted at `/` (`adk-go.md`, section 7) and three changes:
- Register the handler on a dedicated path such as `mux.HandleFunc("POST /bq", ...)` so it doesn't shadow ADK's POST routes.
- The generated `Dockerfile` copies named directories only. Add `COPY <pkg>/ ./<pkg>/` for each new package, or the build fails with `package <mod>/<pkg> is not in std`.
- Your mux replaces the launcher, so `webui` and the keyword CLI go away. Mount `server/adka2a` and `server/agentengine` on the same mux if you need A2A or Agent Runtime.

## Live agents

- Cloud Run: deploy with `--timeout 3600` so a session outlives the 300-second default.
- Cloud Run and Agent Runtime: `--min-instances 1`, so the first caller after idle doesn't hear a cold start. GKE sizes pods in Terraform.
- Every target serves `/run_live`; URL shapes and session caps are in `adk-python-live.md`, sections 8 and 9.

## Testing a deployed ADK agent

`agents-cli run --url <url> --mode adk "prompt"` uses the ADK streaming API (`/run_sse`, or `:streamQuery` on Agent Runtime); `--mode adk_live` uses `/run_live`. Agent Runtime URLs are detected, and `-v` prints full event payloads. By hand, check health with `GET /list-apps` (`/` returns 404 on Kotlin), create the session first (`POST /apps/{app}/users/{user}/sessions`), then post camelCase `appName`, `userId`, `sessionId` and `newMessage` to `/run_sse` (Go, Java and TypeScript read only camelCase; Python and Kotlin accept both; a body like `{"message": ...}` returns `422 Field required`).
