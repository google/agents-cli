# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

{%- if cookiecutter.bq_analytics %}
{%- set ds_id = "local.telemetry_dataset_ids[each.key]" %}
{%- set ds_dep = "terraform_data.telemetry_ready" %}
{%- else %}
{%- set ds_id = "google_bigquery_dataset.telemetry_dataset[each.key].dataset_id" %}
{%- set ds_dep = "google_bigquery_dataset.telemetry_dataset" %}
{%- endif %}

{%- if cookiecutter.bq_analytics %}

# ====================================================================
# Trajectory objects (BigQuery Agent Analytics)
# ====================================================================
#
# The dataset, `agent_events` and the `trajectory_summaries` view are created with the
# same SQL `agents-cli deploy` runs (the files in the app's bq_analytics folder), as
# idempotent DDL jobs: `CREATE ... IF NOT EXISTS`. A dataset made first by `agents-cli
# deploy`, `hub add` or `agents-cli telemetry setup` is kept as it is, so `terraform
# apply` works in either order with no `terraform import`. The cost: Terraform does
# not own the dataset, so `terraform destroy` leaves it (and its data) in place.
# Nothing here changes an object that exists: new SQL, a new location or a retention
# value reach only a new dataset or table (the jobs re-run and report success).
# BigQuery drops job history after 6 months; a job re-run then is harmless.

variable "telemetry_dataset_name" {
  description = "Dataset id for telemetry. null derives it from project_name with the rule `agents-cli deploy` uses; set it when you deployed with a different --service-name, or to the old name when upgrading a project whose name starts with a digit or has a dash at either end."
  type        = string
  default     = null
}

variable "telemetry_partition_expiration_days" {
  description = "Default partition expiration in days for tables created in a new telemetry dataset. null keeps data forever. Ignored when the dataset already exists: use `bq update` on agent_events instead."
  type        = number
  default     = null
}

# Same rule as dataset_name() in agents-cli: non-word characters become `_`, outer `_`
# go, a leading digit gets `a_`.
# dataset-name-rule begin
locals {
  telemetry_dataset_slugs = {
    for k, svc in local.env_service_names :
    k => trim(replace(svc, "/[^a-zA-Z0-9_]/", "_"), "_")
  }
  telemetry_dataset_bases = {
    for k, slug in local.telemetry_dataset_slugs :
    k => slug == "" ? "agent" : slug
  }
  telemetry_dataset_ids = {
    for k, base in local.telemetry_dataset_bases : k => (
      var.telemetry_dataset_name != null
      ? "${var.telemetry_dataset_name}${replace(local.env_suffix[k], "-", "_")}"
      : "${can(regex("^[0-9]", base)) ? "a_" : ""}${base}_telemetry"
    )
  }
}
# dataset-name-rule end

locals {
  telemetry_sql_dir      = "${path.module}/../../../{{cookiecutter.agent_directory}}/app_utils/bq_analytics"
  telemetry_dataset_options = join(", ", compact([
    "location = \"${var.region}\"",
    "description = \"GenAI telemetry and agent trajectories\"",
    var.telemetry_partition_expiration_days == null ? "" : "default_partition_expiration_days = ${var.telemetry_partition_expiration_days}",
  ]))
  telemetry_sql = { for k, project in local.deploy_project_ids : k => {
    dataset = "CREATE SCHEMA IF NOT EXISTS `${project}.${local.telemetry_dataset_ids[k]}` OPTIONS (${local.telemetry_dataset_options})"
    events = templatefile("${local.telemetry_sql_dir}/agent_events.sql", {
      project_id = project
      dataset_id = local.telemetry_dataset_ids[k]
    })
    atif_view = templatefile("${local.telemetry_sql_dir}/atif_events.sql", {
      project_id = project
      dataset_id = local.telemetry_dataset_ids[k]
    })
    view = templatefile("${local.telemetry_sql_dir}/trajectory_summaries.sql", {
      project_id = project
      dataset_id = local.telemetry_dataset_ids[k]
    })
  } }
}

