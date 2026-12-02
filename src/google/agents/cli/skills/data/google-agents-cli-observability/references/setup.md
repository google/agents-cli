# Telemetry setup by target

- [What each template wires](#what-each-template-wires)
- [Local runs](#local-runs)
- [Deployed](#deployed)
- [Env vars](#env-vars)
- [IAM and APIs](#iam-and-apis)
- [Where telemetry is stored](#where-telemetry-is-stored)
- [Hand-written apps](#hand-written-apps)
- [Deployed before Terraform](#deployed-before-terraform)

## What each template wires

Each template brings its own setup code, exporter and Cloud export switch; the framework's skill names them and its span tree. On ADK Python, `app/fast_api_app.py` exports traces, logs and metrics over OTLP to `telemetry.googleapis.com`.

In the Python templates, model-call spans (`generate_content`) come from the google-genai instrumentor; the framework names the agent and tool spans. Read one trace to learn the names before filtering on them.

## Local runs

Local export needs ADC (`gcloud auth application-default login`) and a project (`GOOGLE_CLOUD_PROJECT` or `gcloud config set project`). Traces go to that project.

Whether `agents-cli playground` and `agents-cli run` export depends on the framework; its skill says which command to use. On ADK Python, `playground` exports only with `--otel-to-cloud`, and `run` boots `app/fast_api_app.py` and ignores that flag. If neither exports, serve the deploy entrypoint locally and send it the deployed marked request with `--url http://127.0.0.1:<port>`.

Local runs write no transcripts: the upload variables (`OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK` and the rest below) come from Terraform's `service.tf`. Check the trace instead.

A local `run` server started without telemetry keeps running for later calls: stop it with `agents-cli run --stop-server` after changing the setting. <!-- remove when run applies --otel-to-cloud to fast_api_app -->

## Deployed

| Target | With Terraform (`agents-cli infra single-project --apply` first) | `agents-cli deploy` alone |
|---|---|---|
| Agent Runtime | `service.tf` sets telemetry on, the content upload to the logs bucket, `OTEL_SERVICE_NAME` | `deploy` sets `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=true`, content capture off (`NO_CONTENT` for Python, `false` for Go) and `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`. No bucket, so no transcripts |
| Cloud Run | `service.tf` sets the template's upload variables; the framework's skill lists any it leaves out | `deploy` sets `AGENT_VERSION` and `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, and leaves capture unset. Traces flow; no transcripts |
| GKE | `service.tf` sets the same variables on the Kubernetes deployment | `deploy` runs targeted Terraform that includes the Kubernetes deployment, so it creates the logs bucket and sets the upload variables: text lands in GCS, with no BigQuery dataset, sink or view |

The CI/CD variant (`agents-cli infra cicd`) provisions the same telemetry per environment, and the pipelines set `OTEL_RESOURCE_ATTRIBUTES=service.version=<commit>` on each deploy.

## Env vars

Terraform sets these in `service.tf`. Semantics: [`opentelemetry-util-genai`](https://github.com/open-telemetry/opentelemetry-python-genai/tree/main/util/opentelemetry-util-genai).

| Variable | Purpose |
|---|---|
| `OTEL_SERVICE_NAME` | The project name; shows as `service.name`. A template that hard-codes the name ignores it (the framework's skill says) |
| `OTEL_RESOURCE_ATTRIBUTES` | `service.version=<commit>`, set by the CI templates; fills `service_version` in BigQuery where the template writes it to log rows (ADK does) |
| `OTEL_INSTRUMENTATION_GENAI_EMIT_EVENT` | `true` makes `opentelemetry-util-genai` write the inference log entry at `NO_CONTENT`. The templates don't set it; the framework's skill says when it's needed |
| `OTEL_SEMCONV_STABILITY_OPT_IN` | `gen_ai_latest_experimental`; GenAI spans and events need it |
| `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | Text in spans and log events; values differ per framework and language (`content-capture.md`) |
| `OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK` | `upload` writes full prompts and responses to GCS |
| `OTEL_INSTRUMENTATION_GENAI_UPLOAD_BASE_PATH` | `gs://<logs bucket>/completions` |
| `OTEL_INSTRUMENTATION_GENAI_UPLOAD_FORMAT` | `jsonl` |
| `LOGS_BUCKET_NAME` | Bare bucket name, no `gs://`. Some templates upload only when it is set |
| `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY` | Cloud export on Agent Runtime; some templates read it on every target (the framework's skill says) |

## IAM and APIs

Writers, on the runtime identity:

| Signal | Role |
|---|---|
| Traces over OTLP | `roles/cloudtrace.agent` (includes `telemetry.traces.write`) or `roles/telemetry.tracesWriter` |
| Logs | `roles/logging.logWriter` |
| Metrics | `roles/monitoring.metricWriter` |
| Content upload | `roles/storage.objectAdmin` on the logs bucket only. Terraform grants Agent Identity that; it grants `app_sa` project-wide `roles/storage.admin`, which a manual grant shouldn't copy |
| Quota | `roles/serviceusage.serviceUsageConsumer` |

Terraform's lists are `app_sa_roles` and `agent_identity_roles` in `deployment/terraform/single-project/variables.tf`. Two gaps: `deploy` without Terraform grants Agent Identity (Agent Runtime or Cloud Run) its baseline roles, including `roles/monitoring.metricWriter` but not `roles/cloudtrace.agent`, and `app_sa_roles` (Cloud Run, GKE, Agent Runtime with a service account) has no `roles/monitoring.metricWriter`, so OTLP metrics may be denied there. <!-- remove when AGENT_IDENTITY_ROLES gains roles/cloudtrace.agent and app_sa_roles gains roles/monitoring.metricWriter -->

```bash
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="principal://..." --role="roles/cloudtrace.agent"
```

Use `--member="serviceAccount:<email>"` for a service account. Grant the bucket role on the bucket, not the project:

```bash
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="principal://..." --role="roles/storage.objectAdmin"
```

Readers: `roles/cloudtrace.user` and `roles/logging.viewer` for the console views; `roles/bigquery.dataViewer` on the telemetry dataset plus `roles/bigquery.jobUser`; `roles/storage.objectViewer` on the logs bucket for message text.

APIs:

```bash
gcloud services enable telemetry.googleapis.com cloudtrace.googleapis.com \
  logging.googleapis.com monitoring.googleapis.com
```

## Where telemetry is stored

| Store | Created by | Holds |
|---|---|---|
| Cloud Trace | The template's telemetry setup | Spans with token counts; text only if the capture variable allows |
| `<project>_telemetry` dataset: the log sink table and `completions_view` | `infra single-project --apply` (`telemetry.tf`) | What the template logs. ADK Python: one log entry per model call with conversation ID, agent name, tokens and GCS pointers to the text. Other templates fill it partly or need a setting first (the framework's skill) |
| `agent_events` (BigQuery agent analytics) | A framework plugin or callback, where the framework has one (on ADK Python and the Claude template, `--bq-analytics`; Claude writes the same table and views without ADK-only events: state, human-in-the-loop, transfer) | Structured agent, model and tool events with text |
| `_AllSpans` linked dataset | You, by linking a Cloud Observability dataset to BigQuery | Every span, queryable in SQL |

The sink table name depends on the template and target; the framework's skill names it. ADK Python: `aiplatform_googleapis_com_reasoning_engine_stdout` on Agent Runtime and `gen_ai_client_inference_operation_details` on Cloud Run and GKE. `agents-cli infra show` prints `telemetry_dataset_id` and `logs_bucket_name`. <!-- remove when infra show outputs the sink table name -->

BigQuery jobs run in the dataset's region (`var.region`), so pass `bq --location=<region>` when the default differs. A linked `_AllSpans` dataset also needs project-wide `roles/logging.viewAccessor`; dataset access alone returns "403 Permission denied for all log views".

## Hand-written apps

Bring the app under agents-cli first if you can (call the Skill tool with `google-agents-cli-scaffold` for `scaffold enhance`): it gets the template's telemetry and Terraform. Otherwise export OTLP to `telemetry.googleapis.com` with ADC; the `opentelemetry-exporter-gcp-*` packages are deprecated. Then instrument the model SDK (`opentelemetry-instrumentation-google-genai`) and the framework, and set the env vars above.

```python
import google.auth
from google.auth.transport.requests import AuthorizedSession
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

credentials, project_id = google.auth.default(
    scopes=["https://www.googleapis.com/auth/cloud-platform"]
)
provider = TracerProvider(
    resource=Resource.create({"service.name": "my-agent", "gcp.project_id": project_id})
)
provider.add_span_processor(
    BatchSpanProcessor(
        OTLPSpanExporter(
            endpoint="https://telemetry.googleapis.com/v1/traces",
            session=AuthorizedSession(credentials),
        )
    )
)
trace.set_tracer_provider(provider)
```

Go uses `otlptracehttp` the same way; `observability.go` in an `adk_go` scaffold is a working example. If the framework has its own Cloud export switch, use that instead: its skill names it (for `google-adk`, call the Skill tool with `google-agents-cli-adk-code`).

## Deployed before Terraform

If `agents-cli deploy` created the agent before any Terraform apply, leave Terraform unapplied; the deploy skill's section 3 gives the choice. Deleting the deployment loses the agent's ID and managed sessions. To keep it, wire telemetry by hand:

1. Create a bucket for the text, or reuse one, and set the env vars above: `agents-cli deploy --update-env-vars "KEY=VALUE,..."`. `deploy` finds the agent by display name and updates it in place, keeping env vars set elsewhere.
2. Grant the runtime identity (the `Agent Identity` or `Service Account` line `deploy` printed) the writer roles above, plus `roles/storage.objectAdmin` on that bucket alone.
3. Without `telemetry.tf` there is no sink, dataset or `completions_view`: the text sits in GCS as JSONL, and the inference log entries stay in Cloud Logging.

<!-- remove when the CLI deploy/Terraform order check (wave 1) lands -->
