
# depends_on defers the read to apply time, after bootstrap has enabled Cloud
# Resource Manager.
data "google_project" "cicd_project" {
  project_id = var.cicd_runner_project_id

  depends_on = [google_project_service.bootstrap]
}

# Only runs on main (pushes, and deploys dispatched from main) can act as the
# deploy SA; pull_request runs have ref refs/pull/<n>/merge.
resource "google_service_account_iam_member" "github_oidc_access" {
  service_account_id = resource.google_service_account.cicd_runner_sa.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/projects/${data.google_project.cicd_project.number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.github_pool.workload_identity_pool_id}/attribute.ref/refs/heads/main"
  depends_on         = [resource.google_project_service.cicd_services, resource.google_project_service.deploy_project_services]
}

# Allow the GitHub Actions principal to impersonate the CICD runner service account
resource "google_service_account_iam_member" "github_sa_impersonation" {
  service_account_id = resource.google_service_account.cicd_runner_sa.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "principalSet://iam.googleapis.com/projects/${data.google_project.cicd_project.number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.github_pool.workload_identity_pool_id}/attribute.ref/refs/heads/main"
  depends_on         = [resource.google_project_service.cicd_services, resource.google_project_service.deploy_project_services]
}

# pull_request runs act as the PR checks SA, which has no deploy roles.
resource "google_service_account_iam_member" "github_pr_checks_access" {
  service_account_id = resource.google_service_account.pr_checks_sa.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/projects/${data.google_project.cicd_project.number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.github_pool.workload_identity_pool_id}/attribute.event_name/pull_request"
  depends_on         = [resource.google_project_service.cicd_services, resource.google_project_service.deploy_project_services]
}

resource "google_iam_workload_identity_pool" "github_pool" {
  workload_identity_pool_id = "${var.project_name}-pool"
  project                   = var.cicd_runner_project_id
  display_name              = "GitHub Actions Pool"
  depends_on         = [resource.google_project_service.cicd_services, resource.google_project_service.deploy_project_services]
}

resource "google_iam_workload_identity_pool_provider" "github_provider" {
  workload_identity_pool_provider_id = "${var.project_name}-oidc"
  project                            = var.cicd_runner_project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github_pool.workload_identity_pool_id
  display_name                       = "GitHub OIDC Provider"
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
  attribute_mapping = {
    "google.subject"         = "assertion.sub"
    "attribute.repository"       = "assertion.repository"
    "attribute.repository_owner" = "assertion.repository_owner"
    "attribute.ref"              = "assertion.ref"
    "attribute.event_name"       = "assertion.event_name"
  }
  # Accept this repository's pushes and dispatches on main, and its pull_request
  # runs. Other events on main (pull_request_target, issue_comment) can run PR code.
  attribute_condition = "attribute.repository == '${var.repository_owner}/${var.repository_name}' && ((attribute.ref == 'refs/heads/main' && (attribute.event_name == 'push' || attribute.event_name == 'workflow_dispatch')) || attribute.event_name == 'pull_request')"
  depends_on          = [resource.google_project_service.cicd_services, resource.google_project_service.deploy_project_services]
}
