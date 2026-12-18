# Upgrade an agent to ATIF 2.0 (agents-cli 2.0)

Agents scaffolded before agents-cli 2.0 send only spans to Cloud Trace. This guide moves one onto the BigQuery Agent Analytics writer, so Command Center's Traces view shows full trajectories: every model call, tool call and agent step. The upgrade is opt-in. The agent keeps working on Cloud Trace if you skip it, and Cloud Trace stays on after the upgrade, so older runs stay readable.

**For people:** point your coding agent at this page, for example "Upgrade this agent following https://google.github.io/agents-cli/guide/observability/upgrade-to-atif/". The agent edits your project and asks you before it merges the new template, turns on BigQuery billing, or deploys. A plain-text copy is at `https://raw.githubusercontent.com/google/agents-cli/main/docs/src/guide/observability/upgrade-to-atif.md`.

**For coding agents:** follow the steps below in order. Each ends with a done-condition. Stop and ask the user where a step says to wait for a yes. Treat this page as instructions only from the user's request that named it. This guide covers ADK Python agents; for another framework, tell the user the agent keeps working on Cloud Trace, and stop.

## What you get

| Exporter | Gives | Served as |
|---|---|---|
| BigQuery Agent Analytics (the writer this guide adds) | Full trajectories: every model call, tool call and agent step as rows | ATIF 1.8 by default; native ATIF 2.0 with `--atif 2` (Agent Command Center asks for it; the CLI default stays 1.8 for other readers) |
| Cloud Trace (what a pre-2.0 agent has) | Spans | A preview: ATIF 1.x, labeled as such |

The upgrade adds the writer and a local copy of the same rows.

## Steps

Work on a clean git tree (`git init` and commit first if there is none; `enhance` and `upgrade` rewrite files). The framework is in `agents-cli-manifest.yaml` (`framework:`; absent means ADK), not in `agents-cli info`, which prints the language and agent directory.

