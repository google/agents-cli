# ADK Live and voice agents (Python)

Voice and video agents on `Runner.run_live` and `LiveRequestQueue`, for spoken conversation with barge-in. Docs: https://adk.dev/live/index.md.

## Contents

1. What Live rules out
2. Converting a scaffolded project
3. Models and region
4. The agent: instruction and voice
5. Driving a turn
6. RunConfig, VAD, multi-agent
7. Events
8. Session limits
9. Serving and clients
10. Tools and latency
11. Eval

## 1. What Live rules out

Live agents can't be served over A2A and can't be published to the Gemini app; both are request/response with no Live transport. A Live model also rejects text-only paths, so `runner.run()` and `/run_sse` fail outright.

## 2. Converting a scaffolded project

There is no Live template. Scaffold `adk_python`, then make all five edits in one change; stopping after the model swap leaves `uv run pytest` failing.

| # | File | Edit |
|---|---|---|
| 1 | `agent.py` | Point `MODEL` at a Live model and, on Gemini platform, add `client_kwargs={"location": ...}` to the existing `Gemini(...)` (section 3). No `.env` or Terraform change. |
| 2 | `fast_api_app.py` | Delete the `attach_a2a_routes` call and its imports, `app_utils/a2a.py` and the `a2a-sdk` dependency. `/run_live` stays. This is the only sanctioned hand-edit of the A2A wiring. |
| 3 | `tests/integration/test_agent.py` | Rewrite onto `run_live` (below). |
| 4 | `tests/integration/test_server_e2e.py` | Repoint the readiness probe; replace the A2A and SSE tests (below). |
| 5 | the plan | Drop `agents-cli publish gemini`. |

`test_agent.py`: create the session with `InMemorySessionService` first (`run_live` raises "Session not found" otherwise), drive one turn with the section 5 loop, and close the queue in a `finally`. Assert that the final `output_transcription` (`finished` and `text` set) is non-empty and that some `content.parts[].inline_data` carried audio.

`test_server_e2e.py`:
- `wait_for_server()` polls `AGENT_CARD_URL`, which edit 2 deleted; poll `f"{BASE_URL}/list-apps"`. Missed, it raises a `NameError` that `except RequestException` doesn't catch, so every test errors.
- Delete `test_adk_run_sse`, `test_a2a_chat_stream`, `test_agent_card` and, on `agent_runtime`, `test_reasoning_engine_stream`. Add one `/run_live` test: create the session over HTTP first (`/run_live` closes with 1002 otherwise), connect `websockets.asyncio.client.connect` (ships with `google-genai`) to the section 9 URL, send one `content` frame, read until `turnComplete`, send `{"close": true}`, and assert an `outputTranscription` with `finished` and `text`. Frames are camelCase and omit unset keys, so read them with `.get()`. A tool round trip emits an extra `turnComplete` before the answer, so keep reading.

## 3. Models and region

Every supported Live model is native audio: audio in, audio out, no separate text-to-speech.

<!-- gemini-4-live is available on AI Studio / Gemini Live API only; keep Gemini platform on gemini-3.8-live until it launches there. -->

| Model | Gemini platform | AI Studio | Use for |
|---|---|---|---|
| `gemini-4-live` | no | yes | AI Studio default. Unified fast dialogue (default/`MINIMAL`) and background thinking (`low`/`medium`/`high`). |
| `gemini-3.8-live` | yes | yes | Gemini platform default. Low-latency dialogue. |
| `gemini-3.8-live-extended-thinking` | yes | yes | Gemini platform reasoning and background tool calls while it keeps talking. |
| `gemini-live-2.5-flash-native-audio` | yes | no | Legacy, pre-3.8 behavior. |

What 3.8 and 4 changed:

| Area | Behavior |
|---|---|
| Affective dialog | Removed; `enable_affective_dialog` errors. |
| Proactive audio & video | Proactive audio is always on (`proactive_audio=False` errors); constrain it in the instruction where predictability matters. `gemini-4-live` adds opt-in `proactive_video=True`. |
| Function calling | Async (`NON_BLOCKING`) by default. `gemini-4-live` (default/`MINIMAL`) and `gemini-3.8-live` still accept `BLOCKING`; `gemini-4-live` at `low`/`medium`/`high` and `-extended-thinking` reject it. |
| Function scheduling | `SILENT` / `WHEN_IDLE` / `INTERRUPT` work on `gemini-4-live` (default/`MINIMAL`) and `gemini-3.8-live`, not with background thinking. |
| Thinking | `gemini-4-live` uses `thinking_level`: omit or `MINIMAL` for fast default, or `low`/`medium`/`high` for background reasoning (`thinking_budget` and `XHIGH` unsupported). `gemini-3.8-live` takes no `thinking_level`; `-extended-thinking` takes `low`, `medium` or `high` (not `MINIMAL`). |

