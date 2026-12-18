# BigQuery Agent Analytics plugin

*For teams who want SQL-based analytics on agent behavior, token usage, and conversation patterns.*

## Overview

The BigQuery Agent Analytics plugin logs detailed agent events directly to BigQuery, so you can analyze agent behavior, interactions, and performance over time with SQL.

BigQuery Agent Analytics is **opt-in per environment** for `adk_python` (`adk`) scaffolds. New scaffolds ship the writer hook dormant in `app/agent.py` gated on `BQ_ANALYTICS=on`, so nothing writes to BigQuery until you enable an environment with `agents-cli observability enable --environment <env>`. Other templates (such as `adk_go`) have no BigQuery writer. The rest of this page covers the ADK plugin. For Claude, see [First-party frameworks](../extensions/first-party.md#claude-agent-sdk).

---

<a id="when-to-use"></a>
## When should I use the plugin?

Enable this plugin when you need to:

*   **Use BigQuery's LLM capabilities** for semantic analysis of your agents. Group conversations by meaning, rank them, find errors, or run LLM-as-judge evaluation with `AI.SEARCH`, `AI.SCORE`, and `AI.GENERATE_TEXT`.
*   **Analyze your agents with BigQuery's conversational analytics**, which lets another conversational agent do the analysis so you don't write complex SQL by hand.
*   **Create custom dashboards and reports** on agent performance, tool usage, and token consumption.
*   **Retain a structured, queryable history** of agent events for auditing, fine-tuning, or joining with other business data.

Compared to the always-on [Cloud Trace telemetry](cloud-trace.md), this plugin records more granular data in structured tables for offline analysis.

---

## Prerequisites

*   Agent project generated with the `adk_python` template.
*   `google-adk` with the `bigquery-analytics` extra. The `adk_python` template already depends on `google-adk[gcp,otel-gcp,bigquery-analytics]>=2.14.1`.
*   A Google Cloud project with BigQuery API and BigQuery Storage API enabled.
*   For `agents-cli deploy` to create the dataset, table, and view: BigQuery Data Owner on the project (or on a dataset you create first) and BigQuery Job User. Without them the deploy still finishes and prints what to run (see [Infrastructure](#infrastructure)).

---

<a id="enabling-the-plugin"></a>
<a id="enable-the-plugin"></a>
## How do I enable or disable the plugin?

A new `adk_python` scaffold includes the dormant writer hook in `app/agent.py` (with BigQuery logging off by default):

```bash
agents-cli scaffold create my-agent -t adk_python -d cloud_run
```

Enable, inspect, or disable BigQuery Agent Analytics per environment:

```bash
agents-cli observability enable --environment dev
agents-cli observability status --environment dev
agents-cli observability disable --environment dev
```

`--backend` defaults to `bqaa` (BigQuery Agent Analytics; Cloud Trace / OpenTelemetry stays on by default with zero setup), so `--backend bqaa` is optional. Pass `--dataset <dataset_id>` on `enable` to override the default `<service>_telemetry` BigQuery dataset name (saved in `.agents-cli/manifest.yaml` under `environments.<env>.observability.config.dataset`).

To move an older 1.x agent to this plugin, follow the [upgrade guide](upgrade-to-atif.md). The plugin initialization code lives in `app/agent.py`.

Local runs (`agents-cli run`, `agents-cli ui` / the local hub) write events to disk, not BigQuery, so a prototype touches BigQuery only once you enable an environment and deploy.

The writer starts only when `BQ_ANALYTICS=on` and `GOOGLE_CLOUD_PROJECT` are set (`BQ_ANALYTICS_DATASET_ID` is an optional override for the default `<service>_telemetry` dataset name and alone never enables BigQuery logging). A local run, a pytest run, or CI without `BQ_ANALYTICS=on` creates no dataset and streams no rows.

---

## Cost

Full trajectories in BigQuery cost about $0.20 a month per 10k conversations at 75 KB each (ingestion plus 12 months of storage; about $2.50 at 1 MB each), and the free tiers cover most small agents; BigQuery logging is off by default and can be toggled per environment with `agents-cli observability enable` / `disable`.

---

## Retention

agents-cli sets no retention on `agent_events`. The company owns the data and decides how long to keep it, and storage grows without bound until a partition expiry exists. `agents-cli deploy` and `agents-cli observability enable` create the table without one.

Set an expiry on the day-partitioned table (365 days, in seconds). The scaffold's Terraform does not manage this table, and the agent's startup fallback and the plugin also create it without an expiry, so set one with the command below.

```bash
bq update --time_partitioning_expiration 31536000 \
  MY_PROJECT:MY_AGENT_telemetry.agent_events
```

If you manage the table in your own Terraform, import it first (`terraform import google_bigquery_table.agent_events PROJECT/DATASET/agent_events`), or `apply` fails with "already exists". Then set it on the resource:

```hcl
time_partitioning {
  type          = "DAY"
  field         = "timestamp"
  expiration_ms = 31536000000
}
```

---

## Trimming `LLM_REQUEST` rows

By default, `BigQueryAgentAnalyticsPlugin` writes the full prompt history into every `LLM_REQUEST` row (`content.prompt` and `content_parts`), so storage grows with the square of the session length.

agents-cli scaffolds and the local hub plugin pass a `content_formatter` (`_strip_prompt_history`) that keeps the system instruction, tool declarations, model name, and only the contents added since the previous model turn (the first call of a trace keeps its user message). Other event types pass through unchanged, so storage grows linearly while every message in the session is still recorded at least once (multi-agent apps store a sub-agent's new context again; compaction summaries never reach `agent_events`, since the summarizer call bypasses plugin callbacks).

Existing projects keep full prompts until `agents-cli scaffold upgrade` brings in the new `agent.py`. The local hub strips history on every local run once you upgrade agents-cli.

To opt out and log the full prompt history on every `LLM_REQUEST` row (for example when debugging a context bug), set `BQ_ANALYTICS_FULL_PROMPTS=true` in the runtime environment.

A custom `content_formatter` that raises or returns an unsupported type writes `[FORMATTER_FAILED]` instead of the content, and from `google-adk` 2.11 the row also gets an `error_message` that marks the session `has_error`. Test any custom formatter before you deploy.

---

## Configuration

You configure the plugin in your `app/agent.py` file. The generated code passes only `gcs_bucket_name` and `connection_id`. The following example sets more of the available options:

```python
from google.adk.plugins.bigquery_agent_analytics_plugin import (
    BigQueryAgentAnalyticsPlugin,
    BigQueryLoggerConfig,
)

bq_config = BigQueryLoggerConfig(
    enabled=True,
    gcs_bucket_name=os.environ.get("BQ_ANALYTICS_GCS_BUCKET"),
    connection_id=os.environ.get("BQ_ANALYTICS_CONNECTION_ID"),
    log_multi_modal_content=True,
    max_content_length=500 * 1024,
    table_id="agent_events",
)

plugins = []
# Like the template: no dataset, no writer (tests, CI, adk web).
if os.environ.get("GOOGLE_CLOUD_PROJECT") and os.environ.get("BQ_ANALYTICS_DATASET_ID"):
    plugins.append(
        BigQueryAgentAnalyticsPlugin(
            project_id=os.environ.get("GOOGLE_CLOUD_PROJECT"),
            dataset_id=os.environ.get("BQ_ANALYTICS_DATASET_ID"),
            table_id=bq_config.table_id,
            config=bq_config,
            location=os.environ.get("GOOGLE_CLOUD_LOCATION", "us-east1"),
        )
    )

app = App(
    name="app",  # must match the agent directory
    root_agent=root_agent,
    plugins=plugins,
)
```

**Key `BigQueryLoggerConfig` options:**

*   **`enabled`**: Toggles the plugin.
*   **`gcs_bucket_name`** (optional): Cloud Storage bucket for offloading large/binary content. Required only for multimodal data.
*   **`connection_id`** (optional): BigQuery Connection ID for GCS access. Required only for multimodal data.
*   **`log_multi_modal_content`**: Whether to handle and offload content parts to GCS.
*   **`max_content_length`**: Threshold for offloading text to GCS.
*   **`table_id`**: BigQuery table name (defaults to `agent_events`).
*   **`event_allowlist`** / **`event_denylist`**: Filter which event types are logged.
*   **`batch_size`**: Number of rows to batch before writing.

---

## Infrastructure

`agents-cli deploy` (Cloud Run and Agent Runtime) sets this up as you, from the SQL in your project's template:

*   **Dataset:** `{agent}_telemetry` (the service name, with characters other than letters, digits and `_` replaced by `_`). The deploy sets `BQ_ANALYTICS_DATASET_ID` to it. Precedence: `--env-vars`, then `.env`, then the value the deployed service already has, then the default. An agent from an older template that relied on the code default `adk_agent_analytics` moves to `{agent}_telemetry` on redeploy unless its service already has `BQ_ANALYTICS_DATASET_ID`, which wins. If the service cannot be read, the deploy sends no value and prints the setup command instead of guessing. Deploy also records `bq://<project>.<dataset>` in the agent's catalog record, so Traces reads the dataset the deploy used, even with `--service-name`.
*   **Table:** `agent_events`, with the plugin's schema, partitioned by day on `timestamp` and clustered by `session_id, timestamp`.
*   **View:** `trajectory_summaries`, a materialized view refreshed every 5 minutes (`max_staleness = INTERVAL 30 MINUTE`), one row per session per day, for the Traces list.
*   **Access:** the agent's runtime identity (Cloud Run: the service account it runs as; Agent Runtime: its Agent Identity or service account) is added to the dataset's access list as writer. Project IAM is never edited.

Every step checks first, so deploying again changes nothing. If you lack BigQuery rights, or any call fails, the deploy still finishes and prints one line naming what is missing with a command for someone who has the rights:

```bash
agents-cli observability enable --provision-only --agent my-agent --project my-project --region us-east1 \
  --writer serviceAccount:my-agent-sa@my-project.iam.gserviceaccount.com
```

Run it as someone with `roles/bigquery.dataOwner` and `roles/bigquery.jobUser`. It exits 1 if a step fails, and takes `--dataset` when the agent's `BQ_ANALYTICS_DATASET_ID` is not the default name. When the dataset could not be created, deploy does not record `bq://` in the catalog, so Traces reads Cloud Trace until setup finishes and you redeploy or run `agents-cli hub add`.

The agent also creates what is missing when it starts, for deploys that did not go through `agents-cli deploy`. That needs rights the deployed identity may not have, so it can only log one warning. The plugin's own `v_*` views are turned off (`create_views=False`): they need project-level job rights, and nothing here reads them.

**Terraform and GKE.** GKE keeps its Terraform dataset and identity, and `agents-cli deploy` leaves it alone. The scaffold's Terraform creates the same dataset, table and view from the same SQL as idempotent jobs, so apply before or after the first deploy; no import is needed. The Terraform bucket and connection for GCS offload stay optional.

`agents-cli deploy` uses an existing `agent_events` table as it is: neither the plugin nor `CREATE TABLE IF NOT EXISTS` re-clusters it. `agents-cli hub add` and `agents-cli observability enable --provision-only` move a table with no clustering or the plugin's default (`event_type, agent, user_id`) to `session_id, timestamp` in place, for new rows only; a clustering someone chose is left alone and the command to switch it is printed.

`agents-cli hub add RESOURCE` also creates these objects for a registered Cloud Run service or Agent Runtime engine that has `BQ_ANALYTICS=on` or `BQ_ANALYTICS_DATASET_ID` set (or `--telemetry-dataset`), as you, and records the dataset in the catalog when the dataset exists. It skips this on the team instance and in `--scan`; run `agents-cli observability enable --provision-only` there.

---

<a id="example-queries"></a>
## What queries can I run on the analytics data?

Replace `YOUR_PROJECT_ID` with your Google Cloud project ID and `YOUR_AGENT_NAME` with your project name, using underscores in place of hyphens.

**Recent events:**

```sql
SELECT *
FROM `YOUR_PROJECT_ID.YOUR_AGENT_NAME_telemetry.agent_events`
ORDER BY timestamp DESC
LIMIT 100;
```

**Tool calls and errors:**

```sql
SELECT
  timestamp,
  JSON_VALUE(content, '$.tool') AS tool_name,
  JSON_VALUE(content, '$.args') AS tool_args,
  status,
  error_message
FROM `YOUR_PROJECT_ID.YOUR_AGENT_NAME_telemetry.agent_events`
WHERE event_type IN ('TOOL_COMPLETED', 'TOOL_ERROR')
ORDER BY timestamp DESC;
```

**LLM token usage** (the auto-created `v_llm_response` view also exposes cached and thinking tokens):

```sql
SELECT
  agent,
  model_version AS model,
  SUM(usage_prompt_tokens) AS total_prompt_tokens,
  SUM(usage_completion_tokens) AS total_completion_tokens
FROM `YOUR_PROJECT_ID.YOUR_AGENT_NAME_telemetry.v_llm_response`
GROUP BY agent, model;
```
