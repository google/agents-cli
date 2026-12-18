# Cloud Run

## Service settings

The scaffold writes the service to `deployment/terraform/single-project/service.tf` (and `cicd/service.tf`). Read it for the current values of `cpu_idle` (CPU allocation), `min_instance_count` (cold starts), `max_instance_request_concurrency` and `session_affinity`. `agents-cli deploy` takes the same knobs as flags; `agents-cli deploy --help` lists them with defaults.

Requests or connections that outlive the 300s default need `--timeout` (up to 3600). An existing service keeps its timeout when the flag is unset.

For a `gcloud run deploy` option `deploy` doesn't expose, run `agents-cli deploy --dry-run`, copy the printed `gcloud` command and add the option.

## Sizing

Scale `--concurrency`, `--memory` and `--max-instances` together. Each in-flight request holds its context in memory, so raising concurrency without memory is the usual OOM cause. Tune with the scaffolded load test: high max latency means more concurrency, OOM restarts mean more memory or less concurrency.

```bash
agents-cli deploy --cpu 4 --concurrency 16 --memory 16Gi --max-instances 20
```

## Image and endpoints

Without `--image`, `agents-cli deploy` runs a source deploy (`gcloud run deploy --source .`): it uploads the project to a `run-sources-*` bucket, Cloud Build builds the `Dockerfile` into the `cloud-run-source-deploy` Artifact Registry repository, and the console shows the deployment type as Source. Pass `--image` with a prebuilt image for a Container deploy.

The project-root `Dockerfile` builds the image: a single-stage `uv` build for Python, a multi-stage build for Go. A Python project serves `uvicorn app.fast_api_app:app` on port 8080; a Go project serves the binary from `main.go`. Check those files for the routes.

## Sessions

When the framework's template offers a session store, it's picked when the target is added; the framework's skill lists the options (on ADK, `--session-type`: in memory, Cloud SQL or managed sessions).

Cloud SQL deployed without Terraform (for example `gcloud run deploy --add-cloudsql-instances`) needs `roles/cloudsql.client` on the runtime service account, or connections fail with `cloudsql.instances.get` errors. Terraform-managed setups grant it already.

## Auth, ingress and IAP

The service deploys with `--no-allow-unauthenticated` for new services. Updates check the service's IAM policy and pass `--no-allow-unauthenticated` if `allUsers` or `allAuthenticatedUsers` holds `roles/run.invoker` (or if the policy read fails), omitting it for already-private services so `roles/run.developer` needs no `setIamPolicy`. Every request needs an identity token. `agents-cli run --url` mints one. For curl, send `Authorization: Bearer $(gcloud auth print-identity-token)`. A 403 while testing usually means the header is missing.

To test through a local proxy:

```bash
gcloud run services proxy SERVICE_NAME --region REGION --project PROJECT
# in another shell
agents-cli run --url http://127.0.0.1:8080 --mode a2a "Hello"
```

Ingress defaults to `all`. Restrict it with `agents-cli deploy --ingress internal` (VPC only) or `--ingress internal-and-cloud-load-balancing` (VPC plus Cloud Load Balancing); projects whose org policy `constraints/run.allowedIngress` rejects `all` need one of these. The `run.app` URL, and `gcloud run services proxy` which goes through it, then answer 404 from outside the VPC. Update `ingress` in `service.tf` too when Terraform owns the service, or `terraform apply` resets it.

`agents-cli deploy --iap` puts Identity-Aware Proxy in front of the service, so only authorized Google accounts reach it. Manage access in the [IAP settings](https://cloud.google.com/run/docs/securing/identity-aware-proxy-cloud-run#manage_user_or_group_access).

VPC connectors aren't configured. Add them in custom Terraform (`references/terraform.md`).

## Rollback

The main path is git: fix, commit and push, and CI/CD deploys through staging to prod. For an immediate rollback, shift traffic to an earlier revision:

```bash
gcloud run revisions list --service=SERVICE_NAME --region=REGION
gcloud run services update-traffic SERVICE_NAME --to-revisions=REVISION_NAME=100 --region=REGION
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| Slow cold starts | `min_instance_count > 0` in `service.tf`, or `deploy --min-instances 1` |
| 503 errors | Check memory and CPU limits, raise max instances, read the crash logs |
| Agent not responding | `gcloud logging read "resource.type=cloud_run_revision AND resource.labels.service_name=SERVICE" --project=PROJECT --limit=50` |
