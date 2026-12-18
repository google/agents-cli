# CI/CD with `infra cicd`

## Prerequisites

1. The project is outside any gitignored directory.
2. The user gave the staging and prod project IDs, and optionally a separate CI/CD project (`--cicd-project`, defaults to prod).
3. A GitHub repository name and owner. `--repository-owner` defaults to your `gh` user; set it for an organization.
4. The project has CI/CD files. A prototype gets them from `agents-cli scaffold enhance . --cicd-runner <runner>`; if `agents-cli info` shows deployment target `none`, add `--deployment-target <target>`, or `enhance` records the runner and adds no files. <!-- remove the `none` clause when enhance --cicd-runner on deployment_target none asks for a target -->
5. GitHub Actions: `gh auth login` done. Cloud Build: a classic (`ghp_`) GitHub PAT with `repo` and `read:user` scopes (plus `read:org` for an organization installation) and an app installation ID, or `-i` for the OAuth flow. Neither `gh auth token` (`gho_`) nor fine-grained PATs (`github_pat_`) work for Cloud Build connections.
6. Cloud Build with `-i` only: `roles/secretmanager.admin` for the Cloud Build service agent (`service-PROJECT_NUMBER@gcp-sa-cloudbuild.iam.gserviceaccount.com`) in the CI/CD project, because `gcloud` creates the connection's secret. With a PAT, Terraform grants that agent `secretAccessor` on the `github-pat` secret alone; add no project-wide role.

## Run

```bash
agents-cli infra cicd \
  --staging-project STAGING_PROJECT \
  --prod-project PROD_PROJECT \
  --repository-name REPO_NAME \
  --cicd-runner github_actions
```

Without `--apply`, `infra cicd` runs a read-only `terraform plan` with no cloud or file writes. Show the user the plan summary. Add `--apply` only after an explicit yes. On `--apply`, it:
- Creates the `<cicd-project>-terraform-state` bucket (versioned) if it's missing, unless `--local-state`.
- Rewrites `backend.tf` in `cicd/` (prefix `<repo>/prod`) and `single-project/` (prefix `<repo>/dev`), replacing any backend already there (`terraform.md`, *Remote state*).
- Replaces `cicd/vars/env.tfvars` whole, and with `--dev-project` replaces `single-project/vars/env.tfvars` with only `project_id`. Re-add values you set there, such as `region` and `project_name`, or keep them as `variables.tf` defaults. <!-- remove when infra cicd merges into existing tfvars -->
- Cloud Build: creates or updates the `github-pat` secret in the CI/CD project from the PAT, or with `-i` creates the Cloud Build GitHub connection.
- Records `staging` and `prod` (and `dev` with `--dev-project`) in `.agents-cli/manifest.yaml` (or legacy `agents-cli-manifest.yaml`) under `create_params.environments` (commit the updated manifest so teammates and CI share the environments) and adds those projects to local `hub.yaml` for Agent Command Center.

Then it runs `terraform apply -auto-approve` with no prompt, for `cicd/` and, with `--dev-project`, `single-project/`. In the staging and prod projects (and the CI/CD project) `--apply` creates:
- APIs, the `cicd_runner_sa` pipeline identity, a `pr_checks_sa` with only `pr_checks_roles` and model predict in the CI/CD project (no deploy roles), each environment's runtime identity grants (`app_sa`, or Agent Identity roles), and their IAM bindings.
- Per-environment logs buckets, the target's service and telemetry resources, and on Cloud Run an Artifact Registry repository.
- GitHub Actions: a Workload Identity pool and provider, repository secrets and variables (WIF IDs, project IDs, service accounts), and a `production` environment. Cloud Build: the GitHub connection (PAT mode), the repository link, and the PR, staging and production triggers.
- With `--create`, a private GitHub repository.

It expects to exist already: the staging, prod and CI/CD projects, the GitHub repository unless `--create`, `gh` logged in, and for Cloud Build the GitHub app installed on the repository.

Rerunning with the same flags is idempotent: the bucket and secret are reused and Terraform applies only the difference. Drop `--create` on reruns, or the command stops because the repository exists.

Add `--create` to make a new GitHub repository; without it the command checks that the repository exists. For Cloud Build, use `--cicd-runner google_cloud_build --github-app-installation-id ID` with a classic `ghp_` PAT (`repo` and `read:user` scopes, plus `read:org` for an organization installation) in `$GH_TOKEN` (or `$GITHUB_TOKEN`), which `--github-pat` reads; do not use `gh auth token` (`gho_`) or a fine-grained PAT (`github_pat_`), and never pass the token as an argument. If the user pastes it in chat anyway, keep going: set `GH_TOKEN` for that one command only, put it in no file, commit or log, and ask them to rotate it after setup. `agents-cli infra cicd --help` lists the rest.

## Runners

| Runner | For | Against |
|---|---|---|
| `github_actions` | No PAT, uses `gh auth`, fully automated | Needs the GitHub CLI logged in |
| `google_cloud_build` | Native to Google Cloud | Needs a PAT and app installation ID in programmatic mode |

Without `--cicd-runner`, `infra cicd` detects the runner from the scaffolded files: `wif.tf` and `github.tf` in `deployment/terraform/cicd/` mean `github_actions`, otherwise `google_cloud_build`.

Using GitLab CI, CircleCI, Bitbucket Pipelines or another CI system? See *Other git hosts and CI tools* below.

## Secrets

