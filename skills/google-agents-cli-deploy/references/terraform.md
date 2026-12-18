# Terraform, service accounts and IAM

## Contents

- Where custom Terraform goes
- Granting roles
- Event-driven patterns
- Remote state
- Importing existing resources
- Runtime and pipeline identities
- Data residency
- 403s and other errors

## Where custom Terraform goes

| Scope | Directory | Apply with |
|---|---|---|
| One project | `deployment/terraform/single-project/` | `agents-cli infra single-project --apply` |
| Staging and prod | `deployment/terraform/cicd/` | `agents-cli infra cicd --apply` (the pipelines deploy code, not Terraform) |

`agents-cli infra show` prints the single-project outputs (service account email, bucket names, deployed resource names).

Both `--apply` paths run `terraform apply -auto-approve` and ask nothing. Run the command without `--apply` first, show the user the plan summary (what it adds, changes and destroys, replacements above all), and apply only after an explicit yes. The same goes for any `terraform apply` you run by hand.

## Granting roles

Grant each custom resource's role to the runtime identity ("Runtime and pipeline identities" below): `serviceAccount:${google_service_account.app_sa.email}`, or on an Agent Identity project `principal://${google_vertex_ai_reasoning_engine.app.spec[0].effective_identity}`.

In `cicd/`, resources land in both staging and prod. Loop over `local.deploy_project_ids` and index dependents with `[each.key]`:

```hcl
resource "google_pubsub_topic_iam_member" "app_publisher" {
  for_each = local.deploy_project_ids
  topic    = google_pubsub_topic.events[each.key].name
  project  = each.value
  role     = "roles/pubsub.publisher"
  member   = "serviceAccount:${google_service_account.app_sa[each.key].email}"
  # Agent Identity: "principal://${google_vertex_ai_reasoning_engine.app[each.key].spec[0].effective_identity}"
}
```

Grant on the resource (`google_<resource>_iam_member`), not project-wide (`google_project_iam_member`), when the resource type supports it. A secret, for example:

```hcl
resource "google_secret_manager_secret_iam_member" "app_api_key" {
  project   = var.project_id
  secret_id = "MY_API_KEY"
  role      = "roles/secretmanager.secretAccessor"
  member    = "principal://${google_vertex_ai_reasoning_engine.app.spec[0].effective_identity}"
  # Service account: "serviceAccount:${google_service_account.app_sa.email}"
}
```

In `cicd/`, create the secret in both deploy projects and loop this grant over `local.deploy_project_ids`: `cicd.md`, *Secrets*.

Who gets the secret grant:
- Agent Runtime, `agent_identity`, with Terraform: `infra single-project --apply` creates the principal. Add the IAM member before `--apply`, or grant afterwards.
- Agent Runtime, `agent_identity`, without Terraform: deploy without `--secrets`, grant the `principal://...` it prints, then redeploy with `--secrets`.
- Agent Runtime, `service_account`: grant to `app_sa`, or to `service-PROJECT_NUMBER@gcp-sa-aiplatform-re.iam.gserviceaccount.com` if deployed without `--service-account`.
- Cloud Run: grant to `app_sa`.

Adding a role to `agent_identity_roles` or `app_sa_roles` grants it on the whole project: for `roles/secretmanager.secretAccessor` that opens every secret in it.

BigQuery dataset IDs can't contain hyphens: use `replace(var.project_name, "-", "_")`.

## Event-driven patterns

Point triggers at the route your app serves for events (`TRIGGER_PATH` below); the framework's skill names its trigger routes (on ADK, call the Skill tool with `google-agents-cli-adk-code` and read `references/adk-deploy.md`).

- Cloud Storage via Eventarc: create the bucket and a `google_eventarc_trigger` whose `destination.cloud_run_service.path` is `TRIGGER_PATH`; grant `roles/eventarc.eventReceiver` to the app service account.
- Pub/Sub: create the topic and a push subscription to `TRIGGER_PATH`; grant `roles/iam.serviceAccountTokenCreator` for push auth.
- BigQuery remote function: see `references/batch-inference.md`.
- Cloud SQL sessions: the scaffold sets them up when the template offers them (on ADK, `--session-type cloud_sql`); add tables with migration scripts.

On Agent Runtime the same routes sit behind the `/api` passthrough (`references/agent-runtime.md`).

## Remote state

`infra cicd` creates the `<cicd-project>-terraform-state` bucket and writes `backend.tf` into `cicd/` (prefix `<repo>/prod`) and `single-project/` (prefix `<repo>/dev`). `--local-state` keeps state in `deployment/terraform/cicd/terraform.tfstate` instead; that suits one developer and breaks for teams.

Without `infra cicd`, `single-project/` has no backend. Before the first `--apply` of anything beyond a demo, create a bucket and add a `backend.tf`.

