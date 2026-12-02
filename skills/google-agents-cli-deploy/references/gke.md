# GKE

## How deploy works

GKE runs the project's container (same `Dockerfile` as Cloud Run) on a GKE Autopilot cluster with private nodes. `agents-cli deploy` runs targeted Terraform, builds and pushes the image to Artifact Registry, and applies it; `--cluster-name` picks the cluster. CI/CD runs `agents-cli deploy --image`, which skips Terraform and updates the image and env vars with `kubectl`, so env vars it sets last until the next `terraform apply`. A deploy without `--image` runs a targeted `terraform apply` first, which resets env vars to Terraform's; keep lasting ones in `.env` or Terraform. `--service-name`, `--secrets` and the sizing flags don't apply: Terraform owns names and sizes.

Terraform also provisions the network: a VPC, a subnet and Cloud NAT for private node egress.

## Kubernetes resources

All live in Terraform, in `deployment/terraform/single-project/service.tf` and `cicd/service.tf`:

| Resource | Purpose |
|---|---|
| `kubernetes_deployment_v1` | Pod spec, resources, probes, env vars, optional Cloud SQL proxy sidecar |
| `kubernetes_service_v1` | Internal LoadBalancer on port 8080 |
| `kubernetes_horizontal_pod_autoscaler_v2` | 2 to 10 replicas at 70% CPU |
| `kubernetes_pod_disruption_budget_v1` | `minAvailable: 1` |
| `kubernetes_service_account_v1` | Workload Identity |
| `kubernetes_namespace_v1` | App namespace |
| `kubernetes_secret_v1` | DB password (Cloud SQL only) |

Size the deployment by editing the resource requests and the autoscaler.

## Workload Identity

The Kubernetes service account is annotated with the `app_sa` email and bound through `iam.workloadIdentityUser` in Terraform, so pods run as `app_sa` without keys. Grant `app_sa` the roles the agent needs, Secret Manager access included.

## Sessions

When the framework's template offers a session store, it's picked at scaffold time; the framework's skill lists the options (on ADK, `--session-type`). Cloud SQL sessions run a Cloud SQL proxy sidecar in the pod.

## Test

The LoadBalancer is internal (the `cloud.google.com/load-balancer-type: "Internal"` annotation): reachable inside the VPC, for pod-to-pod A2A, but not from outside. Port-forward to test:

```bash
kubectl port-forward svc/SERVICE_NAME 8080:8080 -n NAMESPACE &
curl "http://127.0.0.1:8080/"
agents-cli run --url http://127.0.0.1:8080 --mode a2a "Hello"
```

## Rollback

```bash
kubectl rollout undo deployment/DEPLOYMENT_NAME -n NAMESPACE
kubectl rollout status deployment/DEPLOYMENT_NAME -n NAMESPACE
```
