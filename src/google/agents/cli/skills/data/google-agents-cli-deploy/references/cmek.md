# Customer-managed encryption keys (CMEK)

An agent on Agent Runtime in Gemini platform can be encrypted with your Cloud KMS key instead of a Google-managed one.
The key is set at creation and can't be added, changed, or removed later.

## Contents

- Where to set the key
- Key and grants
- Dev deployments
- Terraform

## Where to set the key

| Agent created by | Set the key in |
|---|---|
| `agents-cli deploy` (dev deployments) | `deploy --key` |
| `infra single-project` | `deployment/terraform/single-project/service.tf` |
| `infra cicd` (staging/prod) | `deployment/terraform/cicd/service.tf` |

`--key` only works when `deploy` creates the agent. Terraform-created agents are only updated by
`deploy`, so add the key to the Terraform yourself ([below](#terraform)).

## Key and grants

Use a single-region key in the agent's region, by full name:
`projects/KEY_PROJECT/locations/REGION/keyRings/RING/cryptoKeys/KEY`. The key may live in another project.

Before creation, grant `roles/cloudkms.cryptoKeyEncrypterDecrypter` on the key itself, not the project, to both
service agents of the project running the agent:

- `service-PROJECT_NUMBER@gcp-sa-aiplatform.iam.gserviceaccount.com`
- `service-PROJECT_NUMBER@gcp-sa-aiplatform-re.iam.gserviceaccount.com`

```bash
for sa in gcp-sa-aiplatform gcp-sa-aiplatform-re; do
  gcloud kms keys add-iam-policy-binding KEY \
    --keyring RING --location REGION --project KEY_PROJECT \
    --member "serviceAccount:service-PROJECT_NUMBER@${sa}.iam.gserviceaccount.com" \
    --role roles/cloudkms.cryptoKeyEncrypterDecrypter
done
```

Granting needs `roles/cloudkms.admin` (Editor isn't enough). Grants take up to 10 minutes to apply.

## Dev deployments

```bash
agents-cli deploy --key projects/KEY_PROJECT/locations/REGION/keyRings/RING/cryptoKeys/KEY
```

On redeploy, omit `--key` or pass the same key; anything else fails. To change encryption,
delete and re-create the agent, after the user agrees: it loses its resource ID and managed sessions. `deploy --list` shows each agent's key.

## Terraform

Add `encryption_spec` to `google_vertex_ai_reasoning_engine.app` and make it depend on the key
grants. If the grants are managed outside Terraform, skip the IAM resource.

### single-project

In `deployment/terraform/single-project/service.tf`:

```hcl
locals {
  kms_key = "projects/KEY_PROJECT/locations/REGION/keyRings/RING/cryptoKeys/KEY"
}

resource "google_kms_crypto_key_iam_member" "agent_platform_cmek" {
  for_each      = toset(["gcp-sa-aiplatform", "gcp-sa-aiplatform-re"])
  crypto_key_id = local.kms_key
  role          = "roles/cloudkms.cryptoKeyEncrypterDecrypter"
  member        = "serviceAccount:service-${data.google_project.project.number}@${each.key}.iam.gserviceaccount.com"
}

resource "google_vertex_ai_reasoning_engine" "app" {
  # ...existing arguments...
  encryption_spec {
    kms_key_name = local.kms_key
  }
  depends_on = [
    google_project_service.services,
    google_kms_crypto_key_iam_member.agent_platform_cmek,
  ]
}
```

### cicd

In `deployment/terraform/cicd/service.tf`, use one key per environment, granted to that environment's service agents: a `kms_keys` map keyed by `staging` and `prod`, a grant `for_each` over environment and service agent, and `kms_key_name = local.kms_keys[each.key]`.

Adding a key to an already deployed agent re-creates it (new resource ID, placeholder source
until the next deploy). Check `terraform plan` first and show the user the replacement before applying.
