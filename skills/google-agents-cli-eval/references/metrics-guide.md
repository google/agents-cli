# Metrics and eval config

- [Config file](#config-file)
- [Fields a metric sees](#fields-a-metric-sees)
- [Built-in metrics](#built-in-metrics)
- [Code metrics](#code-metrics)
- [LLM-judge metrics](#llm-judge-metrics)
- [Built-in metric parameters](#built-in-metric-parameters)
- [Eval region](#eval-region)

## Config file

`eval run`, `eval grade` and `eval submit` (deprecated) take `--config <path>`, a YAML or JSON file. The scaffolded one is `eval_config.yaml`, next to the dataset folder. Prefer YAML: prompts and code need no escaping.

- `metrics_to_run` is the list of metrics to run. A name resolves to a `custom_metrics` entry when one matches, otherwise to the built-in of that name. `--metrics a,b` overrides it for one run. The first metric in `metrics_to_run` is the default headline metric in Command Center (`reward` still wins when present).
- `thresholds` (optional top-level `{<metric>: <float>}` map) sets pass bars for built-in or custom metrics, in each metric's own scale (built-ins 0-1, a 1-5 judge 1-5). Inside `custom_metrics`, a per-metric `threshold` sets the same bar and overrides `thresholds` for that metric. `--fail-under METRIC=SCORE` (repeatable) overrides per metric per run. Only metrics with a threshold can fail on score: a count like `agent_turn_count` usually shouldn't have one.
- `custom_metrics` is a pool of definitions. An entry runs only when `metrics_to_run` (or `--metrics`) names it.

Write a judge's criteria as a short list of pass/fail claims, not a 1-5 scale: a judge checks a claim more consistently. Score the fraction met, as below, or 1 only when every claim passes. Criteria that differ per case go in `rubric_groups` on the case instead (`dataset_schema.md`, *Per-case rubrics*, lists which metrics read them).

Each entry's fields decide its type: `custom_function` or `custom_function_file` runs Python, `prompt_template` runs a declarative LLM judge, and neither, on a built-in name, sets that built-in's parameters. Every custom metric entry also accepts:

| Field | Meaning |
|---|---|
| `name` | Unique id (cannot reuse a Vertex predefined metric name unless parameterizing it without a body) |
| `kind` | Optional: `code` or `llm_judge`. Preserved in `eval metric list` and recorded in `run.json` so Command Center classifies the metric (`prompt_template` infers `llm_judge`; Python callables default to `custom` unless `kind` is set) |
| `scale` | Optional: 2-number `[min, max]` list with `max > min` (for example `[0, 1]` or `[1, 5]`) |
| `direction` | Optional: `higher` (default) or `lower` (for latency, cost or turn-count metrics) |
| `threshold` | Optional pass bar evaluated against `direction` (`>=` for `higher`, `<=` for `lower`); omit for informational metrics |

```yaml
metrics_to_run:
  - helpfulness                 # custom prompt_template judge
  - tool_result_grounded        # custom code metric from file
  - custom_response_quality     # custom Python LLM judge from file
  - token_usage                 # built-in

custom_metrics:
  - name: helpfulness
    kind: llm_judge
    scale: [0, 1]
    direction: higher
    threshold: 0.9
    judge_model: gemini-4-hydrogen
    judge_model_sampling_count: 3
    judge_model_generation_config:
      temperature: 0.0
      response_mime_type: application/json
    prompt_template: |
      Check every turn in the trace against each claim. A claim passes only if clearly met.
      1. It answers the question the user asked.
      2. Every fact it states appears in a tool result in the trace.
      3. It asks for a missing detail instead of guessing it.
      First user turn: {prompt}
      Final response: {response}
      Full trace (for all turns and tool calls): {agent_data}
      Return JSON: {"score": <fraction of claims met, 0 to 1>, "explanation": "<each failed claim and why>"}

  - name: tool_result_grounded
    kind: code
    scale: [0, 1]
    direction: higher
    threshold: 0.9
    custom_function_file: tool_result_grounded.py

  - name: custom_response_quality
    kind: llm_judge
    scale: [1, 5]
    custom_function_file: response_quality.py
```

**To add and verify a custom metric:**
1. Write `def evaluate(instance):` in a `.py` file beside `eval_config.yaml` (or write a `prompt_template` inline), using the `instance` shape below. You don't need to read CLI source or ATIF conversion code: `eval grade` handles ATIF-to-`instance` conversion automatically.
2. Register it in `custom_metrics` (`name`, `kind`, `scale`, `direction`, `threshold`, `custom_function_file` or `prompt_template`) and add its name to `metrics_to_run`. Run `agents-cli eval metric list --config tests/eval/eval_config.yaml` to verify the config parses and lists your metric's kind, execution, direction, threshold, and file path or judge model.
3. Run `agents-cli eval grade <run_id> -c tests/eval/eval_config.yaml --metrics <metric_name>`. It accepts a bare `<run_id>` from `artifacts/runs/`, applies that metric's `threshold` from the config, leaves an already-graded source bundle untouched by creating a new grade-only Run Bundle under `artifacts/runs/` (pass `-o <dir>` for a custom path), and exits 0 on PASS, 1 on FAIL, or 2 on INCONCLUSIVE. Inspect the printed summary and `scores.jsonl` in the new bundle to verify.

The scaffolded `eval_config.yaml` ships a commented-out `thresholds:` block; uncomment it once you know the bar. It runs `custom_response_quality`, a local LLM judge in `response_quality.py` beside the config. It calls Gemini through `google-genai` with either `GEMINI_API_KEY` or ADC, and reads each case's `reference` when present. It scores 1 to 5 on one scale, not claims, and ignores `rubric_groups`. <!-- remove when the template judge scores claims --> To grade on the managed Eval Service instead, replace it with a built-in or a `prompt_template` metric.

## Fields a metric sees

In `prompt_template` metrics, placeholders render as plain text for `{prompt}`, `{response}`, `{reference}`, `{context}`, and JSON for `{agent_data}`:
- `{prompt}`: the user message, or turn 0's user message in a multi-turn trace.
- `{response}`: the agent's final turn reply.
- `{agent_data}`: the full `turns` and `events` trace; tell multi-turn judges to check every turn in `{agent_data}`.

In Python metrics (`custom_function` / `custom_function_file`), `def evaluate(instance):` receives a dict with this exact shape:

```json
{
  "eval_case_id": "case_1",
  "prompt": {"role": "user", "parts": [{"text": "..."}]},
  "response": {"role": "model", "parts": [{"text": "..."}]},
  "agent_data": {
    "agents": {"app": {"agent_id": "app", "instruction": "...", "tools": []}},
    "turns": [
      {
        "turn_index": 0,
        "turn_id": "turn_0",
        "events": [
          {"author": "user", "content": {"role": "user", "parts": [{"text": "..."}]}},
          {"author": "app", "content": {"role": "model", "parts": [{"function_call": {"id": "...", "name": "my_tool", "args": {}}}]}},
          {"author": "app", "content": {"role": "user", "parts": [{"function_response": {"id": "...", "name": "my_tool", "response": {"result": "..."}}}]}},
          {"author": "agent", "content": {"role": "model", "parts": [{"text": "Turn reply"}]}}
        ]
      }
    ]
  },
  "reference": {"response": {"role": "model", "parts": [{"text": "..."}]}, "tool_calls": [{"name": "my_tool", "args": {}}]},
  "rubric_groups": {"group_key": {"rubrics": [{"rubric_id": "r1", "content": {"property": {"description": "..."}}}]}},
  "metadata": {}
}
```

Key details for `instance`:
- Run Bundles store ATIF v2.0 NDJSON on disk (`trajectories/*.atif.jsonl`, with legacy `.atif.json` read fallback), and `eval grade` automatically converts each trajectory into the `instance["agent_data"]` dict above before calling `evaluate(instance)`. Read `instance["agent_data"]["turns"]`, never ATIF `steps`; `function_response["response"]` is already the parsed tool-return dict (or `{"result": ...}` for plain-text tools).
- `content["parts"]` uses snake_case keys: `text`, `function_call` (`name`, `args`), and `function_response` (`name`, `response`). Skip parts where `part.get("thought") is True`.
- Within each turn, `author == "user"` is the user message and `author == "agent"` is that turn's final agent reply; intermediate events carry `function_call` and `function_response` parts.
- On multi-turn cases, `reference` has `{"turns": [{"response": ..., "tool_calls": [...]}]}` instead of top-level `response` / `tool_calls`.
- `reference`, `context`, `rubric_groups`, `metadata` and any extra fields on a dataset case appear only when present on the case. `rubric_groups` is not a placeholder; `dataset_schema.md`, *Per-case rubrics*, lists which metrics read it.

## Built-in metrics

`agents-cli eval metric list` prints the current set with each metric's execution (`local` or `vertex`).

### Vertex built-in metrics (require a GCP project)

All lowercase judge names below (and their UPPERCASE forms in `eval metric list`) run on Vertex Evaluation Service and require a GCP project (`--project` or `GOOGLE_CLOUD_PROJECT`):

- Any trace, `rubric_groups` ignored: `multi_turn_task_success`, `multi_turn_trajectory_quality`, `multi_turn_tool_use_quality`.
- Single-turn: `final_response_quality`, `final_response_reference_free` (500s without `rubric_groups`), `tool_use_quality` (needs `function_call` events), `general_quality` (start here for non-agent eval), `text_quality`, `instruction_following`, `hallucination`, `final_response_match` (needs `reference`), `grounding` (needs `context`), `safety`.

"Single-turn" means the metric returns a 400 on a trace with 2 or more turns (`Single-turn metric '<name>_v1' received agent_eval_data with N turns`). Single-turn adaptive-rubric metrics grade the case's own `rubric_groups` when it has them.

`multi_turn_general_quality` and `multi_turn_text_quality` need a `conversation_history` field that `eval generate` doesn't write, so they return a 400 on agent traces. Use `multi_turn_task_success` or `multi_turn_trajectory_quality`.

### Local built-in metrics

- Deterministic code and efficiency metrics run locally with no model call and no GCP project needed (`rouge_1`, `tool_trajectory`, `token_usage`, `invocation_duration`, `tool_call_count`, `inference_call_count`).
- Local LLM judges run in the CLI process through `google-genai`. With `GEMINI_API_KEY` they need no GCP project; with ADC they call Vertex AI and still need a GCP project. Reach them by their explicit ADK names (`local` entries in `agents-cli eval metric list`, such as `rubric_based_final_response_quality_v1` or `hallucinations_v1`), since shorter lowercase names like `final_response_quality` and `hallucination` route to Vertex Evaluation Service.

## Code metrics

Code metrics are Python whatever the project's language. Set `kind: code` so `run.json` and Command Center classify it as a code metric. Define `def evaluate(instance):` returning either a finite `float`/`int` or `{"score": <float|int>, "explanation": "<str>"}` (returning `{"score": None, "error": "..."}` or raising marks `NOT_EVALUATED`).

Fields (in addition to `name`, `kind`, `scale`, `direction`, `threshold` above):

| Field | Meaning |
|---|---|
| `custom_function` | Inline Python defining `def evaluate(instance):` |
| `custom_function_file` | A `.py` file defining `evaluate(instance)`, resolved relative to the config file (specify this or `custom_function`, not both). Loaded as a local Python module with its directory on `sys.path`, so sibling helper imports work (keep helpers in the same file only when using `execution: remote` with `--format legacy`) |
| `execution` | `local` (default): runs in the CLI process with no project or region needed, so run only trusted code. Run Bundle mode (`eval run` / `eval grade`) supports `local` only (`remote` requires `--format legacy`) |

Example `custom_function_file` checking that each turn with a tool response mentions a returned value in that turn's reply:

```python
# tool_result_grounded.py, referenced as custom_function_file with kind: code
from collections.abc import Mapping


def _reply_text(events: list) -> str:
    chunks = []
    for ev in events:
        if ev.get("author") != "agent":
            continue
        for part in (ev.get("content") or {}).get("parts") or []:
            if not part.get("thought") and isinstance(part.get("text"), str):
                chunks.append(part["text"])
    return "\n".join(chunks)


def _tool_values(events: list) -> list[str]:
    values = []
    for ev in events:
        for part in (ev.get("content") or {}).get("parts") or []:
            resp = (part.get("function_response") or {}).get("response")
            if isinstance(resp, Mapping):
                values.extend(str(v) for v in resp.values() if isinstance(v, str) and len(v) >= 4)
    return values


def evaluate(instance: dict) -> dict:
    turns = (instance.get("agent_data") or {}).get("turns") or []
    checked = 0
    matched = 0
    for turn in turns:
        events = turn.get("events") or []
        values = _tool_values(events)
        if not values:
            continue
        checked += 1
        reply = _reply_text(events).lower()
        if any(v.lower() in reply for v in values):
            matched += 1
    if checked == 0:
        return {"score": 1.0, "explanation": "No tool calls to check."}
    score = matched / checked
    return {"score": score, "explanation": f"{matched}/{checked} tool turns grounded in reply."}
```

Gotchas:
- Local metrics grade cases concurrently. Build a client once per thread, never inside `evaluate()`; `response_quality.py` shows the shape.
- `evaluate()` can run up to 5 times for one case, because transient failures are retried. Keep side effects idempotent.

## LLM-judge metrics

Write a custom LLM judge either declaratively with `prompt_template` (runs locally via `google-genai` in Run Bundle mode) or in Python with `custom_function_file` + `kind: llm_judge` (like `response_quality.py` or a multi-turn `rubric_groups` judge).

Fields for `prompt_template` metrics (in addition to `name`, `kind: llm_judge`, `scale`, `direction`, `threshold` above):

| Field | Meaning |
|---|---|
| `prompt_template` | Judge prompt using `{prompt}`, `{response}`, `{agent_data}`, and `{reference}` or `{context}` when the case has them. Ask for JSON `{"score": <float>, "explanation": "<str>"}` (the parser reads raw or fenced JSON, or a bare float) |
| `judge_model` | Judge model, for example `gemini-4-hydrogen` |
| `judge_model_sampling_count` | Samples per score (int >= 1, averaged); built-in and code metrics ignore it |
| `judge_model_system_instruction` | System instruction for the judge |
| `judge_model_generation_config` | Generation config dict, for example `temperature: 0.0`, `response_mime_type: application/json` |

agents-cli rejects `rubric_group_name`: the service then demands rubric verdicts a custom prompt can't emit. Grade `rubric_groups` with a built-in plus `rubric_group_key`, or with a local Python judge (`kind: llm_judge` + `custom_function_file`) for multi-turn traces:

```python
# rubric_judge.py, referenced as custom_function_file with kind: llm_judge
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

`eval run`, `eval grade`, `eval submit` (deprecated) and `eval results` (deprecated) grade at `global`, not the manifest region; `eval analyze` is `global` only. Pass `--region` for data residency. An unsupported region fails with `400 FAILED_PRECONDITION: Unsupported region for Vertex Evaluation Service`.

Local inference (`eval generate` without `--url`, `eval dataset synthesize`) reads `GOOGLE_CLOUD_LOCATION` from the agent's `.env` and takes no `--region`.

No eval region meets your residency rules? Grade with local code metrics (`custom_function`, `execution: local`). They need no region, and the function can call an LLM judge in a compliant region.