`infra cicd` creates no application secrets, and the scaffolded deploy steps pass no `--secrets`, so a secret set up for dev never reaches staging or prod. Before the first push, for each secret the agent reads on Agent Runtime or Cloud Run:

1. The user creates the secret in both deploy projects from their shell; never take the value in chat. The Secret Manager API is enabled there only with Cloud SQL sessions (on ADK, `--session-type cloud_sql`):

```bash
for p in STAGING_PROJECT PROD_PROJECT; do
  gcloud services enable secretmanager.googleapis.com --project="$p"
  echo -n "$API_KEY" | gcloud secrets create MY_API_KEY --project="$p" --data-file=-
done
```

2. Grant the runtime identity of each environment on that one secret, in a new file in `deployment/terraform/cicd/`:

```hcl
resource "google_secret_manager_secret_iam_member" "app_api_key" {
  for_each  = local.deploy_project_ids
  project   = each.value
  secret_id = "MY_API_KEY"
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.app_sa[each.key].email}"
  # Agent Identity: "principal://${google_vertex_ai_reasoning_engine.app[each.key].spec[0].effective_identity}"
}
```

Apply it with `infra cicd`: plan first, and `--apply` only after the user approves the plan (*Run* above). The secret must exist before the apply.

3. Add `--secrets "API_KEY=MY_API_KEY"` to the `agents-cli deploy` command in every deploy step:
   - GitHub Actions: the step named "Deploy to ..." in `.github/workflows/staging.yaml` and in `.github/workflows/deploy-to-prod.yaml`.
   - Cloud Build: the `deploy-staging` step in `.cloudbuild/staging.yaml` and the deploy step (`trigger-deployment`, or `deploy-prod` in Java) in `.cloudbuild/deploy-to-prod.yaml`.

Done when both deploy projects hold the secret, each runtime identity has `secretAccessor` on it, and every pipeline deploy step passes `--secrets`.

## Pipeline stages

1. CI, on each pull request: unit and integration tests, run as `pr_checks_sa`. Only pushes and dispatches on `main` can act as `cicd_runner_sa`. Cloud Build holds PRs from outside contributors until a collaborator comments `/gcbrun`, and logs them to Cloud Logging only. If PR tests need more than Gemini (BigQuery, Cloud SQL), add roles to `pr_checks_roles`.
2. Staging CD, on merge to `main`: build, deploy to staging, load test.
3. Production CD, after staging succeeds: deploy to prod, often behind a manual approval.

`infra cicd` deploys nothing. Pushing to `main` deploys to staging: run the approval gate in SKILL.md section 2 and confirm the push with the user first.

Run `git status` first and stage only source and config files. Check that `.env`, `*.tfstate`, `deployment_metadata.json` and key files stay out:

```bash
git add app tests deployment .agents-cli/manifest.yaml pyproject.toml uv.lock  # adjust to the project's files
git commit -m "Initial agent implementation"
git push origin main
```

Staging CD runs only when a filtered path changes, so the first push after `infra cicd` may start nothing:
- Python: the agent directory (`app/**`), `tests/**`, `deployment/**`, `uv.lock`.
- Go: the agent directory, `e2e/**`, `deployment/**`, `go.mod`, `go.sum`.

## Gate prod on evals

Generated pipelines add no eval step. To block a production deploy when evals fail:

1. Set numeric thresholds in `eval_config.yaml` (metrics without a threshold exit 0).
2. Run `agents-cli eval run --url "$STAGING_URL"` after the staging deploy and before the prod deploy step.

Exit codes: `0` pass, `1` fail, `2` inconclusive. A non-zero exit fails the build and stops the prod deploy.

## Approve production

Ask the user and wait for an explicit yes to deploy to production before approving. A coding agent never approves a production deploy on its own.

- GitHub Actions: open the production workflow run, choose "Review deployments" and approve the `production` environment.
- Cloud Build: the production trigger runs in the CI/CD project (defaults to prod) and region, so name both. Approve in the Console (Cloud Build, *History*, the pending build, *Approve*), or with the alpha command: the beta `gcloud beta builds approve` reaches only global builds.

```bash
gcloud builds list --project=CICD_PROJECT --region=REGION --filter="status=PENDING"
gcloud alpha builds approve BUILD_ID --project=CICD_PROJECT --location=REGION
```

## Other git hosts and CI tools

`infra cicd` wires GitHub Actions and Cloud Build on GitHub only: it needs `gh`, the Terraform `github` provider, and a GitHub source repo for both runners. For GitLab CI, CircleCI, Bitbucket Pipelines or another CI system:
1. Generate the base Terraform and pipeline files with `agents-cli scaffold enhance --cicd-runner <runner>` (plus `--deployment-target <target>` if `agents-cli info` shows `none`).
2. Replace the `github` provider and resources in `deployment/terraform/cicd/` with your host's auth/WIF setup and run `terraform apply` yourself.
3. Adapt the pipeline steps into your CI config (for example `.gitlab-ci.yml` or `.circleci/config.yml`), running your tests and `agents-cli deploy` (plus `eval run` or `publish` if you want them in CI).

## Troubleshooting

| Symptom | Fix |
|---|---|
| GitHub Actions auth failed | Check the WIF pool and provider; to recreate them, rerun `infra cicd` without `--apply` and apply after the user approves the plan |
| Cloud Build authorization pending | Switch to the `github_actions` runner |
| 403 on deploy from CI | `cicd_runner_sa` needs deploy and impersonation roles in the target project (`deployment/terraform/cicd/iam.tf`) |
