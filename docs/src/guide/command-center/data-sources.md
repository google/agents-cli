# Projects and data sources

Agent Command Center combines local checkouts on your machine with deployed agents and telemetry from your Google Cloud projects.

## How agents are discovered

Command Center builds your fleet list from four places:

1. **Your current directory**, including subdirectories when you launch from a workspace folder.
2. **Recent launches**, remembered automatically across sessions. Agents launched from temporary directories stay visible only until the hub stops.
3. **Configured folders and projects**, persisted in `~/.config/agents-cli/hub.yaml`.
4. **Google Cloud Agent Registry** entries in your configured projects that are registered with Command Center, enriched with catalog records stored in Cloud Storage.

## Connecting local and deployed agents

Deploying with `agents-cli deploy` links the cloud deployment back to your local repository automatically and records its telemetry location in the catalog.

For agents deployed outside `agents-cli`, Command Center lets you pair an existing deployment with a local checkout, register an individual service or bulk-scan a Google Cloud project into the catalog, or store a local-only record without writing to Google Cloud.

## Permissions and readiness

Command Center reads Google Cloud using your Application Default Credentials, never a machine identity. Before reading Cloud Monitoring metrics, Cloud Logging entries, or traces, Command Center checks whether the required Google Cloud APIs and IAM permissions are in place. Self-serve readiness setup asks for confirmation and runs only free, reversible steps such as enabling APIs, printing manual instructions whenever admin permissions are needed.

## Trajectories

Command Center reads ATIF 2.0 trajectories from BigQuery Agent Analytics, local event files, Cloud Storage buckets, or extension hooks, falling back to Cloud Trace span previews when no trajectory source is configured. See [Trajectory sources](trajectories.md) for supported formats and bucket layout, or [Upgrade an agent to ATIF 2.0](../observability/upgrade-to-atif.md) to enable BigQuery trajectories on an existing project.

## CLI commands for managing scope and readiness

The `agents-cli hub` and `agents-cli sources` command groups expose these discovery, linking, and readiness checks from your terminal or coding agent:

- **Inspect your active scope and credentials:** `hub agents list` ignores `GOOGLE_CLOUD_PROJECT` so CLI output always matches the hub's scope.

  ```bash
  agents-cli hub session                        # Active ADC identity
  agents-cli hub projects                       # Configured Google Cloud projects
  agents-cli hub agents list                    # Agents in your configured scope
  agents-cli hub agents list --project <id>     # Include another Google Cloud project
  agents-cli hub agents list --unlisted         # Include unregistered Agent Registry and Cloud Run agents
  agents-cli hub agents list --all              # Include all Cloud Run services in scope
  ```

- **Link or register an existing deployment:**

  ```bash
  agents-cli hub link projects/<project>/locations/<region>/services/<service> ./my-agent --environment prod
  agents-cli hub add <resource-or-url> --agent <name> --environment prod --catalog-project <project>
  agents-cli hub add --scan --catalog-project <project> --environment dev --dry-run
  agents-cli hub remove <agent> --environment <env>
  ```

  Passing a local checkout to `hub link` saves it to `hub.yaml` and prompts before loading repository extensions. Pass `--local` instead of `--catalog-project` to `hub add` to keep records local without writing to Google Cloud; `hub remove` clears the catalog record and marker while leaving the deployment running.

- **Check or configure data source readiness:**

  ```bash
  agents-cli sources status
  agents-cli sources setup cloud_monitoring
  ```
