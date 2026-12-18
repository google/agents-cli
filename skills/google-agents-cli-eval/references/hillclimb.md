# Hillclimb toward a goal

Use this to raise a score, or to cut cost or latency, over several rounds of changes. A one-off fix and the eval before each deploy follow the loop in `SKILL.md`.

- [Set the goal and scope](#set-the-goal-and-scope)
- [Split the cases](#split-the-cases)
- [Measure the noise](#measure-the-noise)
- [Run a round](#run-a-round)
- [Keep or revert](#keep-or-revert)
- [Save and inspect experiments](#save-and-inspect-experiments)
- [On a stall](#on-a-stall)
- [No leakage](#no-leakage)
- [Sanity checks](#sanity-checks)
- [Finish](#finish)
- [Cost or latency goal](#cost-or-latency-goal)
- [Measure tokens and latency](#measure-tokens-and-latency)
- [Relation to prompt optimization](#relation-to-prompt-optimization)

## Set the goal and scope

Agree these with the user before round 1:
- The goal: a quality target on named metrics, or lower cost or latency with quality held at the baseline.
- The smallest gain worth acting on, for example +0.05 on a metric's `mean_score` or 20% fewer tokens.
- What you may edit: instructions, tool descriptions, model and thinking config, agent code. Change the model only when the user agrees.
- The spend: cases × runs (2 or 3 noise runs on train, then a train run per round and a test run when train beats the noise), and roughly how long that takes, from one `eval run`'s time.

## Split the cases

Keep the cases you iterate on (train) and the held-back cases (test) in two dataset files with the same format, for example `tests/eval/datasets/basic-dataset.json` and `tests/eval/datasets/holdout-dataset.json` (Go: under `eval/datasets/`). Run train with `eval run --dataset <train file> --tag split=train`. Hold back about a fifth of the cases, at least 3, covering the same kinds of task as train. The scaffold creates only the train file; write the test file yourself. <!-- remove when the template scaffolds a holdout dataset -->

Keep test runs in the default `artifacts/runs/` folder and tag them so `eval runs list`, `eval runs show <run_id>` and `eval grade <run_id>` find them: `agents-cli eval run --dataset <test file> --tag split=test --config <config>` (a custom `--output` folder hides runs from ID lookup; `eval runs list` has no tag filter, so check `labels.split` in `run.json` or `eval runs show <run_id>`). From test results read only aggregate metric means in `run.json` (or `agents-cli eval runs show <run_id>`): per-case rationales and trajectories you fix against become train cases.

## Measure the noise

Before round 1, run the train file with `--trials 3` (or run twice on the unchanged agent, and a third time if any metric mean differs by more than the smallest gain worth acting on). Diff runs with `agents-cli eval compare <runA> <runB>` (accepts run IDs or `artifacts/runs/<run_id>` paths) to read each metric's delta, permutation `p`-value (`better`/`worse` at `p < 0.05`, `no clear change` within noise), and per-case changes. The spread across runs or trials, and the cases whose score flips, is the noise.

If the noise exceeds the smallest gain worth acting on, shrink it before round 1: add cases, or raise `judge_model_sampling_count` on `prompt_template` judge metrics (`metrics-guide.md`; built-ins and the scaffolded `custom_response_quality` ignore it). Measure the noise again after either. Record train's mean scores as its baseline, and run the test file once for its baseline.

## Run a round

1. In the latest train Run Bundle under `artifacts/runs/<run_id>/` (tagged `split=train`, not `split=test`), pick one failure pattern. Name its root cause from judge rationales (`comment` in `scores.jsonl`) and the turns and tool calls in `trajectories/` (`SKILL.md`, *What to fix*).
2. Make one change aimed at that cause: rewrite the instruction section that produces it, add the missing rule, fix the tool description. A rewording aimed at no cause is not a round.
3. Run the train file once. Run the test file once only when train beats the baseline by more than the noise (on a cost or latency goal: when train holds within it).
4. Keep or revert (below), and log the round: the change, the cause, and both files' scores.

## Keep or revert

Compare against the last kept version:
- Keep only if train and test both rise by more than the noise.
- Revert if train doesn't rise beyond the noise.
- Revert if only train rises, or test drops by more than the noise: the change fits the iterated cases, not the task.

Save each kept version (a commit or a copy of the files) so a revert restores it exactly.

## Save and inspect experiments

Pin a set of runs on the same `dataset_id` and `dataset_version` (they may differ in agent version, config, or metrics) into a named experiment stored under `artifacts/experiments/<id>.json` and viewable in Command Center Compare:

```bash
agents-cli eval experiment save \
  --name "Prompt hillclimb" \
  --description "Baseline vs instruction and tool updates" \
  --run <runA> --run <runB> \
  --baseline <runA>
```

- Only `--name` and one or more `--run <run_id>` flags are required (use bare run IDs from `eval runs list`, not file paths). `--baseline <run_id>` is optional and, when set, must also appear in `--run`. Run Bundles are never modified.
- `--id <slug>` is optional (1 to 64 lowercase ASCII letters, digits, or single hyphens between them); when omitted, it is derived from `--name`. Pass `--force` to overwrite an existing ID.
- Prints the saved experiment summary and Command Center Compare link (`--json` emits the JSON document). Run `eval experiment save` directly, then inspect or maintain saved experiments:

```bash
agents-cli eval experiment list
agents-cli eval experiment show <experiment_id>
agents-cli eval experiment add-run <experiment_id> <runC>
agents-cli eval experiment set-baseline <experiment_id> <runB>
```

Other subcommands: `remove-run`, `update`, and `delete`. Run `agents-cli eval experiment <subcommand> --help` for full options.

## On a stall

After 2 to 3 rounds with no kept change, stop editing the agent. Sort the remaining train failures by cause:
- Agent bug: the agent is wrong. Climb on.
- Ambiguous case: the input doesn't state everything the grader checks. Rewrite the case with the user's agreement.
- Broken grader: the metric scores a good answer low or a bad one high. Fix the metric.
- Harness or infra error: timeouts, quota errors, failed sessions, cases missing from the traces.

Fix the eval before climbing further, then measure the baseline and the noise again.

## No leakage

- Fix the behavior behind a failure in general terms. Keep transcripts, judge rationales and case inputs out of the agent's instructions.
- Keep reference answers, rubrics and the dataset files out of the agent's reach: not in its instructions, tools, retrieval corpus or readable files.

## Sanity checks

Run these when a score surprises you, and before you report:
- A stronger model or a higher thinking budget should score higher on the same cases. If it doesn't, suspect the grader or ambiguous cases. Revert it after.
- A case failing every run, or plumbing errors: sort them as in *On a stall*. When any case fails inference, `eval run` marks it `AGENT_ERROR` in `trajectories/index.jsonl` and exits 1 (`FAIL`); a run with crashed trials doesn't compare with a clean run.
- Leftover state can hand the agent the answer: session state, memory, files a run wrote. `eval generate` runs every case under one user ID (`dataset_schema.md`, *Two kinds of dataset*).
- Nearly every case at the top score means little headroom: add harder cases (`build-eval.md`) or move to a cost or latency goal. <!-- remove when eval grade warns on saturation -->
- To see the judge's share of the noise, regrade the same Run Bundle twice with `agents-cli eval grade <run_id> -o <new_run_id>` and count the cases whose score changes. <!-- remove when eval grade checks judge consistency -->

## Finish

Stop when the goal is met, the agreed number of rounds is spent, or the eval needs a fix only the user can make. If the test gain is within the noise, say so and recommend keeping the baseline.

Done when the agent holds the kept version that scored best on test, and the user has baseline and final train and test scores with the noise, and each kept change with the cause it fixed.

## Cost or latency goal

Keep a change only if cost or latency drops by more than its own noise, and train and test scores stay within the noise of the baseline. Framework-neutral levers:
- Model tier: a smaller or faster model.
- Thinking budget: lower it, or turn thinking off where the task doesn't need it.
- Instruction size: cut repeated, dead or conflicting rules, including ones written for another model.
- Tool output size: return only the fields the agent uses; page or trim large results.
- Tool count: give each agent only the tools its task needs; every tool's schema goes with each model call.
- Caching: reuse a long, stable prefix (instructions, documents) across model calls.
- Fewer turns and tool calls: merge tools the agent always calls together, and say when it has enough to answer.

Before you pick a lever, read the framework's skill for this stage: the skill the project's guidance file (`CLAUDE.md`, `GEMINI.md` or `AGENTS.md`) names. On ADK, call the Skill tool with `google-agents-cli-adk-code` and read its `references/adk-python.md`, *Cost levers* (Go: `references/adk-go.md`, section 4, *Models*).

## Measure tokens and latency

Run Bundles record per-case tokens (`usage` in `trajectories/index.jsonl` and `metric/token_usage` in `scores.jsonl`) and latency (`duration_seconds` in `trajectories/index.jsonl` and `metric/invocation_duration` in `scores.jsonl`) on every `eval run`. The scaffolded `eval_config.yaml` includes `token_usage` and `invocation_duration` by default; `agents-cli eval runs show <run_id>` prints both.

- Run `--trials 3` on a fixed set of train inputs before and after a change to separate real gains from noise.
- Tokens: inspect prompt, completion and cached tokens per case. Caching and compaction only show on multi-turn sessions, so include follow-up turns in the same conversation.
- Latency: Run Bundles time each turn over HTTP or in-process calls after server start-up.
- Deployed to a dev environment: call the Skill tool with `google-agents-cli-observability` and read `references/verify-and-debug.md`, *Tokens and cost*.

A dollar figure is tokens times the model's list price: label it an estimate.

## Relation to prompt optimization

`adk optimize` (GEPA, replacing deprecated `agents-cli eval optimize`) is opt-in: run it only when the user asks (`SKILL.md`, *Opt-in commands*). Give its config the train file as `train_dataset` and a split of train, in its own file, as `validation_dataset`; keep the test file for the final grade.
