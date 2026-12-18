# ADK TypeScript API reference

> Reflects `@google/adk` 2.3.x, the range the experimental `adk_ts` template pins in `package.json`.
> If a symbol here is missing, check the installed version in `package-lock.json` first.

## Project layout

```text
my-agent/
├── app/
│   ├── agent.ts             // MODEL, tools, export const rootAgent
│   ├── server.ts            // ADK API, A2A and /app-info server; keep
│   └── load-env.ts          // loads .env before agent.ts runs; keep
├── tests/
│   ├── unit/                // vitest unit tests
│   ├── integration/         // agent.test.ts and server_e2e.test.ts call Gemini
│   └── load_test/           // only with a deployment target
├── dist/                    // tsc output that the server loads; generated
├── package.json             // build, test, lint scripts
├── tsconfig.json / eslint.config.mjs / .prettierrc / vitest.config.ts
├── Dockerfile / Makefile / .env
└── .agents-cli/manifest.yaml
```

Edit `app/agent.ts` and keep the `rootAgent` export: the server loads it from the compiled
`dist/`. The integration tests send the sample weather question to the live model; replace them
when you change what the agent does.

## Tools

`FunctionTool` takes a `name`, a `description`, a zod `parameters` schema and an `execute` function.
The model sees `name`, so refer to the tool by that name in the instruction. Return an error object
instead of throwing so the model can explain the problem.

```ts
import { FunctionTool, LlmAgent } from '@google/adk';
import { z } from 'zod';

const MODEL = 'gemini-4-hydrogen';

const splitBill = new FunctionTool({
  name: 'split_bill',
  description: 'Splits a restaurant bill between people, including tip.',
  parameters: z.object({
    total: z.number().describe('Bill total before tip.'),
    people: z.number().int().describe('Number of people sharing the bill.'),
    tipPercent: z.number().describe('Tip percentage, e.g. 18 for 18%.'),
  }),
  execute: ({ total, people, tipPercent }) => {
    if (people < 1 || total < 0 || tipPercent < 0) {
      return { status: 'error', message: 'people must be at least 1 and amounts non-negative.' };
    }
    // Work in cents: dollar amounts as floating point don't add up.
    const totalCents = Math.round(total * (100 + tipPercent));
    return {
      status: 'success',
      grandTotal: totalCents / 100,
      perPerson: Math.floor(totalCents / people) / 100,
      peoplePayingOneCentMore: totalCents % people,
    };
  },
});

export const rootAgent = new LlmAgent({
  name: 'bill_splitter', // generated from the project name; keep it
  model: MODEL,
  description: 'Splits a restaurant bill between people, including tip.',
  instruction: `Extract the total, number of people and tip percent, then call the 'split_bill' tool.
Never do the math yourself.`,
  tools: [splitBill],
});
```

`execute` also receives the tool context as its second argument.

## Multi-agent pipeline

`SequentialAgent` runs its sub-agents in order. Each `outputKey` saves that agent's reply to session
state, and a `{key}` placeholder in a later instruction reads it. `ParallelAgent` and `LoopAgent`
take the same `subAgents`. All three log a deprecation warning in favor of the experimental
`Workflow`; they still work, so use them when the user asks for a sequential, parallel or loop
agent. A `Workflow` can't yet be an `LlmAgent` sub-agent.

```ts
import { LlmAgent, SequentialAgent } from '@google/adk';

const MODEL = 'gemini-4-hydrogen';

const summarizer = new LlmAgent({
  name: 'summarizer',
  model: MODEL,
  instruction: 'Summarize the meeting transcript the user sent: topics, decisions, open questions.',
  outputKey: 'summary',
});

const actionItems = new LlmAgent({
  name: 'action_items',
  model: MODEL,
  instruction: `List the action items as 'Owner: task' from this summary:
{summary}`,
  outputKey: 'action_items',
});

export const rootAgent = new SequentialAgent({
  name: 'meeting_notes', // generated from the project name; keep it
  description: 'Summarizes a meeting transcript, then extracts the action items.',
  subAgents: [summarizer, actionItems],
});
```

Callbacks are `LlmAgent` options: `beforeModelCallback`, `beforeToolCallback`, their `after*`
counterparts, and `beforeAgentCallback` / `afterAgentCallback` on every agent. A callback that
returns a value replaces the step it wraps; `undefined` lets it run:

```ts
beforeToolCallback: ({ tool, args }) =>
  tool.name === 'split_bill' && Number(args.people) > 20
    ? { status: 'error', message: 'At most 20 people.' }
    : undefined,
```

## Run and test

Needs Node.js and npm; the Dockerfile builds on Node.js 22.

```bash
npm install                               # install dependencies
npm run build                             # tsc into dist/
agents-cli run "Split 120 dollars between 4 people with an 18% tip"
npm run lint                              # eslint (also npm run format:check, npm run typecheck)
npm test                                  # tsc, then vitest; integration tests call Gemini
```

## SDK gaps

`Workflow`, skills and the OpenAPI toolset are experimental. No context caching and no rewind.

## Upstream examples

Before you implement a capability, read the sample that shows it.
[google/adk-js](https://github.com/google/adk-js) keeps them in
[`samples/`](https://github.com/google/adk-js/tree/main-v2.3.0/samples), one directory per topic.
Every `agent.ts` exports `rootAgent`:

| Directory | Shows |
|---|---|
| `agents` | `LlmAgent`, sequential, parallel and loop agents, a custom `BaseAgent`, remote agents |
| `tools` | Function tools, plus `mcp_tool` (add `@modelcontextprotocol/sdk` to `package.json`), `openapi_tool`, `google_api_tool`, `apihub_tool`, `application_integration_tool` and `retrieval` |
| `workflows` | Graph workflows: routes, fan-out and join, human input, nested and dynamic graphs. With a workflow as `rootAgent`, `/app-info` answers 400 and the template's app-info test fails |
| `auth`, `code_execution`, `planners` | Tool authentication, code executors, planners |
| `sessions`, `memory`, `artifacts`, `events` | Session state, memory services, artifact services, events |
| `models`, `flows`, `runners`, `telemetry` | Custom models, request processors, runners, OpenTelemetry |

```bash
git clone --filter=blob:none --depth 1 --sparse --branch main-v2.3.0 \
  https://github.com/google/adk-js /tmp/adk-js
git -C /tmp/adk-js sparse-checkout set samples
```

Clone the tag `main-v<version>` of `@google/adk` in `package-lock.json`: `main` uses newer APIs. If
no sample fits, the recipes in `references/recipes.md` are Python: study one for design and port
the code by hand.

## Read more

- `curl https://adk.dev/llms.txt`: the docs index, covering every ADK language.
- [google/adk-js](https://github.com/google/adk-js): the SDK source.
- Exact signatures: the typings in `node_modules/@google/adk/dist/types/`, for example
  `agents/llm_agent.d.ts` and `tools/function_tool.d.ts`.
