# Hillclimb toward a goal

Use this to raise a score, or to cut cost or latency, over several rounds of changes. A one-off fix and the eval before each deploy follow the loop in `SKILL.md`.

- [Set the goal and scope](#set-the-goal-and-scope)
- [Split the cases](#split-the-cases)
- [Measure the noise](#measure-the-noise)
- [Run a round](#run-a-round)
- [Keep or revert](#keep-or-revert)
- [On a stall](#on-a-stall)
- [No leakage](#no-leakage)
- [Sanity checks](#sanity-checks)
- [Finish](#finish)
- [Cost or latency goal](#cost-or-latency-goal)
- [Measure tokens and latency](#measure-tokens-and-latency)
- [Relation to eval optimize](#relation-to-eval-optimize)

## Set the goal and scope

Agree these with the user before round 1:
- The goal: a quality target on named metrics, or lower cost or latency with quality held at the baseline.
- The smallest gain worth acting on, for example +0.05 on a metric's `mean_score` or 20% fewer tokens.
- What you may edit: instructions, tool descriptions, model and thinking config, agent code. Change the model only when the user agrees.
- The spend: cases × runs (2 or 3 noise runs on train, then a train run per round and a test run when train beats the noise), and roughly how long that takes, from one `eval run`'s time.

## Split the cases

Keep the cases you iterate on (train) and the held-back cases (test) in two dataset files with the same format, for example `tests/eval/datasets/basic-dataset.json` and `tests/eval/datasets/holdout-dataset.json` (Go: under `eval/datasets/`). Run train with `eval run --dataset <train file>`. Hold back about a fifth of the cases, at least 3, covering the same kinds of task as train. The scaffold creates only the train file; write the test file yourself. <!-- remove when the template scaffolds a holdout dataset -->

Grade test in two steps, so its traces land apart from train's (`eval run --output` moves only the results): `agents-cli eval generate --dataset <test file> --output artifacts/traces/test/`, then `agents-cli eval grade --traces <traces file it printed> --output artifacts/grade_results/test`, with the same `--config`. From test results read only `summary_metrics[].mean_score`: per-case explanations and transcripts you fix against become train cases.

## Measure the noise

Before round 1, run the train file twice on the unchanged agent, and a third time if any metric's `mean_score` differs between the two by more than the smallest gain worth acting on. From each results JSON read each metric's `mean_score` and each case's `score` (`eval compare` doesn't diff them). The spread of `mean_score` across runs, and the cases whose score flips, is the noise. <!-- remove when eval run --repeats lands --> <!-- remove when eval compare reports per-metric deltas with noise -->

If the noise exceeds the smallest gain worth acting on, shrink it before round 1: add cases, or raise `judge_model_sampling_count` on `prompt_template` judge metrics (`metrics-guide.md`; built-ins and the scaffolded `custom_response_quality` ignore it). Measure the noise again after either. Record train's mean scores as its baseline, and run the test file once for its baseline.

## Run a round

1. In the latest `results_<timestamp>.json` directly under `artifacts/grade_results/` (train, not `test/`), pick one failure pattern. Name its root cause from the judge `explanation`s and the turns and tool calls in `evaluation_dataset[0].eval_cases[].agent_data` (`SKILL.md`, *What to fix*).
2. Make one change aimed at that cause: rewrite the instruction section that produces it, add the missing rule, fix the tool description. A rewording aimed at no cause is not a round.
3. Run the train file once. Run the test file once only when train beats the baseline by more than the noise (on a cost or latency goal: when train holds within it).
4. Keep or revert (below), and log the round: the change, the cause, and both files' scores.

## Keep or revert

Compare against the last kept version:
- Keep only if train and test both rise by more than the noise.
- Revert if train doesn't rise beyond the noise.
- Revert if only train rises, or test drops by more than the noise: the change fits the iterated cases, not the task.

Save each kept version (a commit or a copy of the files) so a revert restores it exactly.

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
- A case failing every run, or plumbing errors: sort them as in *On a stall*. When any case fails inference, `eval run` prints `Inference summary: N/M succeeded` and drops the case from the traces; a run that dropped cases doesn't compare with one that didn't.
- Leftover state can hand the agent the answer: session state, memory, files a run wrote. `eval generate` runs every case under one user ID (`dataset_schema.md`, *Two kinds of dataset*).
- Nearly every case at the top score means little headroom: add harder cases (`build-eval.md`) or move to a cost or latency goal. <!-- remove when eval grade warns on saturation -->
- To see the judge's share of the noise, regrade the same traces twice with `agents-cli eval grade --traces <traces file>` and count the cases whose score changes. <!-- remove when eval grade checks judge consistency -->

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

No eval command reports tokens or latency per case. Measure on a fixed set of train inputs, 3 runs each, before and after the change: <!-- remove when eval reports tokens and latency per case -->
- The framework's skill gives the exact steps (ADK: the adk-code skill's `references/adk-eval.md`, *Measure tokens and latency*).
- Tokens: sum the prompt, output and thinking tokens the framework reports per model call, and note the cached tokens. Caching and compaction only show on multi-turn sessions, so measure follow-up turns in the same session too.
- Latency: time calls to an agent that is already running, so start-up isn't counted. Where the framework's local run includes start-up, measure on a dev deploy (next bullet) or subtract a start-up baseline.
- Deployed to a dev environment: call the Skill tool with `google-agents-cli-observability` and read `references/verify-and-debug.md`, *Tokens and cost*.

A dollar figure is tokens times the model's list price: label it an estimate.

## Relation to eval optimize

`agents-cli eval optimize` (GEPA) is opt-in: run it only when the user asks (`SKILL.md`, *Opt-in commands*). Give its config the train file as `train_dataset` and a split of train, in its own file, as `validation_dataset`; keep the test file for the final grade.
