# Prompts, responses and retention

- [Ask first](#ask-first)
- [What each template captures](#what-each-template-captures)
- [Capture variable values](#capture-variable-values)
- [Change the tier](#change-the-tier)
- [Retention](#retention)
- [Delete one conversation](#delete-one-conversation)

## Ask first

Prompt and response text is the most useful telemetry and the most sensitive. Before turning it on, or before the first deploy keeps the template default, get answers to the questions in SKILL.md, *Before the first deploy*. If conversations can hold personal or regulated data, also ask whether the text belongs in a store at all.

Record the answers under `## Observability` in `.agents-cli-spec.md`. When the answer is "no text", use metadata only: traces, token counts and latency still give most of the debugging value.

## What each template captures

Each template has its own Terraform default and its own places for text; the framework's skill lists them. On the full-content tier (the ADK Python default: upload on, capture variable `NO_CONTENT`), text goes to JSONL files under `gs://<logs bucket>/completions/`, read by BigQuery through the external table `completions` and joined in `completions_view`. The log entry holds pointers, token counts and the conversation ID, not text. Spans hold no text.

`agents-cli deploy` without Terraform stores no text (`setup.md`, *Deployed*). It also sets `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false` on every target; keep it.

Online monitors read text from inference events, which these defaults keep empty, and only some templates can feed them (`quality-loop.md`).

## Capture variable values

`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` reads differently per framework and language; the framework's skill lists its values (ADK: `adk-observability.md`, *Content-capture values*).

## Change the tier

Edit the variables in `deployment/terraform/single-project/service.tf` (and `cicd/service.tf`) so new environments match, then apply them to the running service:
- Cloud Run: re-apply Terraform (it ignores only the image), after the user approves the plan.
- Agent Runtime: Terraform ignores `deployment_spec` after creation, so also run `agents-cli deploy --update-env-vars "KEY=VALUE,..."`.

| To | Set |
|---|---|
| Metadata only | Where the template uploads: `OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK=none` (any name but `upload` loads no hook). Otherwise the capture variable's off value |
| Full content in GCS and BigQuery | The Terraform default, where the template supports it |
| Text in log events | The capture value that puts text in events. ADK Python: `EVENT_ONLY` |

The framework's skill lists its values and any tier it lacks. Some templates use `LOGS_BUCKET_NAME` for other storage too (ADK Python: artifacts), so leave it set when switching to metadata only. Text in log events lands in Cloud Logging, which bills by volume and keeps the `_Default` bucket's retention.

Verify each change with a marked request (`verify-and-debug.md`): the text shows up where the new tier puts it and nowhere else.

## Retention

The templates set none: the bucket, the dataset and its tables keep data until deleted. Add both rules in Terraform, then run `agents-cli infra single-project`, check the plan shows "update in-place", and show it to the user. Run `--apply` only after an explicit yes: replacing a table deletes its rows, and the lifecycle rule deletes older objects.

GCS text, in `storage.tf`. Scope the rule to `completions/`: the bucket can also hold artifacts and analytics offload.

```hcl
resource "google_storage_bucket" "logs_data_bucket" {
  # ...existing arguments...
  lifecycle_rule {
    condition {
      age            = 30
      matches_prefix = ["completions/"]
    }
    action {
      type = "Delete"
    }
  }
}
```

BigQuery log rows, in `telemetry.tf`: add `expiration_ms` to each sink table's existing `time_partitioning` block (the framework's skill says if there is more than one). 30 days shown:

```hcl
  time_partitioning {
    type          = "DAY"
    field         = "timestamp"
    expiration_ms = 2592000000
  }
```

Tables Terraform doesn't own, such as `agent_events`, take `bq update --time_partitioning_expiration 2592000 PROJECT_ID:DATASET.agent_events`; lowering an expiry deletes older partitions, so ask the user first. The Terraform variable `telemetry_partition_expiration_days` applies only to a dataset Terraform creates; on one that `deploy` made first it changes nothing.

Templates that put text in log events keep it in Cloud Logging too, in the `_Default` bucket, which holds every service's logs. Don't lower `_Default` retention to cap the agent's text: it deletes older logs project-wide. Route the agent's text log events to a dedicated bucket with its own retention, and exclude them from `_Default`. The framework's skill names the log IDs; ADK Go's are shown:

```bash
gcloud logging buckets create agent-text --location=global --retention-days=30 --project=PROJECT_ID
gcloud logging sinks create agent-text \
  logging.googleapis.com/projects/PROJECT_ID/locations/global/buckets/agent-text \
  --log-filter='log_id("gen_ai.user.message") OR log_id("gen_ai.choice")' --project=PROJECT_ID
gcloud logging sinks update _Default --project=PROJECT_ID \
  --add-exclusion=name=agent-text,filter='log_id("gen_ai.user.message") OR log_id("gen_ai.choice")'
```

The BigQuery sink in `telemetry.tf` reads from the log router, not from `_Default`, so it keeps receiving the events. Changing `_Default` itself needs the user's explicit yes after you show its current retention (`gcloud logging buckets describe _Default --location=global`).

## Delete one conversation

1. Find its files in the sink table, not the view: the view drops some input files when it dedups history.

   ```sql
   SELECT DISTINCT ref
   FROM `PROJECT_ID.DATASET.TABLE`,
     UNNEST([labels.gen_ai_input_messages_ref, labels.gen_ai_output_messages_ref]) AS ref
   WHERE labels.gen_ai_conversation_id = 'CONVERSATION_ID' AND ref IS NOT NULL
   ```

2. Show the user the exact `gs://...` URIs and the row count, and wait for an explicit yes. Deletion is permanent.
3. Delete those exact URIs with `gcloud storage rm`, never a wildcard.
4. Delete its rows from the sink table with a `DELETE ... WHERE labels.gen_ai_conversation_id = '...'`. Rows less than about 30 minutes old sit in the streaming buffer and can't be deleted yet.