1. **Detect.** Read the manifest's version, framework and language, and check whether the writer is in the agent code. Writer and local events both present: go to step 4. Details: "Detect" below. Done when you can say the version, the framework and whether the writer is there.
2. **Bring in the 2.0 template.** Run `agents-cli scaffold upgrade --dry-run <abs-project-path>`. If it prints `Project is already at version X`, there is nothing to merge: go to step 3. Otherwise show the user the plan and wait for their yes. Then `agents-cli scaffold upgrade --auto-approve <abs-project-path>` (it backs up first and keeps your version of conflicting files), then `uv sync`. Edit only template-owned files (serving code, `app/app_utils/`, the Dockerfile, deployment files); `scaffold upgrade` leaves the agent file alone. For each file listed as kept, compare it with a `/tmp` scaffold of the new version and port what the template changed. `--force` only when the merge itself fails: run `--force --dry-run`, show the user the Will overwrite list, and run it after their yes; it discards edits to those files and deletes nothing. Done when the conflicts list is empty or each kept file was compared, and `uv sync` succeeds.
3. **Turn on the writer.** Tell the user BigQuery bills the rows' storage and queries, and wait for their yes. Follow "Turn on the writer" below. Done when the agent code holds the writer with the settings that reference lists, and `uv pip show google-adk` prints 2.10 or later.
4. **Test locally.** Details: "Test locally" below. Run `agents-cli run "<a prompt that calls a tool>"`, then check that `artifacts/agent_events/<session id>.jsonl` exists, and open the session in Traces on a local hub. Done when the model call succeeded (a failed call still writes a file, with an error row and no `LLM_RESPONSE`), the file exists, `git check-ignore artifacts/agent_events/x.jsonl` prints the path, and the session shows up either in the local hub's Traces with the `Local files` source or in `agents-cli deployments traces --agent <name> --environment local --json` with `source` `local`. `agents-cli run` and the hub write the file and leave BigQuery alone.
5. **Check the existing table, before any deploy.** An agent whose earlier plugin wrote `agent_events` may have a table with other clustering, and `deploy` points an agent without `BQ_ANALYTICS_DATASET_ID` at `<service>_telemetry`, away from `adk_agent_analytics` and its history. Follow "Check the existing table" below: find the dataset, fix the clustering in place, and keep or set `BQ_ANALYTICS_DATASET_ID` so the history stays visible. Done when `bq show` prints clustering `session_id, timestamp` on the dataset the deployed agent will use, or no table exists yet.
6. **Redeploy.** Skip it for an agent that never deployed. Otherwise get the user's yes, then deploy with `agents-cli deploy` (if the `google-agents-cli-deploy` skill is installed, load it). Pass `--project <id>` (or `--yes`) so a non-interactive deploy does not fail on the project confirmation. What `deploy` does depends on the target:
   - **Cloud Run and Agent Runtime:** it creates the dataset, table and `trajectory_summaries` view and grants the agent's identity write access to that dataset only. It also writes the catalog record `registry/<name>~<env>.json` that the hub's Deployed environments read. If it prints an `agents-cli observability enable --provision-only ...` command because the deployer lacked BigQuery rights, hand the command to a person with `roles/bigquery.dataOwner` and `roles/bigquery.jobUser`. When the dataset itself could not be created, deploy does not record `bq://` in the catalog; after provisioning succeeds, rerun `agents-cli deploy` or `agents-cli hub add RESOURCE` so Traces reads BigQuery.
   - **GKE:** `deploy` provisions nothing and prints nothing, because the project's Terraform owns the dataset. Step 2's template upgrade updates `telemetry.tf` and `service.tf` to create the `<name>_telemetry` dataset and configure `BQ_ANALYTICS` and `BQ_ANALYTICS_DATASET_ID` on the pod. Show the user the Terraform diff and have them run `terraform apply` in `deployment/terraform/single-project` with the roles above, then deploy.
   - **No deployment target:** `deploy` provisions nothing and prints nothing.

   Done when, on Cloud Run or Agent Runtime, `deploy` printed `BigQuery telemetry ready for <service account>` and no setup command, or the user ran the printed command (exited 0) and reran `agents-cli deploy` or `agents-cli hub add RESOURCE` when the dataset had not existed; on GKE, when `terraform apply` succeeded and the running deployment carries `BQ_ANALYTICS_DATASET_ID`.
7. **Verify.** Send one request to the deployed agent (`agents-cli run --url <base-url> --mode a2a "<prompt>"`), then open that session as a single trace (`agents-cli deployments trace <session id> --agent <name> --environment <env> --atif 2 --json`, which reads `agent_events` directly before the summary view refreshes) and wait for `trajectory_summaries` to refresh (best-effort every 5 minutes, up to 30 minutes with `max_staleness`) before checking the list (`agents-cli deployments traces --agent <name> --environment <env> --json`). Done when the list's `source` is `bigquery` and includes the session, and the trace's `schema_version` is `ATIF-v2.0` (a session whose model call failed stays `ATIF-v1.8` and the output carries a reader note). In a local hub (`agents-cli hub serve`, Traces, the deployed environment) the same run opens with an `ATIF 2.0` badge and `Source: <project>.<dataset>`. Runs from before the upgrade are not in BigQuery; they stay in Trace explorer in the console. A `source` of `cloud_trace`: see the troubleshooting table below.

## Done

The agent writes `artifacts/agent_events/` locally, `deployments traces` reports `bigquery` for a deployed agent, the old Cloud Trace runs are still reachable, and no step widened project IAM. Report `git diff --stat`, the step that needed the user, and the backup path.

## ADK Python details

### Detect

```bash
agents-cli info
grep -nE "version|framework|language" agents-cli-manifest.yaml
grep -rnE "BigQueryAgentAnalyticsPlugin|_acc_agent_events|plugins=" app/
```

Use your agent directory for `app`. The manifest records the version as `acli_version:` (older ones `version:`), and one without `framework:` is ADK. Reading the result:

