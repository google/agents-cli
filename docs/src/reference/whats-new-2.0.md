# What's new in 2.0 alpha

Agents CLI 2.0 alpha adds a local web interface for your agent fleet, ATIF 2.0 trajectory support, and CLI commands for inspecting deployed agents and telemetry sources.

## Try 2.0 alpha

Install the prerelease CLI and skills with `uvx`:

```bash
uvx 'google-agents-cli>=2.0.0a0' setup
```

To launch Agent Command Center without changing your existing 1.x install:

```bash
uvx 'google-agents-cli>=2.0.0a0' ui
```

Alternative package managers work the same way:

```bash
pipx install --pip-args="--pre" google-agents-cli
pip install --pre google-agents-cli
```

To return to the `1.x` stable release, run `uv tool install --force google-agents-cli` (and re-run `agents-cli setup` to restore 1.x skills). Report issues or feedback on [GitHub](https://github.com/google/agents-cli/issues).

## Agent Command Center

Run `agents-cli ui` to launch [Agent Command Center](../guide/command-center/index.md), the visual workspace for your local and deployed agents on `http://localhost:8090`. It brings local checkouts and deployed Google Cloud agents together across Fleet overview, Playground, Evaluations, Deployments, and Traces.

`agents-cli ui` replaces `agents-cli playground` as the default entry point. The older `agents-cli playground` command remains available as a deprecated alias for `agents-cli ui --playground`.

## ATIF 2.0 trajectories and observability

New ADK Python scaffolds include the BigQuery Agent Analytics writer gated on `BQ_ANALYTICS=on`, keeping BigQuery logging off until you opt in per environment with `agents-cli observability enable`. Once enabled, it records full multi-step ATIF 2.0 trajectories including model calls, tool calls, token usage, and latency. Command Center also reads trajectories from local event files, Cloud Storage buckets, and extension hooks, falling back to Cloud Trace span previews when no trajectory source is configured.

- Enable BigQuery trajectories on an existing project with [Upgrade an agent to ATIF 2.0](../guide/observability/upgrade-to-atif.md).
- Configure bucket layouts and schema expectations in [Trajectory sources](../guide/command-center/trajectories.md).
- Enable, disable, or check status for per-environment BigQuery observability with `agents-cli observability`.

## New commands in 2.0 alpha

| Command | Purpose |
| --- | --- |
| `agents-cli ui` | Open Agent Command Center for the current agent or workspace folder |
| `agents-cli deployments` | Inspect live revisions, traces, and logs across Agent Runtime and Cloud Run |
| `agents-cli observability` | Enable, disable, or inspect per-environment BigQuery Agent Analytics |
| `agents-cli hub` | Manage the local background hub and Agent Registry catalog records |
| `agents-cli sources` | Check API and permission readiness for telemetry sources and run free setup steps |

Run `agents-cli <command> --help` in 2.0 alpha to inspect every new subcommand and flag.
