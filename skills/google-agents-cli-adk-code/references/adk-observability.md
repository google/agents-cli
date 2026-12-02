# ADK observability notes

Content tiers, verification, BigQuery queries, monitoring, the quality loop and third-party tools live in the observability skill: call the Skill tool with `google-agents-cli-observability`. This page holds the ADK wiring and what each ADK template stores.

## ADK Python wiring

- `get_fast_api_app(otel_to_cloud=...)` in `app/fast_api_app.py` sets up traces, logs and metrics over OTLP to `telemetry.googleapis.com`, plus the google-genai instrumentor for model spans.
- The Cloud Run and GKE templates hard-code `otel_to_cloud = True`. The Agent Runtime template reads `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY` (`true` or `1`), which `deploy` and Terraform set.
- Cloud export off: set `otel_to_cloud = False` in `fast_api_app.py` (Cloud Run, GKE), or `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=false` (Agent Runtime).
- Extra exporter: ADK adds an OTLP over HTTP span exporter when `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` is set (headers from `OTEL_EXPORTER_OTLP_TRACES_HEADERS`), next to the Cloud one or alone when `otel_to_cloud` is off. `OTEL_EXPORTER_OTLP_ENDPOINT` also turns on metrics and logs export to that host.
- ADK leaves a tracer provider that was set globally before it alone. Install a custom provider before `get_fast_api_app` runs only if you mean to replace ADK's.

Local runs:
- `agents-cli playground --otel-to-cloud` runs `adk web --otel_to_cloud`.
- `agents-cli run` boots `fast_api_app.py` and ignores `--otel-to-cloud`. Cloud Run and GKE projects always export; Agent Runtime projects export locally with `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=true` in `.env`. A project without `fast_api_app.py` gets `adk api_server --otel_to_cloud`.
- A hand-written app: `adk web --otel_to_cloud`, `adk api_server --otel_to_cloud`, or `get_fast_api_app(..., otel_to_cloud=True)`.

Metrics (ADK 2.11 and 2.12): on by default, `gen_ai.invoke_agent.duration`, `gen_ai.execute_tool.duration`, `gen_ai.client.operation.duration` and the token histogram `gen_ai.client.token.usage`; `gen_ai.invoke_workflow.duration` comes with the `invoke_workflow` span. The `adk.experimental.*` metrics (per-agent and per-workflow tokens, skill loads) record only with `ADK_EXPERIMENTAL_TELEMETRY=true` or `ADK_EXPERIMENTAL_TELEMETRY_FEATURES=token_usage,workflow,skills`. Names can change between versions: read `google/adk/telemetry/_metrics.py` in the installed package. They need `roles/monitoring.metricWriter` on the runtime identity.

## ADK Go wiring

- `setupObservability()` in `observability.go`, called from `main.go`, exports traces and logs over OTLP over HTTP to `telemetry.googleapis.com` whenever ADC and a project resolve, whatever the launcher's `-otel_to_cloud` flag says, so `playground` and `run` export locally too. Remove the call to turn export off.
- It fails soft: startup prints `Telemetry: OTLP export to telemetry.googleapis.com enabled`, or, without ADC, `main.go` logs `Warning: telemetry disabled` and the agent still runs.
- `service.name` is the project name that `main.go` passes to `setupObservability`; `OTEL_SERVICE_NAME` doesn't change it. `OTEL_RESOURCE_ATTRIBUTES=service.version=...` still applies.
- Extra exporter: in `setupObservability()`, pass a second `sdktrace.WithBatcher(<exporter>)` to `sdktrace.NewTracerProvider`.
- Not in Go: the GCS completion upload, the BigQuery Agent Analytics plugin, `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS`, and a FastAPI app for a feedback route (write the feedback log entry from your own HTTP handler).

## ADK Java, Kotlin and TypeScript

These templates wire no trace exporter yet and get no `telemetry.tf`, so missing traces and an empty telemetry setup are expected.

## What each template stores

ADK Python:
- Terraform default: the full-content tier, upload on with capture `NO_CONTENT`.
- Sink table: `aiplatform_googleapis_com_reasoning_engine_stdout` on Agent Runtime, `gen_ai_client_inference_operation_details` on Cloud Run and GKE. One log entry per model call with conversation ID, agent name, tokens and GCS pointers to the text; `service_version` comes from `OTEL_RESOURCE_ATTRIBUTES`.
- Text in log events: capture `EVENT_ONLY`. The only ADK template that can feed online monitors.
- `LOGS_BUCKET_NAME` also points artifact storage at the bucket, so leave it set when switching to metadata only.