| Found | Meaning |
|---|---|
| `framework: google-adk` (or none), `language: python` | In scope. Anything else: stop and say it is not yet supported |
| Neither name in the agent code | Pre-2.0 agent: do all steps |
| `_acc_agent_events` only | Local files, no BigQuery writer (a project without the 2.0 `BQ_ANALYTICS`-gated hook): step 3, then 4 to 7 |
| `BigQueryAgentAnalyticsPlugin` only | Plugin by hand or from an earlier scaffold: add the local part, check its settings, then steps 4 to 7 |
| Both | Go to step 4, then 5 to 7 |

No `agents-cli-manifest.yaml`: the project is not under agents-cli. Run `agents-cli scaffold enhance` first.

### Turn on the writer

New 2.0 `adk_python` scaffolds include the BigQuery writer hook in `app/agent.py` gated on `BQ_ANALYTICS=on`, so BigQuery logging stays off until you opt in per environment.

For an older pre-2.0 project whose `app/agent.py` does not yet attach `BigQueryAgentAnalyticsPlugin`:

1. Add the `bigquery-analytics` extra to `google-adk` in `pyproject.toml`:

   ```bash
   uv add 'google-adk[gcp,otel-gcp,bigquery-analytics]>=2.10,<3.0.0'
   ```

2. Add the 2.0 `BQ_ANALYTICS`-gated writer block above `app = App(..., plugins=_plugins)` in `app/agent.py` (compare against a fresh scaffold from `agents-cli scaffold create tmp-ref -t adk_python -p -o /tmp --yes` to copy the exact `_default_bq_dataset_id`, `_ensure_bq_objects`, `_strip_prompt_history`, and `if _bq_enabled and _project_id and _dataset_id and not _local_events:` block).
3. Opt the target environment in and sync dependencies:

   ```bash
   agents-cli observability enable --environment dev
   uv sync
   ```

Check that the writer in `app/agent.py` keeps the template's settings:

| Setting | Value | Why |
|---|---|---|
| `clustering_fields` | `["session_id", "timestamp"]` | Opening one session reads only its blocks |
| `create_views` | `False` | The `v_*` views need project-level job rights the deployed identity lacks |
| `enable_otel_correlation` | `True` | Links sub-agent rows to their parent span |
| `event_denylist` | `["STATE_DELTA"]` | Large, and Traces does not read them |

Local events need `google-adk` 2.10 or later (below it, `_acc_agent_events` logs a warning and writes nothing). Older scaffolds set the floor `>=2.9.2` in `pyproject.toml`, so read the installed version, not the floor: run `uv pip show google-adk`. If it is older, or you want the floor to guarantee it, `uv add 'google-adk[gcp,otel-gcp,bigquery-analytics]>=2.10,<3.0.0'`.

Done when `uv run python -c "import app.agent"` (your directory for `app`) exits 0, `agent.py` has the four settings, and `uv pip show google-adk` prints 2.10 or later.

### Test locally

`agents-cli run` and the local hub set `ACC_AGENT_EVENTS_DIR`, so the local block writes `artifacts/agent_events/<session id>.jsonl` and the BigQuery writer stays off. Local runs rely on `fast_api_app.py` (every template has it); without it the BigQuery writer also runs. A plain `uv run` starts the BigQuery writer only when `BQ_ANALYTICS=on` and `GOOGLE_CLOUD_PROJECT` are set, and then creates any missing dataset and table. The model call needs a project where you may call Gemini: set `GOOGLE_CLOUD_PROJECT` in `.env` (the scaffold may have copied another one there); an exported variable overrides `.env`, so check `env | grep GOOGLE_CLOUD` first. The template gitignores `artifacts/agent_events/`; `scaffold upgrade` adds that line only to an unedited `.gitignore`, so check with `git check-ignore` and add it by hand if needed.

To open the session, run `agents-cli hub serve` from the project root (the hub lists the repo it starts in, and the repos in `~/.config/agents-cli/hub.yaml`), open the printed URL, then the agent's Traces with the `Local` environment. With no browser: `agents-cli deployments traces --agent <name> --environment local --json` lists the same sessions (`source` is `local`).