# A job id can be used once, so a new random suffix keeps an apply from a fresh state
# (the old one lost) from failing on an id that ran before. The keepers re-run a job
# only when its SQL changes.
resource "random_id" "telemetry_job" {
  for_each = local.deploy_project_ids
  byte_length = 4
  keepers = {
    dataset   = sha256(local.telemetry_sql[each.key].dataset)
    events    = sha256(local.telemetry_sql[each.key].events)
    atif_view = sha256(local.telemetry_sql[each.key].atif_view)
    view      = sha256(local.telemetry_sql[each.key].view)
  }
}

resource "google_bigquery_job" "telemetry_dataset" {
  for_each = local.deploy_project_ids
  project  = each.value
  location = var.region
  job_id   = "${local.env_service_names[each.key]}-telemetry-dataset-${substr(random_id.telemetry_job[each.key].keepers.dataset, 0, 8)}-${random_id.telemetry_job[each.key].hex}"

  query {
    query              = local.telemetry_sql[each.key].dataset
    use_legacy_sql     = false
    create_disposition = ""
    write_disposition  = ""
  }

  depends_on = [resource.google_project_service.cicd_services, resource.google_project_service.deploy_project_services]

  # A failed DDL job still creates the job resource, so check its result here. A wrong
  # location is the usual cause: `CREATE SCHEMA IF NOT EXISTS` is then a silent no-op.
  lifecycle {
    postcondition {
      condition     = length(self.status[0].error_result) == 0
      error_message = "BigQuery DDL failed: ${jsonencode(self.status[0].error_result)}. Fix the cause (for example the existing dataset's location differs from var.region), then run: terraform apply -replace='random_id.telemetry_job[\"${each.key}\"]'"
    }
  }
}

resource "google_bigquery_job" "telemetry_agent_events" {
  for_each = local.deploy_project_ids
  project  = each.value
  location = var.region
  job_id   = "${local.env_service_names[each.key]}-telemetry-events-${substr(random_id.telemetry_job[each.key].keepers.events, 0, 8)}-${random_id.telemetry_job[each.key].hex}"

  query {
    query              = local.telemetry_sql[each.key].events
    use_legacy_sql     = false
    create_disposition = ""
    write_disposition  = ""
  }

  depends_on = [google_bigquery_job.telemetry_dataset]

  # A failed DDL job still creates the job resource, so check its result here. A wrong
  # location is the usual cause: `CREATE SCHEMA IF NOT EXISTS` is then a silent no-op.
  lifecycle {
    postcondition {
      condition     = length(self.status[0].error_result) == 0
      error_message = "BigQuery DDL failed: ${jsonencode(self.status[0].error_result)}. Fix the cause (for example the existing dataset's location differs from var.region), then run: terraform apply -replace='random_id.telemetry_job[\"${each.key}\"]'"
    }
  }
}

resource "google_bigquery_job" "telemetry_atif_events" {
  for_each = local.deploy_project_ids
  project  = each.value
  location = var.region
  job_id   = "${local.env_service_names[each.key]}-telemetry-atif-${substr(random_id.telemetry_job[each.key].keepers.atif_view, 0, 8)}-${random_id.telemetry_job[each.key].hex}"

  query {
    query              = local.telemetry_sql[each.key].atif_view
    use_legacy_sql     = false
    create_disposition = ""
    write_disposition  = ""
  }

  depends_on = [google_bigquery_job.telemetry_agent_events]

  # A failed DDL job still creates the job resource, so check its result here. A wrong
  # location is the usual cause: `CREATE SCHEMA IF NOT EXISTS` is then a silent no-op.
  lifecycle {
    postcondition {
      condition     = length(self.status[0].error_result) == 0
      error_message = "BigQuery DDL failed: ${jsonencode(self.status[0].error_result)}. Fix the cause (for example the existing dataset's location differs from var.region), then run: terraform apply -replace='random_id.telemetry_job[\"${each.key}\"]'"
    }
  }
}

