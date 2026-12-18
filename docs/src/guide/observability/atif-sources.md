# Where ACC reads trajectories from

ACC shows a run when it can read it as ATIF (the Agent Trajectory Interchange Format). It reads ATIF 2.0 from four places, whatever framework wrote the agent. How an agent produces ATIF is for its framework's skill; this page says what the reader expects.

| Source | Where it is set | Id of a run |
|---|---|---|
| BigQuery Agent Analytics | `trajectories: bq://[project.]dataset` in the catalog record (written by `deploy` or `hub add`), or `--trajectories bq://[project.]dataset` | the session id |
| Local `agent_events` | `artifacts/agent_events/*.jsonl` in the agent's folder (`--environment local`) | the session id |
| A GCS bucket | `trajectories: gs://bucket/prefix` in the catalog record, or `--trajectories gs://bucket/prefix` | the object's path under the prefix |
| An extension hook | `hub.<name>.traces`: `agents-cli hub <name> traces --agent A [--trace-id ID] --json` prints a `trace-list/v1` list, or one ATIF document with `--trace-id`; it prints `{}` for an agent it does not serve | whatever the hook lists |

Cloud Trace is read directly when no `trajectories` source is configured. It holds spans, not prompts or tool results, so ACC shows it as a preview.

## GCS layout

```
gs://bucket/prefix/
  2026-11-12/session-a.json        one trajectory
  2026-11-12/session-b.atif.json   one trajectory (any name that ends in .json)
  2026-11-12/session-c.atif-b.json one bundle: a root and its child trajectories
```

- One object per session: a document is a whole `Trajectory` (`schema_kind: "trajectory"`) or a whole `TrajectoryBundle` (`schema_kind: "bundle"`), never a fragment. Write it when the run ends, or rewrite it as the run grows.
- The reader lists every `*.json` object under the prefix except `*.meta.json`, newest first. Names and folders are yours: the run's id is the path under the prefix with `.json` removed and `/` written as `~`.
- A bundle lists as its root trajectory (the first in `trajectories`). Its children open from the root's subagent calls, or by `?trajectory=<trajectory_id>` on the outline and steps routes.
- A list row reads `steps`, start and end time, status, tokens and cost from the document: 2.0 `final_metrics` first, else the sum over the steps. A run is an error when its `error` is set or a step or action failed.
- A document over 16 MiB does not open, and the list skips an object over 2 MiB with a note. Keep documents small or split sessions.
- Readers need `roles/storage.objectViewer` on the bucket.

## What ACC accepts

| `schema_version` | Result |
|---|---|
| `ATIF-v2.0` | Validated with the ATIF 2.0 model and served as written. |
| `ATIF-v2.1` and later 2.x | Read best effort, with a note. |
| `ATIF-v1.x` | Upgraded to 2.0 by default as the RFC maps it (best effort: what has no 2.0 field stays under an extension), and `extensions["com.google.agents-cli"].source_version` keeps the version it came from, so the run still shows as an older format. Pass `--atif 1` to serve 1.x unchanged. |
| `ATIF-v3` and later, anything else | Refused with a message. |

A 2.0 document that fails the model (a gap in `step_id`, an unknown field) is still served, with the first failure in `extensions["com.google.agents-cli"].reader_notes`. A document with neither `steps` nor `trajectories` is an error.

There is no 2.0 to 1.x conversion: a 2.0 document is served as 2.0 for `--atif 1` too, and `schema_version` says which you got.

## Check it

```
agents-cli deployments traces --agent my-agent --trajectories gs://bucket/prefix --json
agents-cli deployments trace SESSION --agent my-agent --trajectories gs://bucket/prefix --json
agents-cli deployments trace SESSION --agent my-agent --trajectories gs://bucket/prefix --outline --json
```

The reader's model is `src/google/agents/cli/deployments/_atif2.py`, pinned to Harbor RFC 0004 (draft).
