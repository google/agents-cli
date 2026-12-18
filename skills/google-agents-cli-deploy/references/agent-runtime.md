# Agent Runtime

## How deploy works

`agents-cli deploy` uploads the project and Agent Runtime builds the image from the project-root `Dockerfile` (required unless you pass a prebuilt `--image`; scaffolded projects ship one). The same image serves Cloud Run. File selection honors the project-root `.gcloudignore`, else the project-root `.gitignore`.

1. `deploy` packages the files and starts the create or update.
2. Agent Runtime builds the image and creates or updates the agent.
3. `deploy` writes `.agents-cli/deployment_metadata.json` (or legacy `deployment_metadata.json`) with the resource name.
4. For A2A projects, `deploy` copies the served agent card to the engine's `spec.agent_card`, where Agent Registry reads it.

To deploy an image you already built, pass `--image <artifact-registry-uri>`: no `Dockerfile` or upload is needed, the image must be readable by the Agent Runtime service agent (`roles/artifactregistry.reader`), and `--build-args` can't be combined with it. An existing agent can't switch between source and image deploys (Terraform-created agents are source builds), so pick one per agent. On the first deploy of a new Agent Identity agent the image starts once before env vars and secrets apply, so it must start without them.

There is no `gcloud` command for Agent Runtime: deploy with `agents-cli deploy` and query with `agents-cli run --url`.

Deploys take 5 to 10 minutes. A timed-out or cancelled command keeps running server-side: run `agents-cli deploy --status` every minute until it reports success or failure. `--no-wait` starts the deploy and returns at once; `--status` then writes `.agents-cli/deployment_metadata.json`, stores an A2A project's agent card (as a normal deploy does) and prints the normal success output. If the agent was created but the metadata is missing, write the resource name into the file's `remote_agent_runtime_id` by hand.

`--update-only` fails instead of creating a new agent when none exists. Use it when Terraform created the agent and `deploy` must only update it.

## Languages and frameworks

Python and Go projects deploy. The Python container runs `uvicorn app.fast_api_app:app`; the Go container runs the binary built from `main.go`. Check those files for the routes the app serves.

`deploy` labels the agent with the manifest's `framework`; `--framework` overrides it. The label picks the Console playground and the runtime contract the agent declares. Terraform keeps its own copy, `agent_framework` in `deployment/terraform/*/variables.tf`, so edit both or the next `terraform apply` restores the old label.

Some frameworks lose Agent Runtime features, such as the Console playground, the Console session view or `publish gemini`; the framework's skill says which, and which target to use instead.

## The `/api` passthrough

Agent Runtime exposes the container's HTTP routes under `/api`:

```
https://{location}-aiplatform.googleapis.com/reasoningEngines/v1/{resource}/api/{container_path}
```

`{resource}` is the full `projects/.../reasoningEngines/...` name. `agents-cli deploy` prints the `/api` passthrough base URL (`HTTP Passthrough URL: ...`) on every Agent Runtime deploy, and `agents-cli deployments list` prints it for each engine. The A2A card of a Python project is at `.../api/a2a/{app_name}/.well-known/agent-card.json`, where `{app_name}` is `create_params.app_name` in `.agents-cli/manifest.yaml` (or legacy `agents-cli-manifest.yaml`; projects from before that key use the basename of the agent directory, `my_agent` for `src/my_agent`). `deploy` prints the card URL for A2A projects on success, and `run --url ... --mode a2a` builds it from an Agent Runtime URL. Both authenticate with your Google credentials. Event triggers (Pub/Sub push, Eventarc) reach container routes through the same prefix.

- **Avoid `/healthz` for liveness probes:** `GET .../api/healthz` is intercepted by Google's frontend and returns a Google HTML 404 without reaching the container. Probe `/api/openapi.json` (or a non-`/healthz` route such as `/api/health`) instead.
- **Avoid `/api/...` route prefixes inside the container:** Agent Runtime already mounts the container under `/api`, so a container route `/api/foo` becomes double-prefixed (`.../reasoningEngines/v1/{resource}/api/api/foo`). Mount container routes at the root (for example `/foo`) instead.

## Gotchas

- **`PATCH` env var constraints:** Vertex AI treats `GOOGLE_CLOUD_PROJECT` (and `PORT` when using `--image`) as reserved and rejects them in `deployment_spec.env` with HTTP 400 `FAILED_PRECONDITION` (`agents-cli deploy` strips them automatically). `GOOGLE_CLOUD_LOCATION` is not reserved and can be overridden for model routing (for example `global`). Empty-string env var values (`""`) are also rejected with HTTP 400 `INVALID_ARGUMENT`; omit empty keys (or remove them with `--remove-env-vars`) rather than setting them to `""`.
- **Global models vs. regional runtime and sessions:** Gemini 3.1 and Gemini 4 models require `GOOGLE_CLOUD_LOCATION=global`, whereas `VertexAiSessionService` and Agent Runtime deployment itself require a regional location (for example `us-central1`). Pass `location=os.environ.get("GOOGLE_CLOUD_AGENT_ENGINE_LOCATION", ...)` (the regional Agent Runtime location) to `VertexAiSessionService` while setting `GOOGLE_CLOUD_LOCATION=global` for Gemini 3.1 and Gemini 4 model calls.
- **BYOC engines deployed outside `agents-cli deploy`:** Engines created directly through Vertex AI or Terraform appear as `unlisted` in ACC until registered with `agents-cli hub add`.

