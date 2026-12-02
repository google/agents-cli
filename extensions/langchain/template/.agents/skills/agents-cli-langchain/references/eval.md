# Eval notes for this project

The eval loop, datasets, metrics, the hillclimb method and the scores gate live in the eval skill (call the Skill tool with `google-agents-cli-eval`). This page holds what differs for a LangChain agent.

## How eval generate runs here

The project's `eval generate` override (`scripts/eval_generate.py`) invokes `root_agent` in process, once per user turn without the earlier turns, and records only the final text reply. So:

- Tool-use metrics see no tool calls: grade with response metrics or a code metric.
- Each turn of a multi-turn case runs as a fresh conversation, and `state_delta` is not seeded.
- `--url` is refused, and the built-in eval drives ADK servers only, so evaluate in process.

## Cost levers

Pick levers from the eval skill's `references/hillclimb.md`, *Cost or latency goal*. For the LangChain or LangGraph code that applies one, use LangChain's skills.

## Measure tokens and latency

For the cost loop in the eval skill's `references/hillclimb.md`, *Measure tokens and latency*:

- Latency: `agents-cli run` loads the graph on every call, so its time includes start-up. Measure latency on a dev deploy, or subtract a baseline timed with `uv run python -c "import app.agent"`.
- Tokens: use LangChain's usage metadata (LangChain's skills cover it) or the dev deploy.
