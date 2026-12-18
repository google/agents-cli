---
name: google-agents-cli-eval
description: >
  Evaluates agents with agents-cli: eval cases, LLM-judge metrics, scores
  and the fix loop. Use when the user wants to evaluate or test the agent's
  answers, write eval cases, measure hallucination or tool use, compare runs
  after a change, make it cheaper or faster at the same quality, group
  failures, or auto-tune its instructions.
metadata:
  author: Google
  license: Apache-2.0
  version: 2.0.0a2
  requires:
    bins:
      - agents-cli
    install: "uv tool install google-agents-cli"
---

# Agent evaluation

An eval runs the agent over a dataset of cases, grades each trace with metrics, and writes scores. The commands work for every agents-cli framework. `agents-cli eval <cmd> --help` gives flags and defaults.

Before the first eval run, read the framework's skill for this stage: the skill the project's guidance file (`CLAUDE.md`, `GEMINI.md` or `AGENTS.md`) names. On ADK, call the Skill tool with `google-agents-cli-adk-code` and read its `references/adk-eval.md`. No Skill tool: read its `SKILL.md` directly (`../<skill-name>/` for a bundled skill, `.agents/skills/<skill-name>/` for an extension's).

## References

| File | Read when |
|---|---|
| `references/dataset_schema.md` | Writing or fixing cases: single-turn, multi-turn, multi-agent, per-case rubrics, or `*.evalset.json` |
| `references/metrics-guide.md` | Writing `eval_config.yaml`, custom code or LLM-judge metrics, picking a built-in beyond the table below, or grading outside the `global` region |
| `references/builtin-tools-eval.md` | The agent uses Google Search, retrieval, URL context or code execution |
| `references/multimodal-eval.md` | Cases carry images, audio or video, in the input or the output |
| `references/build-eval.md` | Asked for an eval suite, or growing past the core cases |
| `references/hillclimb.md` | Climbing toward a quality, cost or latency goal, comparing runs, or saving experiments (`eval experiment`) |

## Find the eval files

A scaffolded project already has a dataset (`datasets/basic-dataset.json`), an `eval_config.yaml` and a local judge metric under `tests/eval/` (Python) or `eval/` (Go, Java, Kotlin and TypeScript; `agents-cli info` prints the language). Its default cases test the sample agent; replace them when you replace it.

No eval files? Write a dataset (`references/dataset_schema.md`) and a config (`references/metrics-guide.md`), then pass them with `--dataset` and `--config`.

`agents-cli eval` reads both `eval_cases` JSON and native `*.evalset.json` datasets directly (`references/dataset_schema.md`; framework-specific config notes live in the framework's skill).

## The loop

1. Write 1 to 2 cases for the agent's core task. Take the pass bar from the spec's success criteria, or agree one.
2. Run `agents-cli eval run`. It runs the agent, grades trajectories, prints scores, a Command Center link and a final `RESULT: PASS|FAIL (...)` line, and writes a Run Bundle to `artifacts/runs/<run_id>/` (`run.json`, `scores.jsonl`, `trajectories/`).
3. Paste scores, the Command Center link, and the `RESULT:` line after every run; name passed and failed cases.
4. Read failing cases' judge rationales (`comment` in `scores.jsonl`) and fix the agent (*What to fix*).
5. Rerun and compare (`agents-cli eval compare <runA> <runB>`: deltas, noise p-values, case diffs). Show the target metric rose beyond noise and no other case regressed.
6. Repeat; 5 to 10 or more iterations per case is normal. Add cases only after the core cases pass (`references/build-eval.md`). To climb toward a goal, follow `references/hillclimb.md`.

`eval run` exits 0 on PASS, 1 on FAIL (a gating metric below its threshold or a crashed trial) and 2 on INCONCLUSIVE (a judge error or ungraded required metric). Set bars via `thresholds` or per-metric `threshold` in `eval_config.yaml`, or `--fail-under METRIC=SCORE` (repeatable, gates aggregate metric means). Metrics without a threshold are informational, so still check every case against the bar. Scores, rationales (`comment`), `token_usage` and `invocation_duration` live in `scores.jsonl`; per-case tokens, duration and status live in `trajectories/index.jsonl`.

Check `counts` in `run.json` for `agent_errors` or `judge_errors` before trusting a mean. When a score surprises you, run the sanity checks in `references/hillclimb.md`.

Past about 10 cases, hold back a few in a separate dataset file to catch fixes fitted to the iterated cases, and grade them only when you think you're done (a climb grades them each round).

Keep the bar: when a case fails, change the agent, not the bar or the expected output. For a flaky case, lower the agent's temperature (on models that support custom sampling; Gemini 4 ignores it), raise `judge_model_sampling_count` on a `prompt_template` judge, or switch to a rubric metric, and keep the case.

The loop is done when every case, held-back ones included, meets the bar on a run after your last edit.

Split `eval run` into `eval generate --format bundle` and `eval grade <run_id>` (or legacy `eval generate` and `eval grade`) to regrade without rerunning the agent, or to grade traces from `eval dataset synthesize`. `eval generate --url` drives a running or deployed agent.

Discover datasets with `eval dataset list|show`, inspect local runs and published `hub.yaml`/`--catalog-project` runs with `eval runs list|show`, append human labels with `eval annotate` (inspect with `eval labels`), and save comparisons with `eval experiment save` (`references/hillclimb.md`).

Local `eval run` and `eval generate` set `USE_IN_MEMORY_SESSION=false`, overriding your env, so the agent uses its configured session store. A 403 or a session-store error during a local eval comes from that store; the framework's skill shows how to evaluate on in-memory sessions (ADK: `adk-eval.md`). <!-- remove when eval generate honors USE_IN_MEMORY_SESSION -->

In multi-agent repos, pass `--url` and `--app-name` against a running server (ADK: `google-agents-cli-adk-code`'s `references/adk-eval.md`, "Multi-agent repositories").

## Publishing runs

`eval run` publishes clean Run Bundles to `gs://<home>-agents-cli/evals/<agent>/runs/<run_id>/` (background locally, inline in CI) when `--catalog-project`, `AGENTS_CLI_CATALOG_PROJECT` or `create_params.home_project` resolves. `eval experiment` mirrors bookmarks to `evals/<agent>/experiments/<id>.json` (newer `updated_at` wins; concurrent edits are last-writer-wins). Members see both in Command Center or `eval runs`/`experiment`/`compare` (`hub.yaml`). Set `create_params.hub_url` or `AGENTS_CLI_HUB_URL` for team links. Opt out with `eval run --no-publish` or `AGENTS_CLI_EVAL_PUBLISH=0` (keeps runs editable, skipped by `eval export --pending`). Errored runs wait for `--retry-errors` or `eval export --pending`; published runs are immutable (`eval grade -o`; `--retry-errors` refuses them).

## Before each deploy

Redeploys included, rerun `agents-cli eval run` after your last code change and paste every case's score, not only the fixed ones, plus the final `RESULT:` line. Done when every case meets the bar on that run. Then call the Skill tool with `google-agents-cli-deploy` for the deploy approval gate.

## Choose metrics

Lowercase names below run on Vertex Evaluation Service and need a GCP project (local judges and code metrics use explicit names; `agents-cli eval metric list`, `references/metrics-guide.md`). Only the three `multi_turn_*` metrics below accept multi-turn traces; every other Vertex built-in returns a 400 on one.

| Goal | Metric |
|---|---|
| Did the agent achieve the user's goal (recommended first built-in) | `multi_turn_task_success` |
| Was the path logical and efficient | `multi_turn_trajectory_quality` |
| Were tool calls right | `multi_turn_tool_use_quality` |
| Final response quality, no reference needed (single-turn) | `final_response_quality` |
| Claims grounded in tool output | `hallucination`, or `grounding` when the case has `context` |
| Policy compliance | `safety` |
| Match a golden answer | `final_response_match` (needs `reference` on the case) |
| Different criteria per case | `rubric_groups` on the case, graded by a managed rubric metric (single-turn) or a local judge (multi-turn; `references/metrics-guide.md`) |
| A check no built-in covers | A custom LLM-judge or code metric (`references/metrics-guide.md`) |

Grade tool use with these rubric metrics, not a fixed call sequence, which fails when agents reorder calls or add steps.

## What to fix

| Failure | Change |
|---|---|
| `multi_turn_task_success` low | Orchestration: missing tool calls, early stops, wrong tool choice |
| `multi_turn_trajectory_quality` low | Planning prompts, instruction order, redundant tool calls |
| `multi_turn_tool_use_quality` low | Tool descriptions, parameter docs, tool-selection instructions |
| `final_response_quality` low | The instruction behind the worst-scoring rubric verdict |
| `hallucination` low | Instructions to stay grounded in tool output; check the tool returned what the agent claimed |
| Agent skips tools | Fix the tool descriptions and the instruction; to force one call, see the framework's skill (ADK: `adk-eval.md`) |
| Judge ignores images or audio | A custom metric with a vision-capable judge (`references/multimodal-eval.md`) |

## Opt-in commands

- `agents-cli eval analyze` clusters failure modes when many cases fail.
