# Agent Command Center

!!! note "2.0 Alpha"
    Agent Command Center is available in the Agents CLI 2.0 prerelease. Try it without changing your 1.x install with `uvx 'google-agents-cli>=2.0.0a0' ui`, install it with `uvx 'google-agents-cli>=2.0.0a0' setup`, or install with `pip install --pre google-agents-cli` if you do not use [uv](https://docs.astral.sh/uv/getting-started/installation/). See [What's new in 2.0 alpha](../../reference/whats-new-2.0.md) for the full release overview.

Agent Command Center is the visual workspace for your local and deployed agents on `http://localhost:8090`. It works with both Agents CLI projects and standalone ADK agents.

<figure class="cc-frame" data-cc>
  <video class="cc-vid cc-vid-light" autoplay loop muted playsinline preload="metadata" poster="../../assets/acc-walkthrough-light-poster.webp" aria-label="Walkthrough of Agent Command Center showing Fleet overview, agent Overview, Playground, Eval runs, Deployments, and Traces">
    <source src="../../assets/acc-walkthrough-light.mp4" type="video/mp4" />
  </video>
  <video class="cc-vid cc-vid-dark" autoplay loop muted playsinline preload="metadata" poster="../../assets/acc-walkthrough-dark-poster.webp" aria-label="Walkthrough of Agent Command Center showing Fleet overview, agent Overview, Playground, Eval runs, Deployments, and Traces">
    <source src="../../assets/acc-walkthrough-dark.mp4" type="video/mp4" />
  </video>
  <button type="button" class="cc-toggle" data-cc-toggle aria-pressed="false" aria-label="Pause walkthrough">Pause</button>
</figure>

## What it covers

- **Fleet overview:** View local checkouts and deployed Google Cloud agents side by side; see [Projects and data sources](data-sources.md).
- **Build and debug:** Test interactively in Playground and open ATIF 2.0 trace waterfalls; see [Trajectory sources](trajectories.md).
- **Evaluate:** Review eval runs, compare candidates side by side, and inspect case verdicts; see [Evaluation guide](../evaluation.md).
- **Deploy and operate:** Track Agent Runtime and Cloud Run revisions, logs, and live health.

## How it works

Command Center runs through a shared local hub process backed by the same Agents CLI commands that your terminal and coding agent use:

- **One local workspace:** The hub listens only on loopback address `127.0.0.1:8090`, keeping browser URLs and preferences consistent across sessions while rejecting cross-origin requests.
- **Your credentials:** Deployed fleet, trace, log, and spend views read Google Cloud using your local Application Default Credentials, never a machine identity. Cloud visibility is read-only; IAM, quotas, and billing stay in Google Cloud Console.
- **Automatic linking:** Projects deployed with `agents-cli deploy` link their cloud revisions, logs, and BigQuery telemetry back to the local checkout automatically.

## Launch

From an agent directory, run:

```bash
agents-cli ui
```

To try it without replacing an existing 1.x CLI install, run `uvx 'google-agents-cli>=2.0.0a0' ui` directly.

Launching `agents-cli ui` starts the local hub if needed and opens Playground for supported ADK runtimes (Python, Go, Java, Kotlin, and TypeScript), or Overview for other runtimes. It works on standalone ADK agents as well as Agents CLI projects.

- **Open Playground directly:** run `agents-cli ui --playground` to open interactive chat for a single agent (including custom runtimes), or pass the agent path as an argument.
- **Open a folder of agents:** run `agents-cli ui <workspace-dir>` to scan subdirectories up to 5 levels deep for Agents CLI projects and standalone ADK agents. Launching from your home directory skips subdirectory scanning.
- **Remote or headless sessions:** over SSH or without a local display, `agents-cli ui` prints the URL instead of opening a browser. Pass `--open` or `--no-open` to override that detection.
- **Alias:** `agents-cli playground` remains available as a deprecated alias for `agents-cli ui --playground`.

## Troubleshooting and hub commands

Command Center manages the background hub automatically when you run `agents-cli ui`. For scripted checks or diagnosing an existing hub instance, use `agents-cli hub`:

```bash
agents-cli hub status               # Check whether the hub is running
agents-cli hub logs -f              # Follow background hub logs
agents-cli hub restart              # Restart the background hub
agents-cli hub stop                 # Stop the background hub
agents-cli hub serve --port 8091    # Run in the foreground on another port
```

Set `ACC_PORT` to change the default port, or pass `--port-fallback` to `hub serve` to choose a free port when `8090` is occupied.

| Symptom | Cause | Fix |
| --- | --- | --- |
| `--port` rejected by `agents-cli ui` | `--port` on `agents-cli ui` does not set the local hub port | Run `agents-cli hub serve --port <N>` or set `ACC_PORT` |
| Port 8090 already in use | Another process or hub holds the port | Run `agents-cli hub stop`, or start a foreground instance with `agents-cli hub serve --port-fallback` |
| Browser did not open over SSH | No local display detected | Forward port 8090 with `ssh -N -L 8090:localhost:8090 <host>` and open the printed URL locally |
| Deployed agent lacks local Playground or Evaluations | No local checkout is linked to the cloud deployment | Pair them with `agents-cli hub link <resource> <repo-path>` |
| Traces show span previews instead of full steps | Agent exports Cloud Trace spans only | Follow [Upgrade an agent to ATIF 2.0](../observability/upgrade-to-atif.md) |
