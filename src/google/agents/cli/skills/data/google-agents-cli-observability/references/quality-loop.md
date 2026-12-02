# The production quality loop

- [The loop](#the-loop)
- [Sample conversations](#sample-conversations)
- [Collect user feedback](#collect-user-feedback)
- [Find the failure categories](#find-the-failure-categories)
- [Turn a failure into an eval case](#turn-a-failure-into-an-eval-case)
- [Confirm the fix in production](#confirm-the-fix-in-production)
- [Online monitors](#online-monitors)
- [AQuA](#aqua)

## The loop

1. Sample beyond errors: recent, slow and poorly rated conversations, plus a random few; most bad answers return OK (*Sample conversations*).
2. Write one line per problem, group the lines into named categories with counts, and reproduce and root-cause the top ones (*Find the failure categories*).
3. Once the user agrees production text may enter the repository, for each confirmed failure, call the Skill tool with `google-agents-cli-eval` and add a case whose check a configured metric reads (*Turn a failure into an eval case*). The user approves any expected answer you draft.
4. Run the new case now: it must fail on the current agent. If it passes, rewrite the check.
5. Fix the right thing: the agent, the metric, the dataset or the telemetry. Rerun until the case passes.
6. Redeploy: call the Skill tool with `google-agents-cli-deploy` for its approval gate. Judge the fix only by conversations started after the redeploy (*Confirm the fix in production*).

Done when each confirmed failure has an eval case that failed before the fix and passes after it. <!-- remove when eval dataset reads BigQuery telemetry -->

A loop that never adds to the eval dataset isn't closed. It needs the full-content tier, or another store that holds the text (`content-capture.md`). The SQL below reads `completions_view`; a template that skips the inference log entry leaves it empty until you apply the fix its skill gives.

## Sample conversations

Pick several slices, not only errors: hallucinations, wrong tools and bad tone all finish with status OK.
- Recent: the last day's conversations, random order (query below).
- Slow: Cloud Trace filter `latency:10s` (`verify-and-debug.md`, *Read traces back*).
- Poorly rated: user feedback, below.
- Revision: one `service_version` against the one before it.

```sql
SELECT conversation_id, ANY_VALUE(trace) AS trace
FROM `PROJECT_ID.DATASET.completions_view`
WHERE timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 DAY)
GROUP BY conversation_id
ORDER BY RAND()
LIMIT 20
```

Twenty to fifty conversations is enough to start. Stop reading when new conversations add no new kind of problem.

## Collect user feedback

The Python templates serve the agent from `fast_api_app.py` in the agent directory, a FastAPI app, so a feedback route fits there. ADK Go has no such app: write the same structured log entry from your own HTTP handler, then add the sink in step 3.

1. Add `POST /feedback` taking a Pydantic model with fixed `log_type="feedback"` and `service_name="<project-name>"` fields, plus `score`, `text`, `user_id` and the conversation ID the client holds.
2. Write it with `google.cloud.logging.Client().logger(__name__).log_struct(..., severity="INFO")`, adding `google-cloud-logging` to the dependencies if `uv run python -c "import google.cloud.logging"` fails.
3. In `deployment/terraform/single-project/telemetry.tf` (and `cicd/`, with `for_each = local.deploy_project_ids`), add a `google_logging_project_sink` to the telemetry dataset with filter `jsonPayload.log_type="feedback" jsonPayload.service_name="<project-name>"` and `unique_writer_identity = true`, plus a `google_bigquery_dataset_iam_member` granting its `writer_identity` `roles/bigquery.dataEditor`.

Free text lands in Logging and BigQuery, so it falls under the content decision. Verify with `gcloud logging read 'jsonPayload.log_type="feedback"' --limit=5`, then join the feedback table to `completions_view` on the conversation ID to sample low scores.

## Find the failure categories

1. For each sampled conversation, read the transcript and the trace, and write one line about the first thing that went wrong, or "fine".
2. Group the lines into a few narrow, named categories, and count each.
3. Reproduce the top categories locally, 3 fresh sessions each (`verify-and-debug.md`, *Debug one conversation*): confirmed, intermittent or not reproduced.
4. For each confirmed one, find the first span that diverged from what the spec asked: a wrong tool or arguments, a tool error or bad result, a model answer that ignored correct context, or missing context.
5. Route it to what should change: the agent (instructions, tools), an eval metric that missed it, the dataset, or the telemetry that hid it.

`agents-cli eval analyze` clusters failures, but only from one eval result file, for `multi_turn_task_success` and `multi_turn_tool_use_quality`, with no memory across runs. Use it after production cases are in the dataset and graded.

## Turn a failure into an eval case

Call the Skill tool with `google-agents-cli-eval` for the dataset format, metrics and the eval loop. Per failure:
- Copy the user's words verbatim from the transcript. Keep the trace ID in the case ID so the case points back to its source, and skip traces already in the dataset.
- Strip personal data, API keys, tokens and credentials from every turn, tool argument and tool result before the case lands in the repository.
- Give it one or two checks the bad answer fails, in a field a metric in the eval config reads. A check no metric reads always passes, so the case can never fail.
- Draft an expected answer only if the check needs one, and have the user approve it; a model-written answer is not ground truth.

Pick the check by how many turns the failure needs:
- One turn reproduces it: a single-turn `prompt` case with `rubric_groups` (first example), graded by a managed rubric metric such as `final_response_quality`. Add that metric to `metrics_to_run`: the scaffolded `custom_response_quality` judge ignores `rubric_groups`. Managed rubric metrics return a 400 on multi-turn cases, so if the dataset holds any, give the case its own dataset and config pair (`--dataset`, `--config`).
- It needs the earlier turns: an `agent_data` case with a `reference`, the approved expected answer (second example). The scaffolded `custom_response_quality` judge reads `reference` on any case and scores disagreement with it low. To grade criteria instead of an answer, write a local judge that reads `rubric_groups` (eval skill, `references/metrics-guide.md`, *Code metrics*). On a multi-turn case, no scaffolded or managed metric reads `rubric_groups`. <!-- remove when the scaffolded response_quality.py reads rubric_groups -->

`custom_response_quality` scores 1 to 5: failing means scoring below the bar the user agreed for evals.

A single-turn case in the dataset format:

```json
{
  "eval_case_id": "prod_4bf92f3577b34da6_refund_window",
  "prompt": {"role": "user", "parts": [{"text": "Can I still return the boots I bought 40 days ago?"}]},
  "rubric_groups": {
    "prod_regression": {
      "rubrics": [
        {"rubric_id": "states_30_day_window", "content": {"property": {"description": "The answer says returns close after 30 days and does not promise a refund."}}}
      ]
    }
  }
}
```

A multi-turn case: `agent_data` with the real earlier turns as history, ending on the user message the agent got wrong, and the approved answer in `reference`. The agent's author is its name (`Root agent name`). A case has `prompt` or `agent_data`, never both.

```json
{
  "eval_case_id": "prod_7d1e0c2a9b3f4e11_refund_after_exchange",
  "agent_data": {
    "turns": [
      {
        "turn_index": 0,
        "events": [
          {"author": "user", "content": {"parts": [{"text": "I exchanged my boots for a smaller size last week."}]}},
          {"author": "root_agent", "content": {"parts": [{"text": "Thanks, I see the exchange on order 1182."}]}}
        ]
      },
      {
        "turn_index": 1,
        "events": [
          {"author": "user", "content": {"parts": [{"text": "They still don't fit. Can I get my money back?"}]}}
        ]
      }
    ]
  },
  "reference": {
    "response": {"role": "model", "parts": [{"text": "Exchanged items from order 1182 can be returned for a refund within 30 days of the exchange. I can start that return now."}]}
  }
}
```

Done when the case scores below the bar on the current agent, and meets it after the fix.

## Confirm the fix in production

After the redeploy, judge only conversations that started after it:

```sql
SELECT service_version, COUNT(DISTINCT conversation_id) AS conversations,
  MIN(timestamp) AS first_seen
FROM `PROJECT_ID.DATASET.completions_view`
WHERE timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 2 DAY)
GROUP BY service_version
ORDER BY first_seen
```

`service_version` is NULL where nothing sets it, and always for templates that don't write it to log rows; filter on the redeploy time instead. Rerun the sample for the failure's category on the new window. Zero failures count only when the window holds conversations; check again after a day or two of traffic.

## Online monitors

Online monitors score sampled live traces with eval metrics and write the scores to Cloud Logging and Cloud Monitoring. They are documented for Agent Runtime agents: each monitor targets one deployed agent. A template feeds them only if it emits the inference event with text; the framework's skill says whether it can. On ADK only Python can: Go emits `gen_ai.user.message` and `gen_ai.choice` events instead. A hand-written app works if it emits `gen_ai.client.inference.operation.details` with the text.

Requirements:
- Cloud Trace on, and the agent's run span carries `gen_ai.agent.name`, `gen_ai.agent.description` and `gen_ai.conversation.id`.
- Inference events carry the text: `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.system_instructions`, `gen_ai.tool.definitions`. Google's setup uses `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=EVENT_ONLY`; the templates set `NO_CONTENT`. Switching puts prompt text in Cloud Logging, so go back to the content decision with the user first (`content-capture.md`).

Create one in the console: Agent Platform > Agents > Evaluation > Online monitors > New monitor. Pick the agent, a trace filter, metrics, a sampling percentage and "Max samples per run"; the last two cap the cost. Use the metrics the offline evals use, so production and offline scores compare.

Done when one fresh trace shows a score on its Evaluation tab; the create call alone proves nothing. Then alert on the scores (`monitoring.md`, *Alert policies*).

## AQuA

AQuA (Ambient Quality Agent) is an open-source recipe in [`google/adk-recipes`](https://github.com/google/adk-recipes/tree/main/core/python/ambient-quality-agent), not a managed product. It runs the loop above on a schedule:
- Reads production conversations from BigQuery: the agents-cli sink table by default, or `agent_events`, or a linked `_AllSpans` dataset.
- Reviews each sampled conversation with an LLM against the agent's instructions, or scores it with eval metrics, including the custom metrics in the project's eval config.
- Clusters failures into insights, verifies them against traces, and tracks each as new, recurring or resolved across runs.
- Runs daily and after each Agent Runtime redeploy, and sends an email alert.

It supports ADK Python agents (`framework: google-adk`, `language: python` in the manifest), and runs itself on Agent Runtime. It doesn't write eval cases: turn its insights into cases as above. Source: [AQuA](https://github.com/google/adk-recipes/tree/main/core/python/ambient-quality-agent).

Ask the user before installing: it is third-party code that runs with your credentials, and `extension add` asks for trust.

```bash
agents-cli extension add google/adk-recipes#core/python/ambient-quality-agent \
  --ref ambient-quality-agent/v0.1.0
agents-cli install
```

The extension adds an `aqua` command group, AQuA options on `infra single-project` and `deploy`, and an `agents-cli-aqua` skill: call the Skill tool with `agents-cli-aqua` before running it. Before installing:
- Telemetry flows into the sink table (SKILL.md, section 1), and `gen_ai.agent.name` matches `Root agent name`. A mismatch reviews an empty window with no error.
- The sink table name differs by target (`setup.md`).
- The user accepts the cost: an Agent Runtime engine, one model call per sampled conversation (up to 1,000 per run), clustering and verification calls, BigQuery scans.
