<div align="center">
  <img src="https://raw.githubusercontent.com/google/agents-cli/main/docs/src/assets/logo_sm.png" alt="agents-cli logo" width="120" />
  <h1><code>agents-cli</code></h1>
  <p>CLI, coding-agent skills, and web UI for building and deploying agents on Google Cloud.</p>

  <p>
    <a href="#get-started">Get started</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="#cli-commands">Commands</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="#agent-command-center">Agent Command Center</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="https://google.github.io/agents-cli/">Docs</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="https://github.com/google/agents-cli/blob/v2/RELEASE_NOTES.md">Release notes</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="https://github.com/google/agents-cli/issues/new?labels=v2-alpha">Issues</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="https://pypi.org/project/google-agents-cli/">PyPI</a>
  </p>
</div>

---

<!-- RELEASE-CHANNEL: START -->
> **Alpha:** Agents CLI 2.0 is under active development and may have breaking changes. For the stable 1.x release, see the [`main` branch](https://github.com/google/agents-cli/tree/main). See [What's new in 2.0 alpha](https://google.github.io/agents-cli/reference/whats-new-2.0/) for the 2.0 changes.
<!-- RELEASE-CHANNEL: END -->

Use Agents CLI from your coding agent ([Antigravity CLI](https://antigravity.google/), [Claude Code](https://docs.anthropic.com/en/docs/claude-code), [Codex](https://github.com/openai/codex), and others) or directly in your terminal to scaffold, evaluate, deploy, and monitor ADK and other framework agents.

<a id="get-started"></a>

## Get started

**Prerequisites**: Python 3.11+, [uv](https://docs.astral.sh/uv/getting-started/installation/), and [Node.js](https://nodejs.org/en/download) (recommended for skill updates).

### Install

```bash
uvx 'google-agents-cli>=2.0.0a0' setup
```

<details>
<summary>Try without installing, or install skills only</summary>

Launch Agent Command Center ephemerally without replacing an existing 1.x install:

```bash
uvx 'google-agents-cli>=2.0.0a0' ui
```

Install the 2.0 alpha skills only:

```bash
npx skills add https://github.com/google/agents-cli/tree/v2
```

</details>

### Build an agent

Open your coding agent and ask it to build an agent, for example: *"Use agents-cli to build a caveman-style agent that compresses verbose text into terse, technical grunts."*

Or scaffold a project directly from your terminal:

```bash
agents-cli create my-agent -y
```

Follow the [quickstart tutorial](https://google.github.io/agents-cli/guide/quickstart-tutorial/) for a step-by-step walkthrough.

### Open the local UI

Run Agent Command Center from your project directory:

```bash
agents-cli ui
```

Pass `--playground` to open interactive chat directly for any single agent, or read the [Agent Command Center guide](https://google.github.io/agents-cli/guide/command-center/).

<a id="cli-commands"></a>

## Core commands

| Command | What it does |
| --- | --- |
| `agents-cli setup` | Install the CLI and bundled skills into coding agents |
| `agents-cli create <name> -y` | Create a new agent project (`adk_python` template by default) |
| `agents-cli ui` | Open Agent Command Center for local and deployed agents |
| `agents-cli eval run` | Run your agent over an eval dataset and grade the traces |
| `agents-cli deploy` | Deploy to Google Cloud (Agent Runtime, Cloud Run, or GKE) |
| `agents-cli publish gemini` | Register your agent with Gemini Enterprise |

See the [CLI reference](https://google.github.io/agents-cli/cli/) (or run `agents-cli <command> --help` for new 2.0 subcommands) and the [skills reference](https://google.github.io/agents-cli/reference/skills/) for the bundled coding-agent skills.

## Agent Command Center

Agent Command Center provides a visual workspace across your agent lifecycle:

- **Fleet overview**: See local and deployed agents side by side.
- **Build and evaluate**: Test in Playground and review eval runs.
- **Ship and operate**: Track deployments, traces, and live health.

Read the [Command Center guide](https://google.github.io/agents-cli/guide/command-center/) or visit the [Agent Command Center repository](https://github.com/google/adk-web/tree/v2) for walkthroughs and frontend source.

<!-- ALPHA-STATUS: START -->

## Current limitations

- **Language support**: ADK Python and ADK Go are supported end to end. Java, Kotlin, and TypeScript templates are experimental (behind experiment flags on create) with Cloud Run deploy and local Command Center Playground support.
- **Local hub only**: Agent Command Center runs locally on `127.0.0.1:8090` without shared team hosting.
- **Easy rollback**: Run `uv tool install --force google-agents-cli` at any time to return to the stable 1.x release.

<!-- ALPHA-STATUS: END -->

## Architecture

Agents CLI builds on the Google Cloud agent stack:

![Architecture](https://raw.githubusercontent.com/google/agents-cli/main/docs/src/assets/architecture.png "Architecture")

## FAQ

**Is Agents CLI an alternative to coding agents?**<br>
No. Agents CLI is a tool for coding agents, not a coding agent itself. It provides the skills, CLI commands, and local UI that help your coding agent build, evaluate, and deploy agents on Google Cloud.

**How is Agents CLI different from using `adk` directly?**<br>
[ADK](https://adk.dev/) is an agent framework. Agents CLI adds the project lifecycle toolchain around ADK and other frameworks, including scaffolding, evaluation, deployment, observability, and Agent Command Center.

**Do I need Google Cloud?**<br>
For local development (`create`, `run`, `eval`, `ui`), no. You can use an [AI Studio API key](https://aistudio.google.com/apikey) to run Gemini locally. For deployment and cloud monitoring features, yes.

**Can I use Agents CLI with an existing project?**<br>
Yes. Run `agents-cli scaffold enhance` to add deployment and CI/CD to an existing project.

**How can I extend Agents CLI?**<br>
Add domain skills alongside the bundled skills, or install framework and infrastructure extensions with `agents-cli extension add`. For example, [genai-factory](https://github.com/GoogleCloudPlatform/genai-factory) provides Terraform blueprints for GenAI infrastructure via `agents-cli extension add GoogleCloudPlatform/genai-factory`.

## Feedback and contributing

- **Bugs and feature requests**: [Open an alpha issue](https://github.com/google/agents-cli/issues/new?labels=v2-alpha) on GitHub and include the output of `agents-cli info`.
- **Share what you built**: Reach out to [agents-cli@google.com](mailto:agents-cli@google.com).
- **Contributing**: Pull requests are not currently accepted. See the [contributing guide](https://github.com/google/agents-cli/blob/v2/CONTRIBUTING.md) for details.

## Telemetry

By default, `agents-cli` emits a single usage signal per command invocation to help improve the tool. Each signal is a structured log entry written to your own Google Cloud project: `GOOGLE_CLOUD_PROJECT`, or the default project of your Application Default Credentials (`logName=projects/<project>/logs/agents-cli`), where you can query it in Cloud Logging. Each entry records only metadata such as command name (for example `deploy` or `scaffold.create`), exit code, error class, duration (measured from command dispatch to exit, excluding CLI startup), CLI and Python versions, and operating system. It never records file contents, arguments, or other inputs. Extension commands are recorded without their names. An extension-served command is marked as an extension command, and the extension is named only if installed from a repository in the `google` GitHub organization.

The request that writes the log entry also carries usage metadata in its `User-Agent` and `X-Goog-Api-Client` headers, which Google receives for Agents CLI usage analytics: CLI and Python versions, operating system and release, CPU architecture, command name, and a random per-invocation ID. Log entry contents such as exit code, error class, and duration stay in your project.

Agent Command Center (`agents-cli ui`) runs `agents-cli` commands for you, such as listing traces or eval runs. The local hub records the same signal for those calls, at most once per command per page request, adds `environment/acc` to the headers to distinguish them from terminal commands, and sends them in batches every few minutes. That signal records only the command name, never the agent, trace, or dataset. Each Playground turn counts once (`ui.playground.run`, or `ui.playground.live` for a live session), without the agent name or conversation content. The same opt-out covers Command Center telemetry.

To opt out persistently, disable CLI usage telemetry (saved to `~/.config/agents-cli/config.json` on Linux/macOS, or `%APPDATA%\agents-cli\config.json` on Windows):

```bash
agents-cli telemetry disable
```

To re-enable or inspect the effective state (including the source that decided it):

```bash
agents-cli telemetry enable
agents-cli telemetry status
```

You can also override telemetry per shell with environment variables (which take precedence over the saved setting):

```bash
# Standard donottrack.sh variable (highest priority; always disables telemetry)
export DO_NOT_TRACK=1

# Agents CLI variable (0, false, no, or off to disable; 1, true, yes, or on to enable)
export AGENTS_CLI_TELEMETRY=0
```

If you have not saved a preference in `agents-cli` and `~/.adk/config.json` has `"telemetry": false`, `agents-cli` honors that ADK opt-out read-only without modifying `~/.adk/config.json`. Run `agents-cli telemetry status` or `agents-cli info` to check the current telemetry state.

## Terms of service

Agents CLI uses Google Cloud APIs. When you deploy agents, you deploy resources in your own Google Cloud project and are responsible for those resources. Review the [Google Cloud Service Terms](https://cloud.google.com/terms/service-terms) for details.

## Preview

Alpha features are subject to the "Pre-GA Offerings Terms" in the General Service Terms section of the [Service Specific Terms](https://cloud.google.com/terms/service-terms#1). Pre-GA features are available "as is" and might have limited support. See the [launch stage descriptions](https://cloud.google.com/products?hl=en#product-launch-stages) for details.