- Background thinking (`gemini-4-live` at `low`/`medium`/`high`, or `-extended-thinking`) keeps working after `turnComplete: true`. Read `interaction_status`: `IN_PROGRESS` means more output is coming, `IDLE` ends the turn. `--mode adk_live` already handles this; hand-written clients must too.
- Output is audio only: `response_modalities=["TEXT"]` is rejected. Read the transcripts.

On Gemini platform, Live models are served from regional endpoints such as `us-central1`, not `global`, so a valid model id fails under the wrong location. Pin the region on the model:

```python
import os
from google.adk.agents import Agent
from google.adk.models import Gemini

# Use "gemini-4-live" on AI Studio (with LIVE_LOCATION=""); Gemini platform stays on "gemini-3.8-live" until gemini-4-live launches there.
MODEL = os.getenv("LIVE_MODEL", "gemini-3.8-live")
# Gemini platform only; the Gemini API rejects `location`, so leave it empty on AI Studio.
LIVE_LOCATION = os.getenv("LIVE_LOCATION", "us-central1")

root_agent = Agent(
    name="live_assistant",  # in a scaffolded project, keep the scaffolded root agent name
    model=Gemini(
        model=MODEL,
        client_kwargs={"location": LIVE_LOCATION} if LIVE_LOCATION else None,
    ),
    instruction="You are a helpful voice assistant. Keep replies concise.",
)
```

- Pin on the model, not in the environment. Unpinned, the model falls back to `GOOGLE_CLOUD_LOCATION`, which `agents-cli deploy` sets to `global` on Agent Runtime, so an env-only fix breaks once deployed.
- On AI Studio a `location` raises `ValueError: Gemini API does not support project/location.` on connect, which looks like a transport failure; keep the guard.
- Pass only `location` or `project` in `client_kwargs`: its keys replace ADK's, so `http_options` drops Live's `api_version`. The `api_client` override does nothing for Live, which reads `_live_api_client`.
- Live model ids change often; confirm them at https://ai.google.dev/gemini-api/docs/live. Load `.env` before importing the agent module, or `os.getenv` reads the fallback.

## 4. The agent: instruction and voice

A Live agent is a normal `Agent` with an instruction written for the ear. Name the language to speak in there; `language_code` is only a hint. Set the voice per agent on the model, so each agent in a multi-agent system sounds different: `Gemini(model=..., speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Aoede")), language_code="en-US"))`. The agent's `Gemini(speech_config=...)` wins over `RunConfig(speech_config=...)`. An unsupported voice fails at connection time, so test it on the target platform early.

## 5. Driving a turn

`run_live()` is an async generator; `LiveRequestQueue` is the upstream channel. Send and receive concurrently.

```python
from google.adk.agents.live_request_queue import LiveRequestQueue
from google.adk.agents.run_config import RunConfig
from google.genai import types

queue = LiveRequestQueue()  # one per conversation; never reuse across sessions
queue.send_content(types.Content(parts=[types.Part(text="Hello!")]))

async for event in runner.run_live(
    user_id="user", session_id="s1", live_request_queue=queue,
    run_config=RunConfig(response_modalities=["AUDIO"]),
):
    if event.turn_complete:
        break
queue.close()
```

- Audio: `queue.send_realtime(types.Blob(mime_type="audio/pcm;rate=16000", data=pcm))`. Camera or screen frame: `send_realtime` with `mime_type="image/jpeg"`, at most 1 per second at about 768×768. `close()` ends the session.
- Input is 16-bit PCM, 16 kHz, mono; output is 24 kHz. ADK doesn't convert, and wrong rates give garbled audio or a 1007 close. Stream 50 to 100 ms chunks continuously.
- The response modality constrains output only; any input type works.

## 6. RunConfig, VAD, multi-agent

Transcription is on by default (`input_audio_transcription` and `output_audio_transcription`; set `None` to disable). VAD is on by default. Turn it off for push-to-talk, noisy rooms or client-side detection with `RunConfig(realtime_input_config=types.RealtimeInputConfig(automatic_activity_detection=types.AutomaticActivityDetection(disabled=True)))`. With VAD off, bracket each turn: `queue.send_activity_start()` before the first chunk, `queue.send_activity_end()` after the last. The model ignores audio outside the brackets.

Multi-agent Live uses one `LiveRequestQueue` for the whole conversation:
- Coordinator with `sub_agents`: `transfer_to_agent` hands over inside the same `run_live()` loop.
- Graph `Workflow` (it replaces the deprecated `SequentialAgent`): give each stage a Live model and `mode="task"` so it runs its own turns and completes before handing off.

```python
from google.adk.agents import Agent
from google.adk.workflow import START, Workflow

greeter = Agent(model=LIVE_MODEL, name="greeter", mode="task",
                instruction="Greet the caller and confirm their name.")
verifier = Agent(model=LIVE_MODEL, name="verifier", mode="task",
                 instruction="Verify their date of birth.")
root_agent = Workflow(name="intake", edges=[(START, greeter), (greeter, verifier)])
```