ADK Go:
- Capture defaults to `false`, so text goes nowhere and an empty view is expected; on Cloud Run, Terraform sets only `LOGS_BUCKET_NAME` and capture `false`. With capture `true`, text goes into Cloud Logging log events (`gen_ai.user.message`, `gen_ai.choice`; filter `log_id("gen_ai.choice")`) and from there to the BigQuery sink tables `gen_ai_user_message` and `gen_ai_choice`. No GCS upload, so no full-content tier; metadata only means keeping capture `false`.
- Online monitors can't read it: it emits those events instead of the inference event.
- In `completions_view`, `conversation_id`, `message_idx`, the token columns and `agent_name` are NULL, and the model's role is `model`, not `assistant`. Conversation IDs and token counts live only on spans: find a conversation by `trace`, and read token counts from the model spans.
- Retention: add `expiration_ms` to both sink tables in `telemetry.tf` (`genai_user_message` and `genai_choice`). The text also sits in the `_Default` log bucket: route it with the observability skill's `references/content-capture.md`, *Retention*.

## Span hierarchy (ADK Python)

What `google-adk` 2.11.0 (the scaffold lock) and 2.12.0 emit for one turn with a tool call:

```text
invocation                      # invoke_workflow <root agent> under schema v2
  └── invoke_agent <agent>      # one per agent in the chain
        ├── call_llm            # one per model request
        │     └── generate_content <model>
        ├── execute_tool <tool>
        └── call_llm
              └── generate_content <model>
```

The root span depends on the telemetry schema: `invocation` (v1) is the default; `invoke_workflow <root agent>` (v2) is the default on Agent Runtime, detected by `GOOGLE_CLOUD_AGENT_ENGINE_ID`, or with `ADK_TELEMETRY_SCHEMA_VERSION_OPT_IN=2`. ADK's own schema notes plan to drop `call_llm` under v2 and make v2 the global default, so `generate_content` will sit directly under `invoke_agent`: read one trace before filtering on span names. ADK Go has no google-genai instrumentor.

Filter on `execute_tool` when tool spans seem missing. `gen_ai.agent.name` on `invoke_agent` is the `root_agent` name; keep it equal to `create_params.root_agent_name`.

## Content-capture values

`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` reads differently per language:
- ADK Python reads an enum: `NO_CONTENT` (default), `EVENT_ONLY` (text in log events), `SPAN_ONLY` or `SPAN_AND_EVENT` (text in spans). `true` and `false` are invalid and fall back to `NO_CONTENT`. `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS` defaults to `true` in ADK; Terraform and `deploy` set it to `false`.
- ADK Go reads a boolean: `1` or `true` captures; any other value, enum names included, elides.

## BigQuery Agent Analytics plugin (Python)

An opt-in plugin that writes structured agent events (model calls, tool calls, agent starts, errors) to the BigQuery table `agent_events`.

- At scaffold time: `agents-cli scaffold create <name> --bq-analytics`, or later `agents-cli scaffold enhance --bq-analytics`. Terraform points it at the `<project>_telemetry` dataset and the logs bucket for GCS offload; without Terraform the template creates `adk_agent_analytics`.
- By hand: add `BigQueryAgentAnalyticsPlugin(project_id=..., dataset_id=..., location=..., config=BigQueryLoggerConfig(...))` from `google.adk.plugins.bigquery_agent_analytics_plugin` to `App(plugins=[...])`, and provision the dataset.
- Variables: `BQ_ANALYTICS_DATASET_ID`, `BQ_ANALYTICS_CONNECTION_ID`, `BQ_ANALYTICS_GCS_BUCKET`. The runtime identity needs `roles/bigquery.dataOwner` and `roles/bigquery.jobUser`.

One session's events, where `session_id` is the ADK session (the conversation):

```sql
SELECT timestamp, event_type, agent, status, error_message, content, trace_id
FROM `PROJECT_ID.DATASET.agent_events`
WHERE session_id = 'SESSION_ID'
ORDER BY timestamp
```

Schema, views and dashboards: https://adk.dev/integrations/bigquery-agent-analytics/index.md.

## Troubleshooting

- No traces from `run` on an Agent Runtime project: `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY` is unset locally.
- No traces from a Go agent: check startup for `Telemetry: OTLP export to telemetry.googleapis.com enabled` or `Warning: telemetry disabled`.
- Third-party exporter never fires: the variable is `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` with the full `/v1/traces` URL, and it is set on the deployed service.
- BigQuery Analytics not logging: the template skips the plugin without a warning when `GOOGLE_CLOUD_PROJECT` is unset. With `BQ_ANALYTICS_DATASET_ID` unset it writes to `adk_agent_analytics`, not `<project>_telemetry`. `Failed to initialize BigQuery Analytics: <error>` in the startup logs means creating the BigQuery client, dataset or plugin raised.

ADK observability docs and integrations: https://adk.dev/llms.txt.
