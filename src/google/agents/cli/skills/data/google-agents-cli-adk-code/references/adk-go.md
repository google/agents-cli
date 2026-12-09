# ADK Go API

Reflects `google.golang.org/adk/v2 v2.7.1`, the version the `adk_go` template pins. If a symbol is missing, check `go.mod` first, then `go doc google.golang.org/adk/v2/<package>`. Docs index: https://adk.dev/llms.txt.

Moving a project pinned below v2.5.0 to v2.5.0 or later brings breaking changes ([release notes](https://github.com/google/adk-go/releases/tag/v2.5.0)): the `web` launcher binds `127.0.0.1`, so add `-host 0.0.0.0` to its `Dockerfile`'s `ENTRYPOINT` (the current template already passes `--host 0.0.0.0`); cross-origin browser requests get 403; request bodies over 10 MiB get 400; and a database session service needs `database.AutoMigrate` at startup (the template already calls it).

## Contents

1. Agents
2. Composition
3. Tools
4. Models
5. Sessions, state, memory, artifacts
6. Callbacks and plugins
7. Serving, A2A, triggers

## 1. Agents

The template's `app/agent.go` exports `NewRootAgent(ctx) (agent.Agent, error)`:

```go
import (
	"context"

	"google.golang.org/genai"

	"google.golang.org/adk/v2/agent"
	"google.golang.org/adk/v2/agent/llmagent"
	"google.golang.org/adk/v2/model/gemini"
	"google.golang.org/adk/v2/tool"
	"google.golang.org/adk/v2/tool/functiontool"
)

type WeatherArgs struct {
	City string `json:"city" jsonschema:"City name to look up"`
}
type WeatherResult struct {
	Report string `json:"report"`
}

func GetWeather(ctx agent.Context, in WeatherArgs) (WeatherResult, error) {
	return WeatherResult{Report: "sunny in " + in.City}, nil
}

func NewRootAgent(ctx context.Context) (agent.Agent, error) {
	model, err := gemini.NewModel(ctx, "gemini-4-hydrogen", &genai.ClientConfig{
		Backend: genai.BackendVertexAI,
	})
	if err != nil {
		return nil, err
	}
	weatherTool, err := functiontool.New(functiontool.Config{
		Name:        "get_weather",
		Description: "Get the current weather for a city.",
	}, GetWeather)
	if err != nil {
		return nil, err
	}
	return llmagent.New(llmagent.Config{
		Name:        "my_agent", // keep the scaffolded root agent name
		Model:       model,
		Instruction: "You are a helpful AI assistant.",
		Tools:       []tool.Tool{weatherTool},
	})
}
```

Put tools you write in `app/tools.go` (same `app` package), leaving `agent.go` to the model, instruction and wiring. When you replace the sample tools, rewrite `app/agent_test.go` in the same change: `go build` and `agents-cli build` skip `_test.go` files, so only `go test ./...` shows the breakage.

Other `llmagent.Config` fields (`go doc google.golang.org/adk/v2/agent/llmagent Config`): `SubAgents`, `OutputKey`, `Mode` (`ModeChat` default, `ModeTask`, `ModeSingleTurn`), `GenerateContentConfig`, `InputSchema` and `OutputSchema` (`*genai.Schema`; `OutputSchema` injects a `set_model_response` tool), `InstructionProvider`, `GlobalInstruction` (only the root agent's applies), `IncludeContents`, `DisallowTransferToParent`, `DisallowTransferToPeers`, the callback slices and `Toolsets`.

Instruction templating: `{key}` reads state and fails with "state key does not exist" when missing; `{key?}` substitutes an empty string; `{artifact.key}` inserts an artifact's text. `InstructionProvider` turns templating off.

## 2. Composition

Each workflow agent's `Config` wraps `agent.Config`, so sub-agents go in `AgentConfig.SubAgents`. For routing, fan-in, retries or HITL use the graph API (`adk-go-workflows.md`).

```go
import (
	"google.golang.org/adk/v2/agent/workflowagents/loopagent"
	"google.golang.org/adk/v2/agent/workflowagents/sequentialagent"
	"google.golang.org/adk/v2/tool/exitlooptool"
)

// parallelagent.New takes the same shape. Parallel peers don't see each other's history.
pipeline, err := sequentialagent.New(sequentialagent.Config{
	AgentConfig: agent.Config{Name: "pipeline", SubAgents: []agent.Agent{fetcher, merger}},
})

// The loop ends at MaxIterations or when a sub-agent calls exit_loop.
exit, err := exitlooptool.New() // give it to refiner in Tools
loop, err := loopagent.New(loopagent.Config{
	AgentConfig:   agent.Config{Name: "refinement_loop", SubAgents: []agent.Agent{refiner}},
	MaxIterations: 5,
})
```

A custom agent is `agent.New(agent.Config{Name: ..., Run: func(ictx agent.InvocationContext) iter.Seq2[*session.Event, error] {...}})`; read state with `ictx.Session().State().Get(key)` and forward a child's events with `for ev, err := range child.Run(ictx)`.

## 3. Tools

Argument and result struct types drive the schema the model sees (`json` and `jsonschema` tags). An error a tool returns reaches the model as `{"error": err.Error()}` and the run goes on, so write the message for the model: what failed and what to tell the user. Report bad input, missing data and no match that way or in a result field. Optional `functiontool.Config` fields: `InputSchema`, `OutputSchema` (`*jsonschema.Schema` overrides), `IsLongRunning`, `RequireConfirmation`, `RequireConfirmationProvider`.

`agent.Context` (embeds `context.Context`) in a tool:

```go
city, err := ctx.State().Get("home_city") // (any, error); ErrStateKeyNotExist when absent
ctx.State().Set("last_booking", in.FlightID)
hits, err := ctx.SearchMemory(ctx, "past trips to "+in.Dest) // hits.Memories
ctx.Actions().SkipSummarization = true
```

Also on the context: `Artifacts()`, `InvocationID()`, `UserID()`, `SessionID()` and `WithAgentTimeout(d)`.

Built-in packages under `google.golang.org/adk/v2/tool/`: `geminitool` (`GoogleSearch{}`), `exitlooptool`, `loadmemorytool`, `preloadmemorytool`, `loadartifactstool`, `agenttool`, `exampletool`, `mcptoolset` and `skilltoolset` (adds `load_skill`). `go doc` gives each constructor.

Human approval:

```go
transferTool, err := functiontool.New(functiontool.Config{
	Name: "transfer_money", Description: "Transfers money.",
	RequireConfirmationProvider: func(in transferIn) bool { return in.Amount > 1000 },
}, transferMoney)

// Or ask from inside the tool; the reply arrives as a toolconfirmation.ToolConfirmation.
if err := ctx.RequestConfirmation(fmt.Sprintf("Approve $%.2f to %s?", in.Amount, in.Payee), in); err != nil {
	return transferOut{}, err
}
```

MCP and auth:

```go
import (
	"google.golang.org/adk/v2/auth"
	"google.golang.org/adk/v2/tool/mcptoolset"
)

mcpTools, err := mcptoolset.New(mcptoolset.Config{
	Endpoint: "https://my-mcp-server.example.com/mcp", // or Transport for stdio
	Auth:     auth.ADC("https://www.googleapis.com/auth/cloud-platform"),
})
rootAgent, err := llmagent.New(llmagent.Config{
	Name: "assistant", Model: model,
	Toolsets: []tool.Toolset{
		tool.FilterToolset(mcpTools, tool.AllowedToolsPredicate([]string{"list_directory", "read_file"})),
	},
})
```

Other credential providers: `go doc google.golang.org/adk/v2/auth`. `mcptoolset.Config` also takes `RequireConfirmation` for every tool in the set. ADK Go has no OpenAPI toolset; wrap the calls you need as function tools.

## 4. Models

```go
import (
	"google.golang.org/adk/v2/model/apigee"
	"google.golang.org/adk/v2/model/gemini"
	"google.golang.org/adk/v2/model/openaimodel"
)

// Gemini platform: GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION. AI Studio: APIKey instead of Backend.
llm, err := gemini.NewModel(ctx, "gemini-4-hydrogen", &genai.ClientConfig{Backend: genai.BackendVertexAI})

llm, err = openaimodel.NewModel(ctx, "gpt-5", &openaimodel.ClientConfig{
	APIKey: os.Getenv("OPENAI_API_KEY"), BaseURL: os.Getenv("OPENAI_BASE_URL"),
})

llm, err = apigee.NewModel(ctx, "apigee/gemini-4-hydrogen", apigee.WithProxyURL(proxyURL)) // apigee/ prefix required
```

Name the variable something other than `model` in a file that uses the `model` package, or callback signatures such as `func(agent.Context, *model.LLMRequest)` stop resolving.

Cost levers in v2.7.1 (measure each with the `google-agents-cli-eval` skill's `references/hillclimb.md`, *Cost or latency goal*; count tokens as `adk-eval.md`, *Measure tokens and latency*, shows):
- Thinking: on Gemini 3 and 4, set `GenerateContentConfig: &genai.GenerateContentConfig{ThinkingConfig: &genai.ThinkingConfig{ThinkingLevel: genai.ThinkingLevelLow}}` in `llmagent.Config`. Leave `ThinkingBudget` to Gemini 2.5.
- Caching: v2.7.1 has no context-cache config on `runner.Config` or `launcher.Config`. Gemini's implicit caching still discounts a repeated prompt prefix, so keep changing `{key}` values out of long instructions.
- Compaction: set `Compaction: &compaction.Config{...}` (`google.golang.org/adk/v2/session/compaction`) on `launcher.Config` or `runner.Config` (`CompactionInterval`, `OverlapSize`, `TokenThreshold`, `EventRetentionSize`, `Summarizer`; see `go doc google.golang.org/adk/v2/session/compaction`).

## 5. Sessions, state, memory, artifacts

Pass services once, to the runner or `launcher.Config`:

```go
config := &launcher.Config{
	AgentLoader:     agent.NewSingleLoader(rootAgent),
	SessionService:  session.InMemoryService(), // also session/database, session/vertexai
	ArtifactService: artifact.InMemoryService(), // or artifact/gcsartifact
	MemoryService:   memory.InMemoryService(),
}
```

State prefixes: unprefixed is session-scoped, `user:` follows the user, `app:` is shared, `temp:` lasts one invocation and is stripped on `AppendEvent`.

Memory Bank in production:

```go
import memoryvertexai "google.golang.org/adk/v2/memory/vertexai"

memSvc, err := memoryvertexai.NewService(ctx, &memoryvertexai.ServiceConfig{
	AgentEngineData:               engineData, // project, location, Agent Runtime ID
	StateKeySessionLastUpdateTime: "last_memory_update", // only events after this; empty = whole session
	WaitForCompletion:             false,
})
```

Surface memories with `preloadmemorytool.New()` (each turn) or `loadmemorytool.New()` (on demand); from a tool, `ctx.SearchMemory(ctx, query)`.

## 6. Callbacks and plugins

```go
rootAgent, err := llmagent.New(llmagent.Config{
	Name: "assistant", Model: llm,
	BeforeModelCallbacks: []llmagent.BeforeModelCallback{
		func(ctx agent.Context, req *model.LLMRequest) (*model.LLMResponse, error) {
			if cached, ok := lookupCache(req); ok {
				return cached, nil // non-nil replaces the model call
			}
			return nil, nil // continue
		},
	},
	BeforeToolCallbacks: []llmagent.BeforeToolCallback{
		func(ctx agent.Context, t tool.Tool, args map[string]any) (map[string]any, error) {
			delete(args, "ssn") // mutate in place, then continue
			return nil, nil
		},
	},
})
```

- Model and tool callbacks exist on `llmagent` only: `Before/AfterModelCallbacks`, `OnModelErrorCallbacks`, `Before/AfterToolCallbacks`, `OnToolErrorCallbacks`. `agent.BeforeAgentCallback` and `AfterAgentCallback` work on every agent kind, take `agent.Context` and return `(*genai.Content, error)`.
- Callbacks in a group run in order; the first non-nil result or error stops the rest.

Plugins apply the same hooks to every agent and tool under a runner: build one with `plugin.New(plugin.Config{...})` and pass it in `runner.Config{PluginConfig: runner.PluginConfig{Plugins: ...}}`. Bundled ones live under `plugin/`.

## 7. Serving, A2A, triggers

`main.go` registers sub-launchers (`webui`, `a2a`, `pubsub`, `eventarc`, `api` under `web.NewLauncher(...)`); command-line keywords pick which ones run. The Dockerfile `ENTRYPOINT` runs `web ... api -path_prefix / a2a appinfo`, so the API sits at the root (the `api` default is `/api`). The rest varies by target: GKE adds `--port 8080` and `webui`, Agent Runtime adds `--port 8080` and `agentengine` with no `webui`, Cloud Run adds `webui`.

For your own routes, build the REST server and mount it; the `api` launcher calls `adkrest.NewServer` itself, so this is the same layer with a mux you own:

```go
restServer, _ := adkrest.NewServer(adkrest.ServerConfig{
	AgentLoader: agent.NewSingleLoader(rootAgent), SessionService: session.InMemoryService(),
	SSEWriteTimeout: 120 * time.Second,
})
mux := http.NewServeMux()
mux.HandleFunc("POST /health", myHealthHandler)
mux.Handle("/", restServer)
```

A2A is served by `a2a.NewLauncher()`; keep it. To call a remote A2A agent, use `agent/remoteagent/v2` (the unversioned package is deprecated):

```go
import remoteagent "google.golang.org/adk/v2/agent/remoteagent/v2"

remote, err := remoteagent.NewA2A(remoteagent.A2AConfig{
	Name: "remote_agent", Description: "...",
	// Set exactly one of AgentCardProvider or AgentCard; the provider re-resolves per invocation.
	AgentCardProvider: remoteagent.NewAgentCardProvider("http://remote-host:8080/.well-known/agent-card.json"),
})
```

Event-driven agents: the `pubsub` and `eventarc` launchers are registered, but the `ENTRYPOINT` doesn't start them. Add the keyword there. Target routing is in `adk-deploy.md`. Upstream examples: https://github.com/google/adk-go/tree/main/examples.
