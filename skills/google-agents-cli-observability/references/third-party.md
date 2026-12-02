# Third-party observability tools

## Decide

Ask the user which tool, and whether Cloud Trace stays:
- Keep both: add the tool's exporter next to the template's. Cloud Trace keeps feeding the console views, BigQuery and online monitors.
- Replace: turn Cloud export off, then add the tool. The agents-cli BigQuery views and online monitors stop getting data.

Spans carry no prompt text by default. A tool that shows prompts needs text in spans, which reopens the content decision (`content-capture.md`).

## Tools

| Tool | How it ingests | Notes |
|---|---|---|
| Phoenix, Arize AX | OTLP | Phoenix can be self-hosted |
| Langfuse | OTLP endpoint | Can be self-hosted |
| MLflow | OTLP endpoint on the tracking server | Can be self-hosted |
| Weave | OTLP endpoint | |
| Monocle, Freeplay | OpenTelemetry | |
| AgentOps | Its own SDK | Replaces the native telemetry; Cloud Trace stops |

Follow the tool's own OpenTelemetry page for the endpoint and auth header. Keep its API key in Secret Manager (call the Skill tool with `google-agents-cli-deploy` for secrets), not in code.

## Where to add the exporter

The standard OTLP variables configure an exporter created with no arguments: `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (for example `https://<tool-host>/v1/traces`) and `OTEL_EXPORTER_OTLP_TRACES_HEADERS` (`key=value,...`).

Add the second exporter to the template's own tracer provider; the framework's skill says where, and how to turn Cloud export off. On ADK Python it takes no code: with the two variables set, the framework adds an OTLP over HTTP exporter beside the Cloud one.

A Python app whose telemetry setup has installed its tracer provider (a hand-written app, or a template whose skill points here), after that setup runs:

```python
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace.export import BatchSpanProcessor

# Reads OTEL_EXPORTER_OTLP_TRACES_ENDPOINT and OTEL_EXPORTER_OTLP_TRACES_HEADERS.
trace.get_tracer_provider().add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
```

If `get_tracer_provider()` has no `add_span_processor`, no provider is installed yet: Cloud export is off or runs later. Create a `TracerProvider` yourself (`setup.md`, *Hand-written apps*) with the tool's exporter.

Add the exporter package (`opentelemetry-exporter-otlp-proto-http`) to the project's dependencies and set the variables on the deployed service too, not only in the local shell: a local install can pass while the deployed agent sends nothing. The headers variable holds the API key, so store it as a secret and mount it, never as a plain env var or in `service.tf`: `agents-cli deploy --secrets "OTEL_EXPORTER_OTLP_TRACES_HEADERS=TOOL_HEADERS"` on Agent Runtime and Cloud Run (call the Skill tool with `google-agents-cli-deploy` for the grant).

## Verify

Send a marked request (`verify-and-debug.md`) to the deployed agent. Done when it shows in the tool, and in Cloud Trace too when Cloud export stays.

To try the tool locally first, run the app the way `setup.md`, *Local runs*, and the framework's skill say: a local command that never loads the template's telemetry setup sends nothing. A tool listening on localhost can't receive spans from the deployed agent: point the deployed service at a reachable endpoint.

| Symptom | Check |
|---|---|
| Nothing in the tool | The endpoint path (`/v1/traces`), the auth header, the variables on the deployed service, the exporter package in the dependencies |
| Spans in the tool but Cloud Trace stopped | The tool replaced the provider (AgentOps does), or Cloud export was turned off |
| Flat spans, no nesting | The exporter was added to a second provider instead of the template's |