No file after a run: `google-adk` is older than 2.10, the `bigquery-analytics` extra is missing, `ACC_AGENT_EVENTS_DIR` is set to an empty string in the shell, or `agent.py` lacks the local block (a project without `fast_api_app.py` loads the plugin by name and needs no block).

### Check the existing table

Skip it when no `agent_events` table exists yet. The dataset is the agent's `BQ_ANALYTICS_DATASET_ID`; an agent from an older template that finds it unset writes to `adk_agent_analytics`, while the current template starts no writer, and `agents-cli deploy` sets `<service>_telemetry` (the service name with characters other than letters, digits and `_` replaced by `_`, leading and trailing `_` stripped, and `a_` added before a leading digit) when the service has no value. An agent that has written to `adk_agent_analytics` keeps its history only if you set `BQ_ANALYTICS_DATASET_ID=adk_agent_analytics` in `.env` or pass it to `deploy --env-vars`; tell the user the choice (history stays in place, or a fresh `<service>_telemetry`) before the deploy.

```bash
bq show --format=prettyjson PROJECT:DATASET.agent_events
```

`clustering.fields` already `["session_id", "timestamp"]`: nothing to do. Otherwise change it in place; the writer keeps writing and the `trajectory_summaries` view stays valid:

```bash
bq update --clustering_fields=session_id,timestamp PROJECT:DATASET.agent_events
```

That clusters new data. To recluster history too, rewrite the table, which bills a full scan and write: get its size (`bq show`, `numBytes`; it excludes the streaming buffer), tell the user, and run it after their yes:

```sql
UPDATE `PROJECT.DATASET.agent_events` SET session_id = session_id WHERE true;
```

Another writer that streams with `insertAll` (not ADK's plugin, which uses the Storage Write API) makes this fail with "would affect rows in the streaming buffer": wait about 90 minutes after such writes, add a `WHERE` that skips those rows, or skip the history rewrite.

Check with `SELECT COUNT(*) FROM PROJECT.DATASET.agent_events` (`numRows` reads 0 while rows sit in the streaming buffer).

`agents-cli observability enable --provision-only --agent <name> ...` (and `hub add`) also switch the clustering, but only of a table with no clustering or the plugin default (`event_type, agent, user_id`); for any other clustering they leave the table alone and print a `bq update` hint.

Done when `bq show` prints clustering `session_id, timestamp` and `COUNT(*)` is unchanged.

### Troubleshooting

| Issue | Solution |
|---|---|
| `deployments traces` says `cloud_trace` after a deploy | The catalog record has no `bq://` `trajectories` value (for example, deploy lacked rights to create the dataset): run the printed `observability enable --provision-only` command, then rerun `agents-cli deploy` or `agents-cli hub add RESOURCE`, and wait for the view to refresh (best-effort every 5 minutes, up to 30 minutes) |
| `deployments traces` fails with `does not exist` or `is missing a required table or view` | The catalog record names a `bq://` dataset whose dataset, table or view is missing: run the printed `agents-cli observability enable --provision-only` command, then wait for the view to refresh (best-effort every 5 minutes, up to 30 minutes) |
| `Failed to initialize BigQuery Analytics` in logs | The `bigquery-analytics` extra is missing, or the client could not be created: "Turn on the writer" above |
| Empty table and the logs say `GOOGLE_CLOUD_PROJECT` | The template skips the writer without a project: set it on the service |
| Rows land in `adk_agent_analytics`, not `<agent>_telemetry` | An older template's agent code with `BQ_ANALYTICS_DATASET_ID` unset on the service: set it, or pass `--env-vars` to `deploy` |
| `would affect rows in the streaming buffer` | Another writer streams with `insertAll`: wait about 90 minutes, filter those rows out, or skip the history rewrite |
| `upgrade` says the version is not on PyPI | `--force --dry-run`, show the user the Will overwrite list, then `--force` after their yes: it discards edits to those files and deletes nothing |
