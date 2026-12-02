# Build an eval dataset

Use this when the user asks to build an eval suite, or to grow a dataset past the first 1 to 2 smoke cases in `SKILL.md`, *The loop*, once they pass. The case format is in `dataset_schema.md` and the metric config in `metrics-guide.md`.

- [Case sources, in order](#case-sources-in-order)
- [Choose hard cases](#choose-hard-cases)
- [Have the user review the inputs](#have-the-user-review-the-inputs)
- [Pick the cheapest grader that fits](#pick-the-cheapest-grader-that-fits)
- [Validate the grader](#validate-the-grader)
- [Before the baseline](#before-the-baseline)

## Case sources, in order

1. Production traces, when the agent is deployed: real users' words beat invented ones. Ask the user first whether production text may enter the repository. If it may, call the Skill tool with `google-agents-cli-observability` and follow `references/quality-loop.md` (sampling, stripping sensitive data) and `references/content-capture.md` (retention).
2. Bug reports and tickets: one case per reported failure, in the reporter's words.
3. 5 to 10 cases written by hand with the user, covering the spec's core tasks and success criteria.
4. `agents-cli eval dataset synthesize`, steered toward those hand-written cases with `--instruction` and `--environment-context` (`user-simulation.md`). It writes traces for `eval grade`, not inference cases, and draws new scenarios on every run.

## Choose hard cases

- Add a case only when you can say why it's hard, and tell the user that reason when you show it.
- Don't pick cases only because today's model fails them: that measures one model's weak spots, not the task.
- Include a case that asks about several items at once, such as a date range or two orders: it catches a tool or output rule written for one item that fails on the others or drops their facts.
- Include should-not-act cases, where the agent should decline, ask for a missing detail, or answer without calling a tool. Give each a check that fails when the agent acts.
- A tool that reads live data (a feed, an API, the clock) makes cases unrepeatable: let the eval point it at fixtures under `tests/eval/`, through an env var the tool reads, so every run of a case sees the same input.

## Have the user review the inputs

Before the first run, show the user every case's input, and any `reference` or `rubric_groups`, and wait for their approval. A model-written expected answer isn't ground truth until the user approves it.

## Pick the cheapest grader that fits

Take the first that tells a good answer from a bad one:
1. A code metric (`custom_function`), when the output is constrained: a format, a value, a tool called or not called. It's fast, free and has no judge noise.
2. Per-case `rubric_groups`, pass/fail claims written for each case (`dataset_schema.md`, *Per-case rubrics*, lists which metrics read them).
3. An LLM judge whose criteria every case shares, written as pass/fail claims (`metrics-guide.md`, *Config file*).

For a judge you configure, use a different model from the one under test: set `judge_model`, or the model your judge file calls. The scaffolded `response_quality.py` calls the project's default model, the agent's own: ask the user which judge model their project serves in its region, then change its `model=`. Model names from training data are often retired.

## Validate the grader

Grade 3 to 5 cases, a mix of good and bad answers, and show the user each score with its explanation. Ask whether they would have scored any differently, and fix the metric until they agree. `agents-cli eval grade --traces <traces file>` regrades the same traces without rerunning the agent.

## Before the baseline

Tell the user the run size and the time it takes: the number of cases, the runs per measurement (2 or 3 train runs for the noise check in `hillclimb.md`), and the time one `eval run` took on the dataset, or a single case's time multiplied out.

Done when the user has approved the cases and the grader, and knows the run size and time.
