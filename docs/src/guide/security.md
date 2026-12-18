# Security and trust

Agents CLI runs commands on your machine and in your Google Cloud project, and a coding agent often runs them for you. This page lists what runs, what it changes, and how to limit it.

## The one-line prompt

The prompt `Follow google.github.io/agents-cli/setup.md to build my first agent` tells your coding agent to fetch [setup.md](https://google.github.io/agents-cli/setup.md) and follow it: install Agents CLI, design an agent with you, scaffold it, connect a model and run the agent locally. The file is short, plain Markdown. Read it before you paste the prompt.

The setup.md file asks the coding agent to tell you what setup installs before it runs it, and to offer `--dry-run` and `--workspace`. Your coding agent's own permission settings decide which commands it runs without asking you.

<a id="what-agents-cli-setup-runs"></a>
## What setup runs

The `uvx google-agents-cli setup` command fetches the latest `google-agents-cli` package from PyPI into uv's cache and runs `setup`, which does this:

1. **Authentication check**: Reports whether you are signed in. With `-i` it offers Google Cloud ADC or a Gemini API key; `--skip-auth` skips the step.
2. **`uv tool install google-agents-cli`**: Installs the `agents-cli` command as a uv tool. If it is already installed, setup leaves it alone and tells you when a newer version exists.
3. **Legacy skills check**: Scans `~/.agents/skills` and `<cwd>/.agents/skills` for older ADK skills that can conflict, and only prints a warning.
4. **Legacy Antigravity link cleanup**: For global installs, removes any leftover symlinks (or Windows junctions) created by earlier CLI versions inside `~/.gemini/config/skills` and `~/.gemini/antigravity-cli/skills` that point into `~/.agents/skills`. Real files, real directories, and links pointing elsewhere are left untouched.
5. **`npx -y skills@1.11.0 add <bundled-skills-dir> -y --copy --no-lockfile -g`**: Downloads the `skills` installer from npm (requires Node.js 22.20+) and copies the bundled `google-agents-cli-*` skills from the installed package into each detected coding agent's skills directory. `-g` means global (`-p` with `--workspace`). `--coding-agent` limits the install to the coding agents you name. If the package has no bundled skills directory, setup falls back to `https://github.com/google/agents-cli`.
6. **Direct `.agents/skills` fallback**: If `npx` is missing, Node.js is older than 22.20, or `npx skills` fails, setup copies the bundled skills atomically into `~/.agents/skills` (or `<cwd>/.agents/skills` with `--workspace`) in Python without calling `npx` or GitHub. Passing `--skills-source` turns this fallback off so your chosen source is never swapped for another.

<a id="preview-with-dry-run"></a>
## Preview what setup runs

```shell
uvx google-agents-cli setup --dry-run
```

Prints the `uv` and `npx` commands (or bundled copy fallback) setup would run, the scope, and your auth status. It changes nothing.

<a id="keep-skills-in-one-project-with-workspace"></a>
## Keep skills in one project

```shell
uvx google-agents-cli setup --workspace
```

Installs the skills relative to the current directory (`-p`) instead of globally. The `agents-cli` command is still installed with `uv tool install`.

## Where the skills come from, and pinning

By default, `setup` and `update` install the skills bundled with the installed `google-agents-cli` package so the CLI and skills stay on the same version. If bundled skills are absent, setup uses [github.com/google/agents-cli](https://github.com/google/agents-cli).

To pin both to a release, install the CLI version first and run `setup`, or point `--skills-source` at a specific tag or local path:

```shell
uv tool install google-agents-cli==1.11.0
agents-cli setup --skills-source https://github.com/google/agents-cli/tree/v1.11.0
```

Setup finds the CLI already installed and leaves it in place. The `--skills-source` flag accepts a local path, a GitHub `owner/repo` or a URL, and passes it to `npx skills add`, which checks out the tag named in a GitHub `/tree/TAG` URL.

The command `uvx google-agents-cli@1.11.0 setup` runs that version of setup, so install the pinned CLI first as above if you want a pinned `uv tool` install.

!!! warning "`agents-cli update` moves off a pin"

    The `agents-cli update` command runs `uv tool upgrade google-agents-cli` (when installed as a uv tool) and reinstalls the skills bundled with the upgraded CLI via `npx skills add` (falling back to a direct copy into `.agents/skills`).

## Credentials

Commands that touch Google Cloud use your gcloud credentials and Application Default Credentials (ADC). When your coding agent runs them, it acts as you, with every IAM role you hold. For first runs, use a sandbox project that holds no production data. Local development can use a Gemini API key from AI Studio instead, with no Google Cloud project. See [Authentication](authentication.md).

<a id="deploying"></a>
## Deploy safely

- **Project confirmation**: If you don't pass `--project`, `agents-cli deploy` takes the project from `gcloud config` and asks you to confirm it. Without `-i` it stops and lists the ways to proceed. The `google-agents-cli-deploy` skill tells coding agents that they must pass `--no-confirm-project` when they rely on that automatic project, which skips the check. To stay in control, name the project for your coding agent so it passes `--project`, or check `gcloud config get-value project` first.
- **Dry run**: `agents-cli deploy --project YOUR_PROJECT_ID --dry-run` prints what it would run without deploying.
- **`.env` goes to production**: `agents-cli deploy` copies every entry in the project-root `.env` into the deployed service's environment variables on Agent Runtime, Cloud Run, and GKE. Remove API keys and other secrets from `.env` before you deploy. On Agent Runtime and Cloud Run, pass secrets from Secret Manager with `--secrets ENV=SECRET` instead.
- **Agent Identity on Agent Runtime**: Projects created with version 1.10.0 or later deploy a new Agent Runtime agent under its own Agent Identity principal instead of a service account. To use a service account, pass `--agent-runtime-identity-default service_account` to `agents-cli create`.
- **Cloud Run is private by default**: Every Cloud Run deploy passes `--no-allow-unauthenticated`, so callers need an identity token. `agents-cli run --url SERVICE_URL --mode a2a` (any template) or `--mode adk` (ADK templates) handles the token for you.
- **No prompt content in traces**: A bare `agents-cli deploy` sets `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false` unless you set it yourself.

## Prompt-response logging

For ADK Python agents, prompt-response logging writes full prompts, responses and token counts as JSONL to a GCS bucket and to a BigQuery `completions` table. It is on whenever a logs bucket is configured (`LOGS_BUCKET_NAME` plus the `OTEL_INSTRUMENTATION_GENAI_*` upload variables).

| Environment | Cloud Trace spans | Prompt-response logging |
|---|---|---|
| Local (`agents-cli ui --playground`) | Off (pass `--fallback --otel-to-cloud` to export) | Off |
| Deployed with the generated Terraform | On, no content | On, full prompts and responses |
| Bare `agents-cli deploy`, no bucket | On, no content | Off |

To turn it off for a Terraform-provisioned Python agent, remove the upload block (`OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK`, `OTEL_INSTRUMENTATION_GENAI_UPLOAD_BASE_PATH`, `LOGS_BUCKET_NAME`) from `deployment/terraform/single-project/service.tf` (or the `cicd/` variant) and re-apply Terraform. See [Observability](observability/index.md).
