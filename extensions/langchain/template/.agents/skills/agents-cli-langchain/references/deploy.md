# Deploying and publishing this project

The deploy and publish stage skills hold the lifecycle: target choice, the approval gate, Terraform, secrets, IAM and registration. This page holds what changes for this template.

- Target: `scaffold create` records `framework: custom` in `agents-cli-manifest.yaml`, and `agents-cli deploy` labels the Agent Runtime agent with it. Any label other than `google-adk` leaves out the ADK runtime contract, so on Agent Runtime the agent serves and exports traces to Cloud Trace, but the Console playground can't invoke the agent, the Console session and trace views stay empty and `publish gemini` refuses it. Deploy to `cloud_run` or `gke`.
- Sessions: on `cloud_run` and `gke`, the template offers `--session-type in_memory` (default) or `cloud_sql` (Postgres checkpointer and long-term store; `agent_platform_sessions` is ADK-only). With `cloud_sql`, `infra single-project --apply` provisions Cloud SQL and `app/app_utils/services.py` wires `AsyncPostgresSaver` and `AsyncPostgresStore` onto `root_agent` at startup (`langchain.md`, *Persistence*). Without DB credentials, it falls back to `InMemorySaver` and `InMemoryStore`.
- Data residency: without an API key, `app/agent.py` sets `GOOGLE_CLOUD_LOCATION` to `global` in code, over `.env` and the service env. To keep processing in a region or jurisdiction, change that line to the region or to `eu` or `us`.
- Publish: on `cloud_run` or `gke`, `publish gemini` registers over A2A with the card at `/a2a/app/.well-known/agent-card.json`. Done when the agent answers a prompt in the Gemini Enterprise app.
