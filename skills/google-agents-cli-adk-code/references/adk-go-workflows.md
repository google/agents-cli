# ADK Go graph Workflow API

Requires `google.golang.org/adk/v2 >= v2.0.0` (packages `workflow` and `agent/workflowagent`). Use it for conditional routing, fan-in, per-node retries or timeouts, or HITL pauses; a plain chain is simpler with `sequentialagent` (`adk-go.md`). Docs: https://pkg.go.dev/google.golang.org/adk/v2/workflow. Examples: https://github.com/google/adk-go/tree/main/examples/workflow (`basic`, `routing/string`, `hitl_simple`, `hitl_rerun`, `dynamic/basic`, `complex`).

## Contents

1. A workflow
2. Node kinds
3. Edges and routing
4. Data, retries, validation
5. Human in the loop

## 1. A workflow

```go
import (
	"strings"

	"google.golang.org/adk/v2/agent"
	"google.golang.org/adk/v2/agent/workflowagent"
	"google.golang.org/adk/v2/workflow"
)

upper := workflow.NewFunctionNode("upper",
	func(_ agent.Context, in string) (string, error) { return strings.ToUpper(in), nil },
	workflow.NodeConfig{RetryConfig: workflow.DefaultRetryConfig()})

rootAgent, err := workflowagent.New(workflowagent.Config{
	Name:  "upper_workflow",
	Edges: workflow.Chain(workflow.Start, upper, suffix), // suffix: another node
})
```

The first node receives the user's message. `workflowagent.New` returns a plain `agent.Agent`.

## 2. Node kinds

Every constructor takes a `NodeConfig`.

- `NewFunctionNode(name, fn, cfg)`: a typed transform. The return value becomes `Event.Output` and the successor's typed input.
- `NewEmittingFunctionNode(name, fn(ctx, in, emit), cfg)`: emits events (progress text, state deltas, routes, HITL prompts) before returning. A returned `*session.Event` is yielded as is, a `*genai.Content` becomes `event.Content`, anything else becomes `event.Output`. Returning `nil` suppresses the terminal event, for when an emitted event already carries the output.
- `NewAgentNode(agent, cfg)`: wraps an agent. `NewAgentNodeTyped[In, Out]` validates input and reply against your structs. An `LlmAgent` with unset `Mode` runs single-turn here. Also list the agent in `workflowagent.Config.SubAgents` so event authors resolve.
- `NewToolNode(tool, cfg)` or `NewNamedToolNode(name, tool, cfg)`: a tool call as a step.
- `NewWorkflowNode(name, edges)`: a nested workflow.
- `NewJoinNode(name)`: fires once, after every declared predecessor completes, with a `map[string]any` keyed by predecessor name (`nil` for one with no output).
- `NewParallelWorker(name, node, limit, cfg)`: maps one node over a slice and outputs a positionally ordered `[]any`. The first non-retryable error cancels the rest; put retries on the worker, not the wrapped node.
- `NewDynamicNode[In, Out]`: decides fan-out at run time with `workflow.RunNode[Out](ctx, node, input)`. `WithMaxConcurrency(n)` caps graph-scheduled nodes, not `RunNode` children.

## 3. Edges and routing

An edge without `Route` always fires. A routed edge fires when the source tagged its event with a matching value in `Event.Routes []string`; routes compare as strings, so `IntRoute(2)` matches `"2"`.

```go
func classifyAndRoute(ctx agent.Context, msg string, emit func(*session.Event) error) (any, error) {
	ev := session.NewEvent(ctx, ctx.InvocationID())
	ev.Routes = []string{classify(msg)} // a second routing event -> ErrMultipleRoutingEvents
	ev.Output = msg                     // a second output -> ErrMultipleOutputs
	if err := emit(ev); err != nil {
		return nil, err
	}
	return nil, nil
}
triage := workflow.NewEmittingFunctionNode("triage", classifyAndRoute, workflow.NodeConfig{})

edges := []workflow.Edge{
	{From: workflow.Start, To: triage},
	{From: triage, To: audit},                                         // always fires
	{From: triage, To: answer, Route: workflow.StringRoute("question")},
	{From: triage, To: urgent, Route: workflow.MultiRoute[string]{"p0", "p1"}},
	{From: triage, To: archive, Route: workflow.BoolRoute(false)},
	{From: triage, To: fallback, Route: workflow.Default},             // no concrete route matched
}
```

Dispatch rules:
- `Default` fires when no concrete route matched; an unconditional edge doesn't count as a match. Above, a run tagged "other" fires both `audit` and `fallback`, and if both end the graph with output the run fails with `ErrMultipleTerminalOutputs`. Converge them on a `JoinNode`.
- If every outgoing edge is routed, none matches and there is no `Default`, the graph stops there silently.
- Two edges to the same target in one activation are deduplicated. Any type with `Matches(*session.Event) bool` works as a route.

`workflow.NewEdgeBuilder()` offers `Add`, `AddRoute`, `AddRoutes(src, map[string]workflow.Node{...})`, `AddFanOut(src, targets...)` and `AddFanIn(target, preds...)`, target first, then `Build()`. `workflow.Chain(a, b, c)` returns nil for fewer than two nodes. `workflow.Concat(...)` flattens `Edge` values and `[]Edge` slices and silently drops anything else.

## 4. Data, retries, validation

- Never route conditionally into a `JoinNode`: a skipped predecessor never completes, so the graph hangs.
- Edge values are `any`; the engine type-asserts to the node's input type and falls back to a JSON round trip. Inputs, outputs and interrupt payloads must be JSON-encodable to survive pause and resume, so store binary data as an artifact and pass its URI. State travels in `ev.Actions.StateDelta`.
- `workflow.DefaultRetryConfig()` gives 5 attempts with backoff and never retries `ErrInputValidation`; set `MaxAttempts` and `ShouldRetry func(error) bool` on it. `NodeConfig` also takes `Timeout` per activation.
- Building the workflow rejects a malformed graph, such as duplicate `(From, To)` pairs whatever the route (use `MultiRoute`), a cycle with no routed edge, or two unconditional edges into a non-join node.

## 5. Human in the loop

`NodeConfig.RerunOnResume` picks the mode. Runnable versions: `examples/workflow/hitl_simple` and `hitl_rerun`.

Handoff (`nil` or `&false`): emit `workflow.NewRequestInputEvent(ctx, session.RequestInput{InterruptID: ..., Message: ...})` and return `nil, workflow.ErrNodeInterrupted`. The reply becomes the successors' input and the asker doesn't rerun.

Re-entry (`&true`): the asker reruns, and `ResumeOrRequestInput` asks on the first pass and returns the reply on the second.

```go
rerun := true
greet := workflow.NewEmittingFunctionNode[any, any]("greet",
	func(nc agent.Context, _ any, emit func(*session.Event) error) (any, error) {
		reply, err := workflow.ResumeOrRequestInput(nc, emit, session.RequestInput{
			InterruptID: "ask_name-" + nc.InvocationID(), // stable across this run's re-entry
			Message:     "What's your name?",
		})
		if err != nil {
			return nil, err
		}
		name, _ := reply.(string)
		return fmt.Sprintf("Hello, %s!", name), nil
	}, workflow.NodeConfig{RerunOnResume: &rerun})
```

- `workflowagent` resumes automatically: it finds `adk_request_input` function responses, rebuilds run state from session history and calls `Workflow.Resume`. Run state lives in session state, so one agent instance serves many sessions.
- A resume consumes the request; a duplicate response returns `workflow.ErrNothingToResume`.
- On handoff, successors reachable only through a concrete route don't fire; only unconditional and `Default` edges do.
