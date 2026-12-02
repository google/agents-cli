# Observability in this project

What differs from the agents-cli observability defaults in a LangChain project: local tracing, the prompt-response store, debugging and third-party exporters. Follow the lifecycle (tiers, the approval gate, verification, debugging) in the observability skill: call the Skill tool with `google-agents-cli-observability`, and use this page at each step it defers to the framework's skill.

## Wiring

`app/app_utils/telemetry.py`, called from `app/fast_api_app.py`, exports with `CloudTraceSpanExporter` and `CloudLoggingExporter`, from the deprecated `opentelemetry-exporter-gcp-trace` and `-gcp-logging` packages. `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=false` turns Cloud export off on any target; unset means on. Variables and span names: `langchain.md`, *Telemetry*. <!-- remove when the LangChain template moves to OTLP exporters -->

- `service.name` comes from `OTEL_SERVICE_NAME`.
- `service.version` comes from `OTEL_RESOURCE_ATTRIBUTES=service.version=<commit>`, else `COMMIT_SHA`, else `dev`. It lands on spans, not on log rows.
- Prompt-response upload runs only when `LOGS_BUCKET_NAME` is set and `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` is anything but `false` (its default). The code then forces `NO_CONTENT`, so spans and events never carry text.

## Send a marked request

`agents-cli playground` runs `langgraph dev`, which exports nothing and has no `--otel-to-cloud` option. `agents-cli run` runs `scripts/run.py` in process with no telemetry, and rejects `--url`, `--mode`, `--start-server` and `--session-id`. To trace locally, serve the deploy entrypoint and query it with the built-in A2A client:

```bash
uv run uvicorn app.fast_api_app:app --port 8080
# in another shell
AGENTS_CLI_DISABLE_OVERRIDES=1 agents-cli run --url http://127.0.0.1:8080 --mode a2a "telemetry-check-$(date +%s): hi"
```

Port 8080 is what the agent card advertises; for another port, also set `PORT` to it. For a deployed agent, use the same command with `--url <base-url>`, keeping the `AGENTS_CLI_DISABLE_OVERRIDES=1` prefix. <!-- remove when the LangChain overrides accept --otel-to-cloud -->

## Fill the BigQuery store

The template uploads JSONL to GCS and attaches the pointers to the span. `opentelemetry-util-genai` (1.2b0 in the lock) writes the `gen_ai.client.inference.operation.details` log entry only when `OTEL_INSTRUMENTATION_GENAI_EMIT_EVENT=true`, because the template forces `NO_CONTENT`. Nothing sets it, so `completions_view` stays empty.

Before the `infra single-project --apply` that creates the store, add `OTEL_INSTRUMENTATION_GENAI_EMIT_EVENT=true` to the `env` blocks in `deployment/terraform/single-project/service.tf` and `cicd/service.tf`. The observability skill's approval gate still applies: show the plan summary and wait for an explicit yes. <!-- remove when the LangChain template sets OTEL_INSTRUMENTATION_GENAI_EMIT_EVENT -->

With it set:
- Cloud Run and GKE: rows land in `gen_ai_client_inference_operation_details` and `completions_view` reads them.
- Agent Runtime: the sink creates a `gen_ai_client_inference_operation_details` table, but the view reads `aiplatform_googleapis_com_reasoning_engine_stdout`, so it stays empty. Query the new table directly.
- `labels.gen_ai_conversation_id` is the A2A context ID (LangGraph's `thread_id`), and tokens are filled.
- `agent_name` and `service_version` are NULL, so rows group under a NULL agent and a missing `Root agent name` row is expected. To judge a fix, filter on the redeploy time instead of `service_version`.
- The google-genai instrumentor may log the same model call again as `generate_content`. Check one conversation's row count before summing tokens.

<!-- remove when the LangChain template sets OTEL_INSTRUMENTATION_GENAI_EMIT_EVENT and the agent and version labels -->

## Content tiers

- Metadata only: `OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK=none`, as for any Python template.
- Full content in GCS and BigQuery: the Terraform default plus the fix above.
- Text in log events: not available, the code forces `NO_CONTENT`. For the same reason, and because Agent Runtime is degraded, this project can't feed online monitors.
- `agent_events`: `BigQueryCallbackHandler` from `langchain-google-community[bigquery]`, not in the template.

## Debug a conversation

`app/app_utils/services.py` attaches a thread checkpointer keyed by A2A `context_id` as `thread_id`, so requests sharing a `--session-id` continue the same thread. With `--session-type in_memory`, thread state lasts only for the server process's lifetime (use `--session-type cloud_sql` for durable threads across restarts). `agents-cli playground` (`langgraph dev`) uses its own runtime persistence.

A feedback route goes in `app/fast_api_app.py`, the FastAPI app that serves the agent.

## Third-party exporters

Add the second exporter in `app/fast_api_app.py`, after `setup_telemetry()`, with the Python snippet in the observability skill's `references/third-party.md`. To replace Cloud export, set `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=false`. Try the tool locally with `uvicorn` as above: `playground` (`langgraph dev`) never loads `fast_api_app.py`.

## Troubleshooting

| Symptom | Check |
|---|---|
| No local traces | You used `playground` or `run`; serve with `uvicorn` as above |
| Objects in GCS, no BigQuery rows | `OTEL_INSTRUMENTATION_GENAI_EMIT_EVENT=true` is unset; on Agent Runtime, the rows sit in `gen_ai_client_inference_operation_details` |
| `agents-cli run --url` says `--url/--mode are not supported` | Prefix `AGENTS_CLI_DISABLE_OVERRIDES=1` |
