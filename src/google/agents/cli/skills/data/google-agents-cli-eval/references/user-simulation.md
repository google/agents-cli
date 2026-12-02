# User simulation

`agents-cli eval dataset synthesize` asks the Eval Service to generate user scenarios from the agent's instructions and tool descriptions, then plays each against an LLM-backed simulated user. A scenario is a `starting_prompt` plus a free-text `conversation_plan`; the command writes them for you.

Use it when fixed prompts can't cover the conversation: the agent may ask for information in any order, or the user may change their mind. For repeatable regression cases, write `agent_data.turns` by hand instead (`dataset_schema.md`); `eval generate` doesn't play `user_scenario` cases.

It runs only on ADK Python projects and fails with an unsupported-language error on other languages; there, write multi-turn cases by hand.

## Run it

```bash
# 3 scenarios, up to 5 turns each, traces to artifacts/traces/
agents-cli eval dataset synthesize

# Steer the scenarios
agents-cli eval dataset synthesize -n 5 --max-turns 8 \
  --instruction "Customer asking about refunds" \
  --environment-context "E-commerce support; orders are visible by order_id"

agents-cli eval grade --config <eval_config.yaml>
```

`agents-cli eval dataset synthesize --help` lists the flags. `--model` sets the scenario-generation model, not the simulated user's. `--max-turns` is a cap; the simulated user can stop earlier. `eval_config.yaml` doesn't configure the simulator.

## Region

`synthesize` runs the agent locally with its own `.env` and takes no `--project` or `--region`. Its scenario-generation call is server-side at `GOOGLE_CLOUD_LOCATION`, which the eval service supports only in some regions, so keep it `global` unless you know your region is supported.

## Output

One `EvaluationDataset` file. Each case has a generated `eval_case_id`, the `user_scenario`, and `agent_data.turns` with the full simulated conversation. It is already a trace: skip `eval generate` and run `eval grade`. Scenarios that fail land with empty `turns` and a warning; the rest still grade.

## Metrics

The traces are multi-turn with no reference, so grade them with the three multi-turn metrics:

```yaml
metrics_to_run:
  - multi_turn_task_success
  - multi_turn_trajectory_quality
  - multi_turn_tool_use_quality
```

## Notes

- Scenario quality follows the agent's instructions and tool descriptions. Tighten vague tool descriptions before the first run.
- Each run generates new scenarios; there is no seed. Copy cases you want to keep into a hand-written dataset.
