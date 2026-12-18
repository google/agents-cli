# ADK publish notes

Prerequisites, A2A registration, the full flag set (`agents-cli publish gemini --help`) and Agent Registry live in the publish skill (call the Skill tool with `google-agents-cli-publish`). This page holds the ADK registration mode.

## ADK registration

For an ADK agent on Agent Runtime, `publish gemini` defaults to ADK registration: the Gemini app calls the engine natively through `:streamQuery` on its reasoning-engine resource, authenticated end to end, with no agent card. Use it whenever the agent is an ADK app on Agent Runtime, and for agents that need an OAuth authorization (`--authorization-id`).

```bash
agents-cli publish gemini \
  --registration-type adk \
  --agent-runtime-id projects/123456/locations/us-east1/reasoningEngines/789 \
  --gemini-app-id projects/123456/locations/global/collections/default_collection/engines/my-app
```

- With `.agents-cli/deployment_metadata.json` (or legacy `deployment_metadata.json`) from `agents-cli deploy`, the runtime id and registration type are detected, so `--gemini-app-id` alone is enough.
- `--tool-description` applies to ADK registration only.
- It needs the ADK `class_methods` contract on the engine, which deploy declares only when the framework is `google-adk` (`adk-deploy.md`).
- A2A registration of an ADK agent on Agent Runtime works with `--registration-type a2a`, but the CLI warns: prefer ADK registration there.

## Debugging an ADK invocation

`:streamQuery` dispatches to the `AdkApp` method `streaming_agent_run_with_events`. When the Gemini app's call fails, search the engine's `reasoning_engine_stderr` logs for `streaming_agent_run_with_events` to find the underlying error.

## Agent card paths

The card path depends on the language, not the framework; the publish skill lists it.

## Live agents

The Gemini app has no Live transport. A Live agent drops its A2A card during conversion (`adk-python-live.md`, section 2) and can't be published; publish a text agent instead.