- With `sub_agents`, ADK forces transcription on (transfers need text context) even if you set `None`.
- Put `google_search` and `google_maps_grounding` on a grounding sub-agent; they don't mix with other tools.
- Example: https://github.com/google/adk-python/tree/main/contributing/samples/live/workflow.

## 7. Events

Same `Event` model as `run_async`. Control, transcription and terminator frames arrive as separate events with no `content`, so never assume `content` is set. Transcriptions arrive as partial chunks (`finished=False`), then a final aggregate (`finished=True`): consume the aggregate and check both the object and `.text`. On `interrupted`, flush any audio not yet played. Event reference: https://adk.dev/live/events/index.md.

## 8. Session limits

The Live session lasts from `run_live()` until the queue closes; each new `run_live()` re-seeds it from the durable ADK `Session`.

| Default limit | Gemini Live API | Agent Runtime |
|---|---|---|
| Audio-only session | 15 min | 10 min |
| Audio and video session | 2 min | 10 min |
| Connection | about 10 min; ADK reconnects | n/a |

Enable resumption in production (ADK keeps the handle and reconnects itself). Add compression when calls can outlast the limits; it removes the duration limit but summarizes older turns:

```python
run_config = RunConfig(
    response_modalities=["AUDIO"],
    session_resumption=types.SessionResumptionConfig(),
    context_window_compression=types.ContextWindowCompressionConfig(
        trigger_tokens=100_000,
        sliding_window=types.SlidingWindow(target_tokens=80_000),
    ),
)
```

## 9. Serving and clients

`get_fast_api_app` serves a WebSocket at `/run_live` on every target, and the scaffold's `fast_api_app.py` already wires it. Stop at the first step that does the job:

1. `uv run adk web .` (classic ADK UI, mic and camera on `/run_live`) for instruction, voice, tools and barge-in; `agents-cli run "<prompt>" --mode adk_live` for one transcribed turn. Both send text frames and can't target a custom route.
2. Write a client, not a server. Create the session over HTTP, then connect to `ws://host/run_live?app_name=<app>&user_id=<uid>&session_id=<sid>&modalities=AUDIO`. Upstream frames are snake_case `LiveRequest` JSON: `{"content": {...}}`, `{"blob": {...}}` for mic audio, `{"close": true}`; with VAD off, `{"activity_start": {}}` and `{"activity_end": {}}` around the blobs. A `realtime_input` key is dropped silently. Downstream frames are serialized `Event`s, binary on some targets: decode as JSON before treating bytes as audio.
3. Only then add a handler to `fast_api_app.py`: for a `RunConfig` field with no query param (`context_window_compression`, disabling transcription, `tool_thread_pool_config`), custom handshake auth or your own wire protocol. See https://adk.dev/live/custom-server/index.md. Voice is not a reason: set it on the agent.

The client picks `RunConfig` per session (query params include `modalities` and `explicit_vad_signal`), so anything every caller needs belongs in agent code.

`agents-cli run` and `eval` find deployed URLs themselves. A hand-written client on Agent Runtime connects to `wss://{LOC}-aiplatform.googleapis.com/reasoningEngines/ws/internal/{RESOURCE}/api/run_live?...` with `Authorization: Bearer <ADC token>` on the handshake, and creates sessions through the `/api` passthrough. ADK Live agents don't use the managed `AdkApp` `bidi_stream_query` path.

## 10. Tools and latency

A pause over a second sounds like a dropped call. Under about 500 ms, a plain `async def` tool is fine. Seconds: schedule the response as below. Open-ended: a streaming tool (`async def` that yields). A blocking library: `RunConfig.tool_thread_pool_config`.

Scheduling: `tool = FunctionTool(fn)`, then `tool.response_scheduling = types.FunctionResponseScheduling.WHEN_IDLE` (speaks when the caller pauses), `SILENT` (applies quietly) or `INTERRUPT` (speaks as soon as ready).

- `-extended-thinking` runs every tool non-blocking and rejects `response_scheduling`.
- A tool can run a graph `Workflow` with `await tool_context.run_node(workflow, node_input=...)`. Await it directly, never through `asyncio.create_task`.
- Streaming tools: a parameter named `input_stream: LiveRequestQueue` receives inbound realtime frames, and you must also provide a `stop_streaming(function_name: str)` tool. See https://adk.dev/live/tools/index.md.

## 11. Eval

`agents-cli eval generate --mode adk_live` (and `eval run --mode adk_live --format legacy`) runs each case over `/run_live` instead of `/run_sse`; the dataset and `eval grade` are unchanged. Each user turn goes as text over one socket, and the transcript is graded without the audio. Author user-only turns. On Agent Runtime, pass the full engine URL to `--url`.

A socket that connects, then closes with 1011, is a configuration fault: the agent isn't on a Live model, or on Gemini platform its region isn't pinned (section 3).