resource "google_bigquery_job" "telemetry_trajectory_summaries" {
  for_each = local.deploy_project_ids
  project  = each.value
  location = var.region
  job_id   = "${local.env_service_names[each.key]}-telemetry-view-${substr(random_id.telemetry_job[each.key].keepers.view, 0, 8)}-${random_id.telemetry_job[each.key].hex}"

  query {
    query              = local.telemetry_sql[each.key].view
    use_legacy_sql     = false
    create_disposition = ""
    write_disposition  = ""
  }

  depends_on = [google_bigquery_job.telemetry_atif_events]

  # A failed DDL job still creates the job resource, so check its result here. A wrong
  # location is the usual cause: `CREATE SCHEMA IF NOT EXISTS` is then a silent no-op.
  lifecycle {
    postcondition {
      condition     = length(self.status[0].error_result) == 0
      error_message = "BigQuery DDL failed: ${jsonencode(self.status[0].error_result)}. Fix the cause (for example the existing dataset's location differs from var.region), then run: terraform apply -replace='random_id.telemetry_job[\"${each.key}\"]'"
    }
  }
}

# Dependents wait on this with depends_on and read the plan-time name, not an output:
# an unknown dataset_id would replace their tables, and the rows in them, on upgrade.
resource "terraform_data" "telemetry_ready" {
  for_each = local.deploy_project_ids
  input      = local.telemetry_dataset_ids[each.key]
  depends_on = [google_bigquery_job.telemetry_trajectory_summaries]
}

# Projects from before this file: the dataset was a Terraform resource. Forget it
# without deleting it; the jobs above keep it.
removed {
  from = google_bigquery_dataset.telemetry_dataset
  lifecycle {
    destroy = false
  }
}

# The agent's identity writes to this dataset only; project IAM holds jobUser, not a data role.
resource "google_bigquery_dataset_iam_member" "agent_telemetry_writer" {
  for_each = local.deploy_project_ids
  project    = each.value
  dataset_id = local.telemetry_dataset_ids[each.key]
  role       = "roles/bigquery.dataEditor"
{%- if not cookiecutter.agent_identity_enabled %}
  member     = "serviceAccount:${google_service_account.app_sa[each.key].email}"
{%- elif cookiecutter.deployment_target == 'cloud_run' %}
  member     = local.agent_identity_principals[each.key]
{%- else %}
  member     = "principal://${google_vertex_ai_reasoning_engine.app[each.key].spec[0].effective_identity}"
{%- endif %}
  depends_on = [google_bigquery_job.telemetry_dataset]
}

# The CI/CD runner checks this dataset, runs idempotent DDL, and reconciles
# writer access during `agents-cli deploy` so catalog records keep trajectories.
resource "google_bigquery_dataset_iam_member" "cicd_telemetry_admin" {
  for_each   = local.deploy_project_ids
  project    = each.value
  dataset_id = local.telemetry_dataset_ids[each.key]
  role       = "roles/bigquery.dataOwner"
  member     = "serviceAccount:${google_service_account.cicd_runner_sa.email}"
  depends_on = [google_bigquery_job.telemetry_dataset]
}
{%- else %}

# BigQuery dataset for telemetry external tables
resource "google_bigquery_dataset" "telemetry_dataset" {
  for_each      = local.deploy_project_ids
  project       = each.value
  dataset_id    = replace("${local.env_service_names[each.key]}_telemetry", "-", "_")
  friendly_name = "${local.env_service_names[each.key]} Telemetry"
  location      = var.region
  description   = "Dataset for GenAI telemetry data stored in GCS"
  depends_on    = [resource.google_project_service.cicd_services, resource.google_project_service.deploy_project_services]
}
{%- endif %}