## .agents-cli/deployment_metadata.json

`deploy` records `remote_agent_runtime_id` (the full `projects/.../reasoningEngines/...` name), `deployment_target`, `is_a2a`, `language`, `agent_directory`, `app_name` and a timestamp. Later deploys read it to update instead of create; `run --url` and `publish gemini` read the resource name from it. Cloud Run doesn't use it. Legacy projects keep `deployment_metadata.json` at the repo root.

Keep it out of git: add `deployment_metadata.json` to `.gitignore` (the base templates ignore only `deployment_metadata.json.lock`). `deploy` checks that a recorded ID matches the target project, region and service name before updating, and falls back to lookup by display name when absent. <!-- remove when the base templates gitignore deployment_metadata.json -->

## Terraform

The agent is `google_vertex_ai_reasoning_engine` in `deployment/terraform/single-project/service.tf` (and `cicd/service.tf`). Its `lifecycle.ignore_changes` covers `container_spec`, `source_code_spec`, `deployment_spec` and `agent_card`, because `deploy` and CI/CD update the image and the A2A agent card, not Terraform. Keep that block. The resource uses the `google-beta` provider, the only one with `spec.agent_card`. A `service.tf` from an older agents-cli lacks `spec[0].agent_card` in `ignore_changes`: a `terraform apply` that changes `spec` then clears the card and Agent Registry stops listing the agent as A2A. Run `agents-cli scaffold upgrade`, or rerun `agents-cli deploy` after such an apply.

Env vars come from `agents-cli deploy` for imperative deploys and from `service.tf` for Terraform-managed ones. A `deploy` update keeps env vars already on the agent, `service.tf`'s included; the values you pass win for their keys.

CI/CD pipelines run the same `agents-cli deploy`; Cloud Run and GKE pipelines pass `--image` to it.

## Test

```bash
agents-cli run --url https://LOCATION-aiplatform.googleapis.com/v1/projects/PROJECT/locations/LOCATION/reasoningEngines/ID --mode a2a "Hello"
```

Add `-v` for full event payloads, `-H "Key: Value"` to override auth.

## Sizing

Scale `--concurrency`, `--memory` and `--max-instances` together (defaults in `agents-cli deploy --help`). `--min-instances` defaults to 0, so the first request after idle waits for a cold start; set it to 1 or more when latency matters, and the instances bill while idle. Each in-flight request holds its context in memory, so raising concurrency without memory is the usual OOM cause. Tune with the scaffolded load test: high max latency means more concurrency, OOM restarts mean more memory or less concurrency.

```bash
agents-cli deploy --cpu 4 --concurrency 16 --memory 16Gi --min-instances 1 --max-instances 20
```

A Terraform-created agent starts with the sizes in `service.tf`; later deploys keep any size you don't pass. Light agents can raise concurrency to 16 to 32 after a load test: [Optimize and scale](https://docs.cloud.google.com/gemini-enterprise-agent-platform/scale/runtime/optimize-and-scale#underutilized-workers).

## Networking

Agent Runtime can't reach your VPC by default. Create a [network attachment](https://cloud.google.com/vpc/docs/create-manage-network-attachments) and deploy with `--network-attachment`; add `--dns-peering-domain`, `--dns-peering-project` and `--dns-peering-network` for private DNS. PSC settings are fixed after creation: changing them means deleting and redeploying the agent, which loses its resource ID and managed sessions, so ask the user first. [PSC interface docs](https://cloud.google.com/gemini-enterprise-agent-platform/scale/runtime/private-service-connect-interface).

## Identity

The manifest's `create_params.agent_runtime.identity_default` picks a new agent's identity. With `agent_identity` (new projects), the agent runs as its own [Agent Identity](https://docs.cloud.google.com/gemini-enterprise-agent-platform/scale/runtime/agent-identity) principal, which `deploy` prints, and ignores `--service-account`. A `deploy` that creates the agent grants the principal baseline roles; Terraform grants `agent_identity_roles`. Grant anything else, Secret Manager included, to that principal. With `service_account` or no key, the agent runs as `--service-account`, else the Reasoning Engine service agent.

`--agent-identity` or `--no-agent-identity` switches an existing agent; passing neither keeps its identity. Agent Gateway binding needs Agent Identity.

## Frontend

Agent Runtime has no IAP. For a custom UI, deploy the frontend separately (Cloud Run or Cloud Storage) and call the Agent Runtime API from it.

## Rollback

Agent Runtime has no revisions. Fix the code and redeploy, or push the fix through CI/CD.

## Logs

```bash
agents-cli deployments logs --agent <name> --environment <env>
gcloud logging read "resource.type=aiplatform.googleapis.com/ReasoningEngine" --project=PROJECT --limit=50
```
