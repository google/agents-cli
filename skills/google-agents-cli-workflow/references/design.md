# Design playbook

Turns the user's idea into an approved `.agents-cli-spec.md`. Use the full playbook for multi-agent, external-auth or safety-critical agents. A single-tool agent with a fixed persona needs only a couple of questions, a 2-3 sentence spec and one approval. When unsure, start light and add depth as complexity shows up.

## Contents

- The gate
- Rounds
- Questions by context
- When you can't ask
- Approaches
- Scope
- Write and review the spec
- Spec template

## The gate

Clone, scaffold and write code only after the user approves the spec. Finding matching recipes is part of design. When the design matches the trigger list in `SKILL.md` section 2, on an ADK project or once the user picks ADK Python for a new one, call the Skill tool with `google-agents-cli-adk-code` and read its `references/recipes.md` before your next reply. Name the matching recipe in that reply, even when it is only a question. No match: skip both. On another framework, read its extension's skill before the spec (`extension.md`, *Find a first-party extension*).

## Rounds

Map the design as a tree: each decision opens the ones that hang off it. A round asks the frontier, every decision whose prerequisites are already settled:

- Number each question and give your recommended answer, worded so "yes" accepts it. Prefer multiple choice.
- Ask for the user's own data (hours, prices, policies, records) with no suggested or example values: a "yes" to one hard-codes made-up data.
- A question that depends on another one still open waits for a later round.
- Wait for the answers, then recompute the frontier and ask the next round.
- Facts are yours to find: files, `agents-cli info`, docs, the recipe catalog. Decisions are the user's.

A typical new project runs the problem, its users, example conversations and the reply's content and format first; then tools, data sources with their auth, and safety limits; then the deployment wish; and the stack last.

Done when every branch is visited and nothing is silently assumed. The spec approval confirms the shared understanding.

## Questions by context

SKILL.md section 2 sets the question rules. Add these when they apply:

- New project: the stack question comes last, after the problem, tools, data and limits. Recommend from what you learned: ADK Python by default, ADK Go when the team runs Go services, experimental ADK Java, Kotlin or TypeScript when the team runs on the JVM or Node.js, or another framework's first-party extension when they already have code in that framework or rule out ADK.
- Target now: record it under `## Deployment`. Leave CI/CD for later: when the user sets it up, call the Skill tool with `google-agents-cli-deploy`; its section 4 asks the runner, repository and visibility.

Drop features that don't serve the stated purpose.

## When you can't ask

Asking is the default. When you can't get an answer (a non-interactive run, a one-line "just build it", or a choice deferred with "you pick" or "whatever's standard"), choose and list the choice under `## Assumptions`, one line each, so the user can correct it: "Assumed the public icanhazdadjoke API; no auth." Cover at least data sources, auth, cadence and model. A deferred answer is an assumption, not a fact for the spec body.

Non-interactive runs still record the approaches you weighed, flag oversized scope and route each unshipped capability to its recipe, then commit to a design.

## Approaches

For a non-trivial agent, present 2-3 architectures with their trade-offs and end with one recommendation: "I recommend option B because ...". Typical axes:

- One agent with tools, or a coordinator with sub-agents.
- What code does and what the model decides. Steps that must run every time, in a set order, or give an exact answer (an ID match, a calculation, a policy check) go in code or a workflow step; the model handles judgment. On ADK: a graph `Workflow`.
- Which APIs or data sources, and how auth works. When the user or the repo names an MCP server for a source, use it rather than writing a new tool.
- A Google-hosted managed agent for open-ended work its server-side tools cover (web research, code in its sandbox, remote MCP), wrapped in your agent so your own tools and fixed steps stay with you. On ADK Python: a `ManagedAgent` sub-agent. It runs only at `global`, so not under a residency rule.
- Capabilities the scaffold doesn't ship (the trigger list in `SKILL.md`). On ADK Python, each comes from a recipe. List every match in the spec, even when it is deferred, and keep a stated need as a need rather than downgrading it to a plain tool call.
- Prototype first (recommended) or a deployment target now.

Once the stack is known, base each recommendation on that framework's own guidance and name the page in the spec. On ADK, call the Skill tool with `google-agents-cli-adk-code`: its step 5 says where adk.dev keeps the guidance for each choice.

## Scope

When the request spans 3 or more sub-agents, several integrations or distinct data domains, flag it before designing. Recommend the smallest end-to-end slice that proves the architecture (often one coordinator and one specialist) and put the rest under `## Future Phases`. This holds in non-interactive runs too.

## Write and review the spec

Write `.agents-cli-spec.md` in the current directory and name the path when you ask for approval.

Self-review before you show it:

1. Placeholders: fill in every "TBD", "TODO" or vague requirement.
2. Consistency: the architecture matches the tools and use cases, and each tool names its failure results.
3. Scope: 3 or more sub-agents or integrations have a first slice and a `## Future Phases` section.
4. Success criteria: each is a number, a threshold or a pass/fail eval case. These become the eval bar.
5. Ambiguity: a requirement that reads two ways gets one explicit reading.

Then ask: "Spec written to `.agents-cli-spec.md`. Please review it and tell me what to change before I scaffold." Apply changes, rerun the self-review, and scaffold only after the user approves.

## Spec template

```markdown
# Agent spec

## Overview
The agent's purpose and how it works.

## Language and framework
REQUIRED. ADK Python, ADK Go, experimental ADK Java, Kotlin or TypeScript, or a framework from a first-party extension: the user's answer in chat, or what an existing project already uses. A run that can't ask also lists its pick under Assumptions.

## Example use cases
Concrete inputs and the expected outputs, at least one asking about several items at once.

## Tools
Each tool with its purpose, API and auth, and what it returns on bad input, missing data, an unreachable source and a question with no relevant match.

## Constraints and safety rules
Specific rules, not generic statements, each with where it is enforced: code, a workflow step or the instruction.

## Success criteria
Measurable outcomes: the bar for the eval cases.

## Reference recipes
Each recipe that matches a capability, and what you expect to take from it.

## Assumptions
Choices made without the user's answer, one line each.
```

Optional sections: Edge cases, Architecture and sub-agents, Data sources and auth, Deployment (the target, when chosen now), Non-functional requirements, Future phases.
