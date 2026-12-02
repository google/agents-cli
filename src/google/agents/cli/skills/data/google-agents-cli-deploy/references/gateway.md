# Agent Gateway

Agent Gateway is the networking and security entry and exit point for agent traffic (user to agent, agent to tool, agent to agent). It centralizes access control and governed ingress and egress. It is not a deployment target.

agents-cli has no command to create or manage a gateway. Set one up with Terraform or the Console:
- [Set up an Agent Gateway](https://docs.cloud.google.com/gemini-enterprise-agent-platform/govern/gateways/set-up-agent-gateway)
- [Route Agent Runtime traffic through Agent Gateway](https://docs.cloud.google.com/gemini-enterprise-agent-platform/scale/runtime/agent-gateway-runtime-deploy)
- Terraform: [`google_network_services_agent_gateway`](https://registry.terraform.io/providers/hashicorp/google/latest/docs/resources/network_services_agent_gateway), in the `google-beta` provider
- Gateway with its surrounding enterprise infrastructure: the [genai-factory](https://github.com/GoogleCloudPlatform/genai-factory) blueprints, installed with `agents-cli extension add GoogleCloudPlatform/genai-factory`
- Background: [Agent Gateway overview](https://docs.cloud.google.com/gemini-enterprise-agent-platform/govern/gateways/agent-gateway-overview)

## Bind the agent

`agents-cli deploy` binds an Agent Runtime agent to an existing gateway as part of the create or update call. The agent needs Agent Identity. New projects have it on (`create_params.agent_runtime.identity_default: agent_identity`); on an older agent, add `--agent-identity`.

```bash
agents-cli deploy --agent-identity \
  --agent-gateway-egress projects/PROJECT/locations/REGION/agentGateways/EGRESS_GATEWAY \
  --agent-gateway-ingress projects/PROJECT/locations/REGION/agentGateways/INGRESS_GATEWAY
```

- The egress gateway must have `governedAccessPath=AGENT_TO_ANYWHERE`, the ingress gateway `CLIENT_TO_AGENT`.
- An empty value unbinds; omitting the flag leaves the binding as it is.
- Only Agent Runtime supports binding.

## Trust the egress gateway's CA

An egress gateway decrypts and inspects outbound TLS, so the image must trust the gateway's root CA. Turn that on in the project:

```bash
agents-cli scaffold enhance . --agent-gateway
```

New projects can pass `--agent-gateway` to `agents-cli create`. Either way the Dockerfile consumes the `AGENT_GATEWAY_ROOT_CERTIFICATES` build arg the platform injects, and the manifest records `agent_gateway: true` under `create_params` so `scaffold upgrade` keeps it. For `adk_python`, the flag also makes `app/fast_api_app.py` default aiohttp to `trust_env=True` so it uses the egress proxy, and adds metadata and loopback hosts to `NO_PROXY`. `--no-agent-gateway` removes the setup. Deploying with `--agent-gateway-egress` against a Dockerfile without the build arg fails and names this command.