Which bucket dev uses depends on what comes next:
- Dev only, no CI/CD planned: a bucket in the dev project, `PROJECT_ID-terraform-state`.
- CI/CD later: `infra cicd` rewrites `single-project/backend.tf` to `<cicd-project>-terraform-state` with prefix `<repo>/dev`, whatever it held. Use that bucket and prefix from the start, so the rewrite changes nothing. Otherwise dev's state stays in the old bucket and the next dev apply starts from empty state, then fails with 409s or creates duplicates.

Create the bucket in the CI/CD project (defaults to prod). `infra cicd` accepts a bucket that already exists there:

```bash
gcloud storage buckets create gs://CICD_PROJECT-terraform-state --project=CICD_PROJECT \
  --location=REGION --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets update gs://CICD_PROJECT-terraform-state --versioning
```

```hcl
# deployment/terraform/single-project/backend.tf
terraform {
  backend "gcs" {
    bucket = "CICD_PROJECT-terraform-state" # or PROJECT_ID-terraform-state for dev only
    prefix = "REPO_NAME/dev"
  }
}
```

If dev state already sits in another bucket, run `terraform init -migrate-state` in `single-project/` after `infra cicd` rewrites the file.

## Importing existing resources

A 409 or "already exists" means the resource exists outside Terraform state. Import it (except the BigQuery Agent Analytics telemetry dataset, `agent_events` and `trajectory_summaries`: Terraform creates them with idempotent DDL jobs, so an existing one is kept and nothing needs importing. If a job fails, apply fails with the cause, often a dataset location that differs from `var.region`; fix it, then `terraform apply -replace=random_id.telemetry_job`):

```bash
cd deployment/terraform/single-project
terraform import google_cloud_run_v2_service.app projects/PROJECT_ID/locations/REGION/services/SERVICE_NAME
terraform import google_service_account.app_sa projects/PROJECT_ID/serviceAccounts/SA_EMAIL
terraform import google_secret_manager_secret.my_secret projects/PROJECT_ID/secrets/SECRET_NAME
```

Then run `terraform plan`, fix drift, and show the user the plan before applying.

## Runtime and pipeline identities

- The deployed agent's identity, one per environment. With `identity_default: agent_identity` (new projects, both targets), it's the agent's own `principal://...` with roles in `agent_identity_roles`. On Agent Runtime Terraform makes no `app_sa`, so `infra show` prints no `app_service_account_email`; on Cloud Run it still makes `app_sa` for the deploy-time secret check. Otherwise it's `app_sa` with roles in `app_sa_roles`. Both lists are in `variables.tf`, the bindings in `iam.tf`.
- `cicd_runner_sa`, in the CI/CD project (defaults to prod): the pipeline identity. It needs roles in both staging and prod.

Cross-project grants (Cloud Run service agents, Artifact Registry reads) are in `deployment/terraform/cicd/iam.tf`.

## Data residency

Only when the user says data must stay in a region or jurisdiction:
- The model: the templates call it at `global`, which may process a request anywhere and gives no residency guarantee. Point it at the region (for example `europe-west4`) or the jurisdiction (`eu` or `us`) where the framework's skill says (ADK: the adk-code skill's `references/adk-deploy.md`, *Data residency*). Then check the model answers there with `agents-cli run "<prompt>"`: not every model is served in every location.
- Infrastructure: `infra` and `deploy` use one region, from `--region` or the manifest, and the telemetry dataset follows it.
- Evals: grade with `--region` (the eval skill's `references/metrics-guide.md`). `eval analyze` runs only at `global`: skip it.

## 403s and other errors

| Symptom | Cause and fix |
|---|---|
| "Permission denied on Cloud Run" | `cicd_runner_sa` lacks the deploy role in the target project |
| "Cannot act as service account" | Missing `iam.serviceAccountUser` on `app_sa` |
| "Secret access denied" | The runtime identity lacks `secretmanager.secretAccessor`: the Agent Identity principal, or `app_sa` (not the default compute account) |
| Cloud SQL "Not authorized" | The runtime service account lacks `roles/cloudsql.client` (manual deploys only) |
| "Artifact Registry read denied" | The Cloud Run service agent lacks read access in the CI/CD project |
| 403 right after a grant | IAM propagation: wait a few minutes, don't grant again |
| State locked | Usually a CI/CD run or a teammate is applying: wait for it. Only once the user confirms nothing is applying, and agrees, run `terraform force-unlock LOCK_ID` in the Terraform directory, without `-force`, and answer its prompt. Unlocking during a live apply corrupts the state |
| Resource exists but `gcloud` doesn't show it | `terraform state list`. Resources made by `null_resource` with `local-exec` (for example BigQuery linked datasets) don't appear in `gcloud` |
