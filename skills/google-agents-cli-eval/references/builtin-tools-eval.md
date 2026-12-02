# Evaluating agents with built-in model tools

Gemini's built-in tools run inside the model: Google Search grounding, Google Search retrieval, Vertex AI Search, URL context and code execution. They never appear as `function_call` or `function_response` events in a trace, in any framework. Results come back as grounding metadata or model output. Function tools, including agents called as tools, do appear.

| Tool kind | In the trace | Grade with |
|---|---|---|
| Built-in model tool | No | `final_response_quality` or a rubric metric; check the output |
| Function tool | Yes | `multi_turn_tool_use_quality` |

## Google Search only

The evaluator still detects the search at the session level and reports `UNEXPECTED_TOOL_CALL: google_search`, a call it can never see in the trace. So for an agent whose only tool is Google Search:

| Metric | Use | Why |
|---|---|---|
| `multi_turn_tool_use_quality` | No | Always fails on the unseen call |
| `final_response_quality` | Yes | Adaptive rubric, no reference needed |
| `final_response_match` | No | Search results vary, so responses rarely match a fixed reference |

```yaml
metrics_to_run:
  - final_response_quality
```

Write cases with a `prompt` and no expected tool calls.

## Built-in tools mixed with function tools

Keep `multi_turn_tool_use_quality`: it grades the function-tool calls that appear and ignores the invisible built-in step. Rely on `final_response_quality` for the overall answer. Add a `reference` on a case only when the reply is stable enough to match.

## External APIs

Give tools that call external APIs a mock path (for example, return canned data when the API key is unset or a dummy value), so evals run without real credentials.
