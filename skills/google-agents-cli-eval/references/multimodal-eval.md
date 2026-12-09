# Multimodal evaluation

Built-in metrics read only the `text` parts of a trace, so they can't judge images, audio or video. Grade media with a custom `prompt_template` metric and a vision-capable `judge_model` (`gemini-4-hydrogen` handles images and video). Two cases:

1. The agent generates an image or video from a text prompt.
2. The agent reads media and replies in text.

`eval generate` fills `{response}` from the text parts of the agent's final event only. To grade media the agent returned, write the case with a `responses[0].response` that holds the media parts, or copy them into `responses` in the generated trace.

## Media parts

Use `file_data` (a GCS URI) for anything over a few KB, or `inline_data` (base64):

```json
{ "file_data": { "mime_type": "image/jpeg", "file_uri": "gs://my-bucket/photos/test.jpg" } }
```

```json
{ "inline_data": { "mime_type": "image/png", "data": "<base64>" } }
```

## Case 1: generated image or video

```json
{
  "eval_cases": [
    {
      "eval_case_id": "coffee_image",
      "prompt": {"role": "user", "parts": [{"text": "steaming cup of coffee and a croissant on a table"}]},
      "responses": [
        {"response": {"role": "model", "parts": [
          {"file_data": {"mime_type": "image/png", "file_uri": "gs://cloud-samples-data/generative-ai/evaluation/images/coffee.png"}}
        ]}}
      ]
    }
  ]
}
```

```yaml
custom_metrics:
  - name: image_prompt_alignment
    prompt_template: |
      Does the generated image match the user's text prompt? Consider objects,
      attributes, actions, composition and style.
      Prompt: {prompt}
      Image: {response}
      Return JSON: {"score": <0.0-1.0>, "explanation": "<reason>"}
    judge_model: gemini-4-hydrogen
    judge_model_sampling_count: 3
```

For video, set the `mime_type` to `video/mp4` and judge motion consistency, temporal coherence and scene transitions.

## Case 2: media in, text out

Put the media in `prompt` (single-turn) or in the user event in `agent_data` (multi-turn):

```json
{
  "eval_case_id": "describe_chart",
  "prompt": {"role": "user", "parts": [
    {"text": "Describe this image"},
    {"inline_data": {"mime_type": "image/png", "data": "<base64>"}}
  ]}
}
```

```yaml
custom_metrics:
  - name: multimodal_response_quality
    prompt_template: |
      Does the agent's text response accurately reflect the user's input,
      including any images, audio or files?
      User input: {prompt}
      Agent response: {response}
      Return JSON: {"score": <0.0-1.0>, "explanation": "<reason>"}
    judge_model: gemini-4-hydrogen
    judge_model_sampling_count: 3
```

List each metric in `metrics_to_run` and run `agents-cli eval run --config <eval_config.yaml>` (or `eval grade` for hand-written traces). A sampling count of 3 to 5 steadies multimodal judges, which are noisier than text judges. Field reference: `metrics-guide.md`.
