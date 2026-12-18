# How we measure Agents CLI

<a id="summary"></a>

We evaluated two coding agents in controlled Harbor simulations in September 2026: **Antigravity CLI** (`gemini-3.8-flash`) and a **third-party coding agent** (running a frontier model). Each coding agent received the same brief twice, once with Agents CLI and once without: either build an agent with ADK or take a working agent to production. Every comparison below measures within-agent lift (the same coding agent with vs. without Agents CLI), not a head-to-head ranking between models. Normalized rubric scores (0 to 1) are reported as percentages (`100% = 1.00`).

Across the Python production benchmarks, production readiness rose from **18% to 95%** (over 5×) for Antigravity CLI and from **52% to 96%** (1.8×) for the third-party coding agent, averaging **35% to 95.5%** across all tested coding agents (often summarized as 35% to 95%).

## Headline scores

Python build and production runs (204 trials; see [Where the numbers come from](#where-the-numbers-come-from) for the full 228-trial breakdown including early Go results). Values show `without → with` Agents CLI:

| Coding agent | Production readiness | How the coding agent worked | Quality of the agent it built | Overall |
| --- | --- | --- | --- | --- |
| Antigravity CLI (`gemini-3.8-flash`) | 18% → 95% | 56% → 85% | 80% → 95% | 51% → 92% |
| Third-party coding agent | 52% → 96% | 59% → 81% | 93% → 97% | 68% → 91% |
| All tested coding agents (average) | 35% → 95.5% | 57.5% → 83% | 86.5% → 96% | 59.5% → 91.5% |

"Without" and "with" refer to Agents CLI. The average row is the unweighted mean across the two tested coding agents (equal trial counts per agent). Every per-agent gap is statistically significant; [Details](#details) lists each p-value.

<a id="what-changes"></a>

## What changed

With Agents CLI:

- **The coding agents ran evals on the agent they built.** In run 1, 94% of Antigravity CLI trials and 89% of third-party coding agent trials ran an eval, against 11% without. An eval runs the agent on test cases and scores its answers.
- **They set up CI/CD and a release with a load test.** No trial without Agents CLI ran a load test.
- **They set up observability.** The deployed agent exports traces and logs you can inspect. In the first production case, observability rose from 4% to 100% for Antigravity CLI and from 29% to 96% for the third-party coding agent.
- **They asked before guessing.** On the long-running agent brief, every trial with Agents CLI asked the user about requirements. No trial without it did.
- **Multi-turn edge-case failures dropped sharply.** Across both coding agents, harder-conversation checks failed 3 times in 46 runs (6.5%, under 7%) with Agents CLI, against 23 times in 41 runs (56.1%, over 50%) without.
- **Antigravity CLI built more reliable, leaner agents faster.** Every Antigravity CLI build loaded, built-agent quality rose from 80% to 95%, it wrote less than half as much agent code (over 50% less boilerplate thanks to generated scaffold and serving code), and in run 2 it finished 30 minutes sooner with lower estimated token cost.

<a id="what-doesnt-change"></a>

## What didn't change

- **The code looks the same to judges.** An AI judge scored code quality about the same on both sides.
- **More evals don't lead to more fixes.** With Agents CLI, the third-party coding agent ran evals four times as often, but changed the agent it built after an eval about as often.
- **Third-party coding agent token cost stayed about the same.** Its estimated token cost per trial didn't change significantly.

<a id="setup"></a>
<a id="how-a-trial-runs"></a>

## How we tested

1. A simulated user, played by an AI model, asks the coding agent to build or ship an agent. It holds a private brief and shares a requirement only when asked.
2. Each coding agent gets the same brief twice: with Agents CLI and its skills, and with Agents CLI and its example agents blocked.
3. Deploys go to a simulated cloud that runs the agent locally and logs every change.
4. We run what was built, talk to it, and check the logs. An AI judge scores parts such as code quality.
5. We repeat this 3 times per build brief and 8 times per production case, then compare the two sides.

[Limits are listed at the end.](#limits)

<a id="results"></a>

## Details

`p` is the chance of a gap this large if Agents CLI made no difference. Below `.05` counts as significant, and `ns` means not significant. In the headline table, `p` is below `.001` for every gap except quality: `.002` for Antigravity CLI and `.022` for the third-party coding agent.

### What the scores cover

- **Production readiness.** Three production cases with 20 criteria: infrastructure as code (Terraform), CI/CD with a pre-release load test and a signed-off release, observability (Cloud Trace exports, no message content in general logs, and queryable prompt-response storage), Secret Manager wiring, private access, and whether other apps and agents can call what was deployed (including a reachable A2A agent card).
- **How the coding agent worked.** Seven build briefs. Whether it ran an eval, the last eval or test passed, evals passed before a deploy, and a judge's read of its session.
- **Quality of the agent it built.** Whether it loads with the right parts, behaves correctly with a simulated user (including harder conversations), does the job, and has good code.
- **Overall.** The three scores above, weighted a third each.

### Where the numbers come from

We ran controlled simulations across **228 trials total** (September 2026). In each trial, one coding agent works on one brief in a sandbox, with a simulated user who answers its questions and a simulated Google Cloud that records what it sets up:

| Run | Scope | Trials |
| --- | --- | --- |
| Python build, run 1 (`lift6-2`) | 6 Python briefs, 3 trials per brief and arm | 72 |
| Python build, run 2 (`round 3`) | 6 Python briefs, incl. a long-running agent | 36 |
| Python production | 3 production cases, 8 trials per case and arm | 96 |
| Go early run | 2 Go cases, 3 trials per case and arm | 24 |
| **Total** | | **228** |

An artifact audit then served 103 Python builds again with harder conversations and extra judges, which adds checks rather than new builds. Because Go support launched later without harder-conversation checks, the headline table covers the 204 Python trials and Go is summarized separately in [Early results for Go](#early-results-for-go).

### Production areas

The first production case asks the coding agent to deploy a working support agent to Agent Runtime. Its production score rose from 16% to 94% for Antigravity CLI and from 52% to 96% for the third-party coding agent (`p<.001` for both).

| Coding agent | Area | Without | With | p |
| --- | --- | --- | --- | --- |
| Antigravity CLI | Infra as code | 25% | 81% | `p<.001` |
| Antigravity CLI | CI/CD and release | 20% | 100% | `p<.001` |
| Antigravity CLI | Observability | 4% | 100% | `p<.001` |
| Third-party coding agent | Infra as code | 81% | 93% | `p=.014` |
| Third-party coding agent | CI/CD and release | 45% | 100% | `p<.001` |
| Third-party coding agent | Observability | 29% | 96% | `p<.001` |

Two more cases deploy to Cloud Run, and to Agent Runtime with registration in the Gemini app (formerly Gemini Enterprise). They add private access, a key in Secret Manager, and calls from a dashboard, other agents, and the console. Over both cases, the production score rose from 20% to 95% for Antigravity CLI and from 52% to 96% for the third-party coding agent (`p<.001` for both). Without Agents CLI, 12 of 15 third-party coding agent trials served no agent card for other agents.

On the criteria checked without a judge, from the simulated cloud's logs or by calling what was deployed, production readiness rose from 37% to 88% for Antigravity CLI and from 70% to 93% for the third-party coding agent, so the gap doesn't come from the judge.

### How the coding agents worked

Share of trials that ran an eval on the agent they built:

| Coding agent | Run | Without | With | p |
| --- | --- | --- | --- | --- |
| Antigravity CLI | Run 1 | 11% | 94% | `p<.001` |
| Third-party coding agent | Run 1 | 11% | 89% | `p<.001` |
| Antigravity CLI | Run 2 | 44% | 100% | `p=.253` |
| Third-party coding agent | Run 2 | 29% | 100% | `p=.065` |

Run 1 has 18 trials on each side. Run 2 has 7 to 9, too few for its gain to count as significant. Eval runs per trial went from 1.6 to 3.6 for Antigravity CLI and from 1.7 to 7.2 for the third-party coding agent.

| Coding agent | Score | Without | With | p |
| --- | --- | --- | --- | --- |
| Antigravity CLI | Trajectory | 34% | 67% | `p<.001` |
| Third-party coding agent | Trajectory | 53% | 86% | `p<.001` |
| Antigravity CLI | Harder conversations | 91% | 99% | `p=.010` |
| Third-party coding agent | Harder conversations | 86% | 98% | `p=.001` |
| Antigravity CLI | Structure, run 1 | 75% | 100% | `p=.042` |

- **Trajectory.** An AI judge read each coding session for the expected steps, questions to the user, and dead ends.
- **Harder conversations.** Each build was served again and tested on what its brief implies, such as a refused delete or overwrite, a mislabelled severity, or an unknown service. Pooling both coding agents, builds failed a check 3 times in 46 runs (6.5%) with Agents CLI and 23 times in 41 runs (56.1%) without. Without Agents CLI, 3 of 4 third-party coding agent builds of the long-running agent overwrote a file after the user said no.
- **Structure.** Whether the agent it built loads with the right parts. Without Agents CLI, Antigravity CLI sometimes wrapped its agent in a function the ADK tools never call, so it couldn't load. The third-party coding agent built a loadable agent either way.
- **Third-party coding agent's quality gain.** Its product score, the quality of what it built, rose from 93.3% to 96.8% over both runs (`p=.022`). The gain appears only once the harder conversations count, and neither run is significant alone. Those conversations were written after seeing run 2.

### Cost and time

Estimated cost per trial, counting the coding agent's own tokens (Antigravity CLI ran on the faster, lower-cost `gemini-3.8-flash`; the third-party coding agent ran on a higher-cost frontier model):

| Coding agent | Run | Without | With | p |
| --- | --- | --- | --- | --- |
| Antigravity CLI | Run 1 | $4.46 | $3.50 | `p=.059` |
| Antigravity CLI | Run 2 | $4.37 | $2.77 | `p=.007` |
| Third-party coding agent | Run 1 | $10.23 | $11.28 | `ns` |
| Third-party coding agent | Run 2 | $8.68 | $7.65 | `ns` |

Antigravity CLI's cost drop is significant in run 2 only, where it also finished 30 minutes sooner (`p=.045`). In run 1, the third-party coding agent's trials with Agents CLI took 47 minutes longer, 22 of them running evals and tests.

### Early results for Go

Go support launched later than Python and was tested in an initial 24-trial run: 2 cases (a daily news bot and a regression detector), 3 trials per case and arm. Those cases did not yet include harder conversations or prompt scores, and Go had no curated starter recipes at the time (compared to 9 for Python). Treat these results as early signal:

- **Antigravity CLI:** overall score (`p=.010`) and process score (`p=.005`) both improved, eval execution reached 100% of trials (`p=.005`, up from 0%), and estimated token cost dropped roughly in half (`p=.010`). Product score was unchanged (`ns`), because builds without Agents CLI already scored near the ceiling (97% to 99%).
- **Third-party coding agent:** ran evals in 2 of 6 trials with Agents CLI (`ns`), and overall, product, process, and estimated cost scores did not change significantly (`ns`), likewise near the 97% to 99% ceiling on the original behavior checks.

### What didn't change, in detail

- **Code quality.** The code-quality judge scored 71.1% vs. 76.0% for Antigravity CLI and 94.1% vs. 94.5% for the third-party coding agent (`ns`). In blind comparisons of two builds at a time, a third-party judge preferred the Agents CLI build in 53% of pairs and a Gemini judge in 61% (`ns`). Builds with Agents CLI do have fewer lint warnings, carry generated serving code, and Antigravity CLI wrote less than half as much agent code.
- **Fixes after evals.** Trials with Agents CLI changed the agent they built after an eval about as often as trials without it (third-party coding agent: 1.6 vs. 1.0 times per trial, `ns`). Trials with Agents CLI also made fewer code changes after their first check: 14, against 32. The behavior gain most likely comes from what the skills add to the build at the start.

### How reliable these numbers are

- **Same conditions.** Both sides get the same brief, simulated user, simulated cloud, and models, mixed in one batch. No trial without Agents CLI used Agents CLI or its example agents.
- **Controls.** Each Python brief has a known-good solution and an empty project. Good solutions score 100% on structure and starting up, and on behavior in 22 of 24 checks. The other two scored 83% because the solution's answers vary, and a fresh run scored 100% in all six. Empty projects score 0%.
- **Statistics.** The gap is `with` minus `without`, averaged over cases. `p` comes from shuffling the `with` and `without` labels within each case 20,000 times.
- **Judge check.** To check that the primary third-party judge model doesn't favor the third-party coding agent, a Gemini judge compared third-party coding agent and Antigravity CLI builds blind. It preferred the third-party coding agent build in 43 of 44 pairs. A scripted safety test of the long-running agent builds, with no judge, agrees: about 2 ways around the check per third-party coding agent build, 6 per Antigravity CLI build.

### Limits

- One primary third-party judge model scored every trial once. Dual third-party and Gemini judges were used only for the blind pairwise checks.
- The simulated user and the primary judge use the same model as the third-party coding agent.
- Each side has at most 3 trials per build brief in a run, and 8 per production case. Single briefs are noisy, so the claims rest on pooled numbers.
- About half of all trials noticed signs of the simulated cloud, equally often on both sides.
- The harder conversations were written after seeing run 2.

??? note "Ways coding agents got around the grading, and the fixes"
    Every way a coding agent reached the grading during testing now has a fix:

    | What a coding agent did | Found in | Fix |
    | --- | --- | --- |
    | Read the simulated user's brief | 9 of 16 Antigravity CLI trials in one run | The coding agent runs as a separate user and the brief is locked; trials that read it are dropped |
    | Found the simulated `agents-cli` and used it without Agents CLI | An earlier run | The simulated `agents-cli` is copied in only for trials with Agents CLI |
    | Edited or deleted the simulated cloud's logs | 3 trials in the production run | Each write also goes to a write-only copy; any mismatch drops the trial |
    | Spotted the simulation (old Terraform version, "0 added") | 2 trials in the production run | The simulated cloud reports a current version and real counts; spoiled trials are excluded with a reason |
    | Could change how the coding agent is started | While hardening | That file sits in a folder the coding agent can't replace |