# BigQuery connection for accessing GCS telemetry data
resource "google_bigquery_connection" "genai_telemetry_connection" {
  for_each      = local.deploy_project_ids
  project       = each.value
  location      = var.region
  connection_id = "${var.project_name}-genai-telemetry${local.env_suffix[each.key]}"
  friendly_name = "${local.env_service_names[each.key]} GenAI Telemetry Connection"

  cloud_resource {}

  depends_on = [resource.google_project_service.cicd_services, resource.google_project_service.deploy_project_services]
}

# Wait for the BigQuery connection service account to propagate in IAM
resource "time_sleep" "wait_for_bq_connection_sa" {
  for_each = local.deploy_project_ids

  create_duration = "10s"

  depends_on = [google_bigquery_connection.genai_telemetry_connection]
}

# Grant the BigQuery connection service account access to read from the logs bucket
resource "google_storage_bucket_iam_member" "telemetry_connection_access" {
  for_each = local.deploy_project_ids
  bucket   = google_storage_bucket.logs_data_bucket[each.value].name
  role     = "roles/storage.objectViewer"
  member   = "serviceAccount:${google_bigquery_connection.genai_telemetry_connection[each.key].cloud_resource[0].service_account_id}"

  depends_on = [time_sleep.wait_for_bq_connection_sa]
}

# ====================================================================
# Log Sinks — route GenAI logs directly to BigQuery
# ====================================================================

# Log sink to route GenAI telemetry logs directly to BigQuery
resource "google_logging_project_sink" "genai_logs_to_bq" {
  for_each    = local.deploy_project_ids
  name        = "${var.project_name}-genai-logs${local.env_suffix[each.key]}"
  project     = each.value
  destination = "bigquery.googleapis.com/projects/${each.value}/datasets/${ {{- ds_id -}} }"
  # Match GenAI completion logs on the event.name label (the log id, and hence
  # the BigQuery sink table name, varies by deployment target).
  filter      = "labels.\"event.name\"=\"gen_ai.client.inference.operation.details\" AND (labels.\"gen_ai.input.messages_ref\" =~ \".*${var.project_name}.*\" OR labels.\"gen_ai.output.messages_ref\" =~ \".*${var.project_name}.*\")"

  unique_writer_identity = true

  bigquery_options {
    use_partitioned_tables = true
  }

  depends_on = [{{ ds_dep }}]
}

# Grant log sink service accounts write access to the BigQuery dataset
resource "google_bigquery_dataset_iam_member" "genai_logs_bq_writer" {
  for_each   = local.deploy_project_ids
  project    = each.value
  dataset_id = {{ ds_id }}
  role       = "roles/bigquery.dataEditor"
  member     = google_logging_project_sink.genai_logs_to_bq[each.key].writer_identity
{%- if cookiecutter.bq_analytics %}
  depends_on = [terraform_data.telemetry_ready]
{%- endif %}
}

# ====================================================================
# Completions External Table (GCS-based)
# ====================================================================

