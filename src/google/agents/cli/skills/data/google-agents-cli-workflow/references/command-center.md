# Agent Command Center

Agent Command Center is the local web UI for chatting with agents, inspecting traces and eval runs, and checking deployed services. Run `agents-cli ui --help` or `agents-cli hub --help` for flags.

## Open Command Center

Run `agents-cli ui` from an agent directory (or pass `<dir>` for another folder):

- **Supported local runtime (Python, Go, Java, Kotlin, or TypeScript):** opens directly on the agent's Playground (chat) view.
- **Other languages or custom runtimes:** opens on the agent's Overview view; pass `--playground` to open Playground instead.
- **Outside an agent folder:** opens Command Center Home or Deployments.

When run by a coding agent or without a display, `agents-cli ui` prints the URL instead of opening a browser (override with `--open` or `--no-open`). Commands such as `scaffold create`, `eval run`, and `deploy` also print a Command Center link.

Done when `agents-cli ui` prints the Command Center URL and you share it with the user.

## Troubleshoot the local hub

`agents-cli ui` automatically starts a shared background hub on `127.0.0.1:8090`. Manage it directly only when it fails to respond or another process holds port 8090:

```bash
agents-cli hub status              # check running state, port, pid, and log path
agents-cli hub logs                # print hub logs (-f to follow)
agents-cli hub restart             # restart the background hub; open tabs reconnect
agents-cli hub stop                # stop the background hub
agents-cli hub serve --port-fallback  # run in foreground on a free port if 8090 is busy
```

Use `--port <port>` with `agents-cli hub serve` to pick a specific port.

Done when `agents-cli hub status` reports the hub is running.

## Register or link deployed agents

To register an agent deployed outside agents-cli or link a running deployment to its repo, call the Skill tool with `google-agents-cli-publish` and read `references/register-in-command-center.md`. No Skill tool: read `../../google-agents-cli-publish/references/register-in-command-center.md` instead.
