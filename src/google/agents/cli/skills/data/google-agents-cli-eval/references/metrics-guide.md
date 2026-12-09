# Metrics and eval config

- [Config file](#config-file)
- [Fields a metric sees](#fields-a-metric-sees)
- [Built-in metrics](#built-in-metrics)
- [Code metrics](#code-metrics)
- [LLM-judge metrics](#llm-judge-metrics)
- [Built-in metric parameters](#built-in-metric-parameters)
- [Eval region](#eval-region)

## Config file

`eval run`, `eval grade` and `eval submit` take `--config <path>`, a YAML or JSON file. The scaffolded one is `eval_config.yaml`, next to the dataset folder. Prefer YAML: prompts and code need no escaping.

- `metrics_to_run` is the list of metrics to run. A name resolves to a `custom_metrics` entry when one matches, otherwise to the built-in of that name. `--metrics a,b` overrides it for one run.
- `custom_metrics` is a pool of definitions. An entry runs only when `metrics_to_run` (or `--metrics`) names it.
- `thresholds` (optional) maps a metric to its minimum mean score, in that metric's own scale (built-ins 0-1, a 1-5 judge 1-5). A metric below its threshold makes `eval run` and `eval grade` exit 1 and list the cases under it; `pass_rate` is then the share of cases at or above it, unless the eval service reported one. `--fail-under METRIC=SCORE` overrides per run. Errored cases fail the run with or without thresholds. Only metrics with a threshold can fail on score: a count like `agent_turn_count` usually shouldn't have one.

Write a judge's criteria as a short list of pass/fail claims, not a 1-5 scale: a judge checks a claim more consistently. Score the fraction met, as below, or 1 only when every claim passes. Criteria that differ per case go in `rubric_groups` on the case instead (`dataset_schema.md`, *Per-case rubrics*, lists which metrics read them).

Each entry's fields decide its type: `custom_function` or `custom_function_file` makes a code metric, `prompt_template` an LLM-judge metric, and neither, on a built-in name, sets that built-in's parameters.

```yaml
metrics_to_run:
  - multi_turn_task_success     # built-in
  - helpfulness                 # from custom_metrics
  - agent_turn_count            # from custom_metrics

thresholds:                     # optional; minimum mean score per metric
  multi_turn_task_success: 0.8
  helpfulness: 0.7

custom_metrics:
  - name: helpfulness
    prompt_template: |
      Check the final response against each claim. A claim passes only if the response clearly meets it.
      1. It answers the question the user asked.
      2. Every fact it states appears in a tool result in the trace.
      3. It asks for a missing detail instead of guessing it.
      Prompt: {prompt}
      Final response: {response}
      Full trace (for tool-call and reasoning context): {agent_data}
      Return JSON: {"score": <fraction of claims met, 0 to 1>, "explanation": "<each failed claim and why>"}
    judge_model_sampling_count: 3

  - name: agent_turn_count
    custom_function: |
      def evaluate(instance):
          turns = (instance.get("agent_data") or {}).get("turns", [])
          return {'score': len(turns)}
```

The scaffolded `eval_config.yaml` ships a commented-out `thresholds:` block; uncomment it once you know the bar. It runs `custom_response_quality`, a local LLM judge in `response_quality.py` beside the config. It calls Gemini through `google-genai` with either `GEMINI_API_KEY` or ADC, and reads each case's `reference` when present. It scores 1 to 5 on one scale, not claims, and ignores `rubric_groups`. <!-- remove when the template judge scores claims --> To grade on the managed Eval Service instead, replace it with a built-in or a `prompt_template` metric.

## Fields a metric sees

For traces from `eval generate` or `eval dataset synthesize`:
- `{prompt}`: the user message, or the first user turn.
- `{response}`: the agent's final text. In code metrics, `instance['response']` is `{"role": "model", "parts": [{"text": "..."}]}`.
- `{agent_data}`: the full `turns` and `events` trace, for judging tool calls and intermediate steps.

`reference`, `context` and `rubric_groups` come only from what you write on the case; `eval generate` copies them onto the trace and never invents them. `rubric_groups` is not a placeholder; `dataset_schema.md`, *Per-case rubrics*, lists which metrics read it.

## Built-in metrics

`agents-cli eval metric list` prints the current set. "Single-turn" means the metric returns a 400 on a trace with 2 or more turns (`Single-turn metric '<name>_v1' received agent_eval_data with N turns`). Single-turn adaptive-rubric metrics grade the case's own `rubric_groups` when it has them.

- Any trace, `rubric_groups` ignored: `multi_turn_task_success`, `multi_turn_trajectory_quality`, `multi_turn_tool_use_quality`.
- Single-turn: `final_response_quality`, `final_response_reference_free` (500s without `rubric_groups`), `tool_use_quality` (needs `function_call` events), `general_quality` (start here for non-agent eval), `text_quality`, `instruction_following`, `hallucination`, `final_response_match` (needs `reference`), `grounding` (needs `context`), `safety`.

`multi_turn_general_quality` and `multi_turn_text_quality` need a `conversation_history` field that `eval generate` doesn't write, so they return a 400 on agent traces. Use `multi_turn_task_success` or `multi_turn_trajectory_quality`.

## Code metrics

Code metrics are Python whatever the project's language. Fields:

| Field | Meaning |
|---|---|
| `name` | Unique id |
| `custom_function` | Inline Python defining `def evaluate(instance):`, returning a number or `{'score', 'explanation'}` |
| `custom_function_file` | A `.py` file defining `evaluate`, resolved relative to the config file. Use instead of `custom_function` to keep the metric lintable and testable. Local runs load it as a module with `__file__` set and its directory on `sys.path`, so it can import sibling modules; with `execution: remote`, only the single file's source text is uploaded |
| `execution` | `local` (default): runs in the CLI process (does not use the project's `.venv`) with its privileges, no project or region needed, so run only trusted code. `remote`: runs in the managed `CodeExecutionMetric` sandbox, needs a project and region, has no network |

Gotchas:
- Local metrics grade cases concurrently. Build a client once per thread, never inside `evaluate()`; `response_quality.py` shows the shape.
- `evaluate()` can run up to 5 times for one case, because transient failures are retried. Keep side effects idempotent.

A local LLM judge combines your own prompt with per-case criteria, and is the way to grade `rubric_groups` on multi-turn traces:

```python
# rubric_judge.py, referenced as custom_function_file; keep execution local
import json
import threading

from google import genai

_local = threading.local()


def _client() -> genai.Client:
    # One client per grading thread, as in response_quality.py
    if getattr(_local, "client", None) is None:
        _local.client = genai.Client()
    return _local.client


def evaluate(instance):
    rubrics = [
        r["content"]["property"]["description"]
        for g in (instance.get("rubric_groups") or {}).values()
        for r in g["rubrics"]
    ]
    prompt = (
        f"Criteria: {rubrics}\nConversation: {json.dumps(instance['agent_data'])}\n"
        'Return JSON: {"score": <fraction of criteria met>, "explanation": "<what failed>"}'
    )
    out = _client().models.generate_content(
        model="gemini-4-hydrogen",
        contents=prompt,
        config={"response_mime_type": "application/json"},
    )
    return json.loads(out.text)
```

## LLM-judge metrics

| Field | Meaning |
|---|---|
| `name` | Unique id |
| `prompt_template` | Judge prompt using `{prompt}`, `{response}`, `{agent_data}`, and `{reference}` or `{context}` when the case has them |
| `judge_model` | Judge model, for example `gemini-4-hydrogen` |
| `judge_model_sampling_count` | Samples per score, 1 to 32; built-in and code metrics ignore it |
| `judge_model_system_instruction` | System instruction for the judge |
| `judge_model_generation_config` | Generation config, for example `temperature` |

agents-cli rejects `rubric_group_name`: the service then demands rubric verdicts a custom prompt can't emit. Grade `rubric_groups` with a built-in plus `rubric_group_key` instead.

## Built-in metric parameters

A `custom_metrics` entry with a built-in name and neither `prompt_template` nor a function passes `metric_spec_parameters` to that built-in. `rubric_group_key` picks which of the case's `rubric_groups` to grade, and is required only when a case has more than one.

```yaml
metrics_to_run:
  - final_response_quality
custom_metrics:
  - name: final_response_quality
    metric_spec_parameters:
      rubric_group_key: case_criteria
```

## Eval region

`eval run`, `eval grade`, `eval submit` and `eval results` grade at `global`, not the manifest region; `eval analyze` is `global` only. Pass `--region` for data residency. An unsupported region fails with `400 FAILED_PRECONDITION: Unsupported region for Vertex Evaluation Service`.

Local inference (`eval generate` without `--url`, `eval dataset synthesize`) reads `GOOGLE_CLOUD_LOCATION` from the agent's `.env` and takes no `--region`.

No eval region meets your residency rules? Grade with local code metrics (`custom_function`, `execution: local`). They need no region, and the function can call an LLM judge in a compliant region.