# External table for completions data (messages/parts) stored in GCS
resource "google_bigquery_table" "completions_external_table" {
  for_each            = local.deploy_project_ids
  project             = each.value
  dataset_id          = {{ ds_id }}
  table_id            = "completions"
  deletion_protection = false

  external_data_configuration {
    autodetect            = false
    source_format         = "NEWLINE_DELIMITED_JSON"
    source_uris           = ["gs://${google_storage_bucket.logs_data_bucket[each.value].name}/completions/*"]
    connection_id         = google_bigquery_connection.genai_telemetry_connection[each.key].name
    ignore_unknown_values = true
    max_bad_records       = 1000
  }

  # Schema matching the ADK completions format
  schema = jsonencode([
    {
      name = "parts"
      type = "RECORD"
      mode = "REPEATED"
      fields = [
        { name = "type", type = "STRING", mode = "NULLABLE" },
        { name = "content", type = "STRING", mode = "NULLABLE" },
        { name = "mime_type", type = "STRING", mode = "NULLABLE" },
        { name = "uri", type = "STRING", mode = "NULLABLE" },
        { name = "data", type = "BYTES", mode = "NULLABLE" },
        { name = "id", type = "STRING", mode = "NULLABLE" },
        { name = "name", type = "STRING", mode = "NULLABLE" },
        { name = "arguments", type = "JSON", mode = "NULLABLE" },
        { name = "response", type = "JSON", mode = "NULLABLE" }
      ]
    },
    { name = "role", type = "STRING", mode = "NULLABLE" },
    { name = "index", type = "INTEGER", mode = "NULLABLE" }
  ])

  depends_on = [
    google_storage_bucket.logs_data_bucket,
    google_bigquery_connection.genai_telemetry_connection,
    google_storage_bucket_iam_member.telemetry_connection_access{%- if cookiecutter.bq_analytics %},
    terraform_data.telemetry_ready{%- endif %}
  ]
}

# ====================================================================
# GenAI Log Export Table (pre-created for the completions view)
# ====================================================================

# Pre-create the log export table so the completions_view can be created
# immediately on first deploy. Cloud Logging appends to this table via the
# sink and adds new columns as needed (BQ schema evolution).
# Labels are flattened: dots in label keys become underscores (e.g.
# gen_ai.conversation.id → labels.gen_ai_conversation_id).

resource "google_bigquery_table" "genai_logs_table" {
  for_each            = local.deploy_project_ids
  project             = each.value
  dataset_id          = {{ ds_id }}
  table_id            = {% if cookiecutter.deployment_target == 'agent_runtime' %}"aiplatform_googleapis_com_reasoning_engine_stdout"{% else %}"gen_ai_client_inference_operation_details"{% endif %}
  deletion_protection = false
  description         = "GenAI inference logs exported directly from Cloud Logging"

  time_partitioning {
    type  = "DAY"
    field = "timestamp"
  }

  # Cloud Logging BQ export schema (shared between cicd and single-project).
  # Top-level fields are camelCase (Cloud Logging's LogEntry protobuf schema).
  # Labels are snake_case (OTel attribute keys with dots flattened to underscores).
  # All fields NULLABLE to match Cloud Logging's default export behavior and
  # avoid sink write failures for optional fields (e.g. trace, spanId, labels).
  schema = file("${path.module}/../shared/genai_logs_schema.json")

  # Prevents table recreation and data loss:
  # 1. Cloud Logging appends columns (including nested fields) as entries arrive.
  # 2. Terraform reads them as drops and force-replaces the table, deleting
  #    exported logs.
  # Schema updates apply only to new tables; completions.sql cannot assume
  # columns added to genai_logs_schema.json exist on existing tables.
  lifecycle {
    ignore_changes = [schema]
  }

  depends_on = [{{ ds_dep }}]
}

# ====================================================================
# Completions View (Joins BQ log export with GCS Data)
# ====================================================================

# View that joins BigQuery log export data with GCS-stored completions data
resource "google_bigquery_table" "completions_view" {
  for_each            = local.deploy_project_ids
  project             = each.value
  dataset_id          = {{ ds_id }}
  table_id            = "completions_view"
  description         = "View of GenAI completion logs joined with the GCS prompt/response external table"
  deletion_protection = false

  view {
    query = templatefile("${path.module}/../shared/completions.sql", {
      project_id                 = each.value
      dataset_id                 = {{ ds_id }}
      completions_external_table = google_bigquery_table.completions_external_table[each.key].table_id
      genai_logs_table           = google_bigquery_table.genai_logs_table[each.key].table_id
    })
    use_legacy_sql = false
  }

  depends_on = [
    google_bigquery_table.completions_external_table,
    google_bigquery_table.genai_logs_table,
    google_logging_project_sink.genai_logs_to_bq
  ]
}
