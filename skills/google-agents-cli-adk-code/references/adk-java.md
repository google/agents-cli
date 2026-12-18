# ADK Java API reference

> Reflects `com.google.adk:google-adk` 1.14.0, the version the experimental `adk_java` template
> pins in `build.gradle.kts`. If a symbol here is missing, check `adkVersion` there first.

## Project layout

```text
my-agent/
├── src/main/java/com/example/myagent/   // package: com.example.<project name, lowercase letters and digits only>
│   ├── Agent.java           // MODEL, APP_NAME, ROOT_AGENT, tools, agentLoader() bean
│   ├── Main.java            // Spring Boot entrypoint; keep
│   ├── A2AController.java   // A2A agent card and endpoint; keep
│   └── AppInfoController.java // GET /apps/{appName}/app-info for eval; keep
├── src/main/resources/application.properties
├── src/test/java/com/example/myagent/
│   ├── unit/AgentTest.java              // tests the sample getWeather tool
│   └── e2e/integration/ServerE2ETest.java
├── build.gradle.kts / settings.gradle.kts
├── gradlew / gradlew.bat / gradle/wrapper/   // Gradle wrapper; keep
├── Dockerfile / Makefile / .env
└── .agents-cli/manifest.yaml
```

Edit `Agent.java`. Keep `APP_NAME` and the `agentLoader()` bean: they serve `ROOT_AGENT` under the
app name agents-cli calls (`create_params.app_name` in the manifest). `unit/AgentTest.java` calls
`getWeather`, so rewrite it when you replace the sample tool; `./gradlew installDist` doesn't compile
tests, but `./gradlew testClasses` and `./gradlew test` do.

## Tools

A tool is a `public static` method wrapped with `FunctionTool.create(Agent.class, "<method>")`. The
tool name the model sees is the method name. Describe the tool method with `@Schema(description = ...)`
(Java discards Javadoc at compile time), and name and describe every parameter with `@Schema`.
Return a `Map`, and return an error entry instead of throwing so the model can explain the problem.

```java
// Agent.java imports
import com.google.adk.agents.LlmAgent;
import com.google.adk.tools.Annotations.Schema;
import com.google.adk.tools.FunctionTool;
import java.util.Map;

// Inside `public class Agent`: replaces ROOT_AGENT and getWeather.
// Keep MODEL, APP_NAME and agentLoader() as they are.
public static final LlmAgent ROOT_AGENT =
    LlmAgent.builder()
        .name("bill_splitter") // generated from the project name; keep it
        .model(MODEL)
        .description("Splits a restaurant bill between people, including tip.")
        .instruction(
            "Extract the total, number of people and tip percent, then call the splitBill "
                + "tool. Never do the math yourself.")
        .tools(FunctionTool.create(Agent.class, "splitBill"))
        .build();

/** Splits a bill between people, adding a tip. */
@Schema(description = "Splits a restaurant bill between people, including tip.")
public static Map<String, Object> splitBill(
    @Schema(name = "total", description = "Bill total before tip") double total,
    @Schema(name = "people", description = "Number of people sharing the bill") int people,
    @Schema(name = "tipPercent", description = "Tip percentage, e.g. 18 for 18%")
        double tipPercent) {
  if (people <= 0 || total < 0 || tipPercent < 0) {
    return Map.of(
        "status", "error", "message", "people must be positive and amounts non-negative");
  }
  // Work in cents: dollar amounts as floating point don't add up.
  long totalCents = Math.round(total * (100 + tipPercent));
  return Map.of(
      "status", "success",
      "grand_total", totalCents / 100.0,
      "per_person", (totalCents / people) / 100.0,
      "people_paying_one_cent_more", totalCents % people);
}
```

## Multi-agent pipeline

`SequentialAgent` runs its sub-agents in order. Each `outputKey` saves that agent's reply to session
state, and a `{key}` placeholder in a later instruction reads it. `ParallelAgent.builder()` and
`LoopAgent.builder().maxIterations(n)` take the same `subAgents(...)`. Declare `ROOT_AGENT` as
`BaseAgent` when it isn't an `LlmAgent`, and define the sub-agents above it.

```java
import com.google.adk.agents.BaseAgent;
import com.google.adk.agents.LlmAgent;
import com.google.adk.agents.SequentialAgent;

private static final LlmAgent SUMMARIZER =
    LlmAgent.builder()
        .name("summarizer")
        .model(MODEL)
        .instruction(
            "Summarize the meeting transcript the user sent: topics, decisions, open questions.")
        .outputKey("summary")
        .build();

private static final LlmAgent ACTION_ITEMS =
    LlmAgent.builder()
        .name("action_items")
        .model(MODEL)
        .instruction("List the action items as 'Owner: task' from this summary:\n{summary}")
        .outputKey("action_items")
        .build();

public static final BaseAgent ROOT_AGENT =
    SequentialAgent.builder()
        .name("meeting_notes")
        .description("Summarizes a meeting transcript, then extracts the action items.")
        .subAgents(SUMMARIZER, ACTION_ITEMS)
        .build();
```

Callbacks are `LlmAgent.builder()` methods: `beforeAgentCallbackSync`, `beforeModelCallbackSync`,
`beforeToolCallbackSync` and their `after*` counterparts. A non-empty `Optional` return replaces the
step it wraps.

## Run and test

Needs a JDK 17 or later. The project ships the Gradle wrapper (`./gradlew`), which downloads the
Gradle version the project pins; don't use a `gradle` from `PATH`.

```bash
./gradlew testClasses                     # resolve dependencies
./gradlew installDist                     # compile
agents-cli run "Split 120 dollars between 4 people with an 18% tip"
./gradlew spotlessCheck                   # spotless (google-java-format; spotlessApply formats)
./gradlew test                            # unit + e2e tests; export .env first or run make test
```

## SDK gaps

No Memory Bank, no SQL session service and no tool authentication. The graph `Workflow` API is in
the SDK, but a `Workflow` is not a `BaseAgent`, so the template cannot serve one as `ROOT_AGENT`:
build pipelines from `SequentialAgent`, `ParallelAgent` and `LoopAgent`.

## Upstream examples

Before you implement a capability, read the example that shows it.
[google/adk-java](https://github.com/google/adk-java) keeps them in
[`examples/`](https://github.com/google/adk-java/tree/v1.14.0/examples), one Maven module each:

| Example | Shows |
|---|---|
| `helloworld` | Function tools that read and write session state |
| `contextcaching` | Gemini context caching. It is set on an `App`: replace the `agentLoader()` bean with an `AppLoader` bean and build the A2A executor in `A2AController` with `.app(...)` |
| `mcpfilesystem` | An MCP server as a toolset |
| `a2a_basic` | Calling a remote agent over A2A |

```bash
git clone --filter=blob:none --depth 1 --sparse --branch v1.14.0 \
  https://github.com/google/adk-java /tmp/adk-java
git -C /tmp/adk-java sparse-checkout set examples
```

Clone the tag of your `adkVersion` in `build.gradle.kts`: `main` uses newer APIs. Copy the agent
and tool code, not the Maven build or the `*Run` class. If no example fits, the recipes in
`references/recipes.md` are Python: study one for design and port the code by hand.

## Read more

- `curl https://adk.dev/llms.txt`: the docs index, covering every ADK language.
- [google/adk-java](https://github.com/google/adk-java): the SDK source.
- Exact signatures: run `javap` on the jar Gradle downloaded, for example
  `javap -cp ~/.gradle/caches/modules-2/files-2.1/com.google.adk/google-adk/1.14.0/*/google-adk-1.14.0.jar 'com.google.adk.agents.LlmAgent$Builder'`.
