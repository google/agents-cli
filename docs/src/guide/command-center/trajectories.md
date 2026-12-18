# Trajectory sources

Agent Command Center displays full agent runs when they are available in ATIF, the Agent Trajectory Interchange Format. It reads ATIF 2.0 from four sources regardless of which framework produced the run.

| Source | Configuration | Run ID |
| --- | --- | --- |
| BigQuery Agent Analytics | Catalog record `bq://[project.]dataset`, configured automatically on deploy | Session ID |
| Local event files | `artifacts/agent_events/*.jsonl` in the agent directory | Session ID |
| Cloud Storage | Catalog record `gs://bucket/prefix` or the `--trajectories` flag | Relative object path |
| Extension hook | Extension `hub.<name>.traces` hook returning ATIF JSON | Hook-defined ID |

When no trajectory source is configured, Command Center reads Cloud Trace directly. Cloud Trace stores spans without prompts or tool results, so those runs appear as span previews.

## Cloud Storage layout

```text
gs://bucket/prefix/
  2026-11-12/session-a.json        # Single trajectory
  2026-11-12/session-b.atif.json   # Any filename ending in .json
  2026-11-12/session-c.atif-b.json # Trajectory bundle with root and child runs
```

- **One complete session per file:** store a full trajectory or trajectory bundle rather than partial fragments. Write the file when a run ends, or overwrite it as the run progresses.
- **Naming and listing:** Command Center lists every `.json` object under the prefix, newest first, and ignores `.meta.json` files. Organize folders however you like; each run ID is derived from its relative object path.
- **Bundles:** trajectory bundles appear in the list under their root trajectory, with child trajectories accessible from subagent calls.
- **Metrics and errors:** list rows pull step counts, timestamps, status, token usage, and cost from `final_metrics` when present, falling back to summing across steps. Runs are marked as errors when a top-level error is set or any step fails.
- **Size limits and access:** objects over 2 MiB are skipped in the list view, and documents over 16 MiB do not open. Readers need `roles/storage.objectViewer` on the bucket.

## Supported schema versions

| Schema version | Behavior |
| --- | --- |
| `ATIF-v2.0` | Validated against the ATIF 2.0 schema and served as written. |
| Newer 2.x minor versions | Read on a best-effort basis with a warning note. |
| `ATIF-v1.x` | Upgraded to ATIF 2.0 on a best-effort basis when read by Command Center. Fields without a 2.0 equivalent are preserved as extensions, and the original version is kept so the UI marks the run as an older format. |
| Any other version | Rejected with an error message. |

Command Center still displays ATIF 2.0 documents that have minor schema issues, such as unknown fields or gaps in step numbering, and records the warning in reader notes. Documents missing both `steps` and `trajectories` fail to open.

ATIF 2.0 documents are never downgraded to 1.x, even if a caller passes `--atif 1`.

## Verify from the CLI

```bash
agents-cli deployments traces --agent my-agent --trajectories gs://bucket/prefix --atif 2 --json
agents-cli deployments trace SESSION --agent my-agent --trajectories gs://bucket/prefix --atif 2 --json
agents-cli deployments trace SESSION --agent my-agent --trajectories gs://bucket/prefix --outline --json
```
