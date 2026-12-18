# ADK Kotlin API reference

> Reflects `com.google.adk:google-adk-kotlin-core` 1.4.0, the version the experimental `adk_kotlin`
> template pins in `build.gradle.kts`. If a symbol here is missing, check `adkVersion` there first.

## Project layout

```text
my-agent/
├── src/main/kotlin/com/example/myagent/   // package: com.example.<project name, lowercase letters and digits only>
│   ├── Agent.kt             // MODEL, gemini(), class Tools (@Tool methods), object Agent { rootAgent }
│   ├── A2aServer.kt         // A2A agent card and endpoint; keep
│   └── Main.kt              // APP_NAME, the ADK API and A2A server; keep
├── src/test/kotlin/com/example/myagent/AgentTest.kt   // tests the sample tools
├── build.gradle.kts         // KSP processor that generates Tools().generatedTools()
├── settings.gradle.kts
├── gradlew / gradlew.bat / gradle/wrapper/   // Gradle wrapper; keep
├── Dockerfile / Makefile / .env
└── .agents-cli/manifest.yaml
```

Edit `Agent.kt`. `Main.kt` serves `Agent.rootAgent` under `APP_NAME`, which must stay equal to
`create_params.app_name` in the manifest. `AgentTest.kt` calls the sample tools, so rewrite it when
you replace them; `./gradlew installDist` doesn't compile tests, but `./gradlew testClasses` and `./gradlew test` do.
The agent reads `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_LOCATION` in code, and Gradle doesn't load
`.env`, so export them before `./gradlew test` or `make test` does it for you.

## Tools

Tools are methods of `class Tools` annotated with `@Tool(name = ...)`, parameters annotated with
`@Param("<description>")`. The KDoc becomes the tool description. KSP generates
`Tools().generatedTools()` at build time, which the template passes as `tools`. **Return an error
entry instead of throwing:** an exception ends the whole turn with `Agent run failed`, and the model
never sees it.

```kotlin
import com.google.adk.kt.annotations.Param
import com.google.adk.kt.annotations.Tool

/** Bill tools; KSP generates `generatedTools()` from the @Tool methods. */
class Tools {
    /** Split a restaurant bill between people, including tip. */
    @Tool(name = "split_bill")
    fun splitBill(
        @Param("Bill total before tip") total: Double,
        @Param("Number of people sharing the bill") people: Int,
        @Param("Tip percentage, e.g. 18 for 18%") tipPercent: Double,
    ): Map<String, Any> {
        if (people <= 0 || total < 0 || tipPercent < 0) {
            return mapOf("error" to "people must be positive and amounts non-negative")
        }
        // Work in cents: dollar amounts as floating point don't add up.
        val totalCents = Math.round(total * (100 + tipPercent))
        return mapOf(
            "grand_total" to totalCents / 100.0,
            "per_person" to (totalCents / people) / 100.0,
            "people_paying_one_cent_more" to totalCents % people,
        )
    }
}
```

Keep `object Agent` as generated (`tools = Tools().generatedTools()`), and name the tool in the
instruction by its `@Tool` name: `"... then call the split_bill tool."` An agent with no tools drops
`tools`, `class Tools` and the sample tests in `AgentTest.kt`.

## Multi-agent pipeline

`SequentialAgent` runs its sub-agents in order. Each `outputKey` saves that agent's reply to session
state, and a `{key}` placeholder in a later instruction reads it. `ParallelAgent` and `LoopAgent`
live in the same package. **Placeholders are strict:** if the key is missing, the run fails with
`Context variable not found`. Set `disallowTransferToParent` and `disallowTransferToPeers` on
pipeline steps, or a step can transfer away on an unexpected input and never write its key.

Keep the generated `MODEL` and `gemini()` in `Agent.kt`, with their imports: `gemini()` picks the
Gemini API key or the Gemini platform from the environment. Replace only `object Agent`:

```kotlin
import com.google.adk.kt.agents.SequentialAgent

object Agent {
    private val summarizer =
        LlmAgent(
            name = "summarizer",
            model = gemini(),
            instruction = Instruction("Summarize the meeting transcript the user sent: topics, decisions, open questions."),
            outputKey = "summary",
            disallowTransferToParent = true,
            disallowTransferToPeers = true,
        )

    private val actionItems =
        LlmAgent(
            name = "action_items",
            model = gemini(),
            instruction = Instruction("List the action items as 'Owner: task' from this summary:\n{summary}"),
            outputKey = "action_items",
            disallowTransferToParent = true,
            disallowTransferToPeers = true,
        )

    @JvmField
    val rootAgent =
        SequentialAgent(
            name = "meeting_notes", // generated from the project name; keep it
            description = "Summarizes a meeting transcript, then extracts the action items.",
            subAgents = listOf(summarizer, actionItems),
        )
}
```

## Run and test

Needs a JDK 17 or later. The project ships the Gradle wrapper (`./gradlew`), which downloads the
Gradle version the project pins; don't use a `gradle` from `PATH`.

```bash
./gradlew testClasses                     # resolve dependencies
./gradlew installDist                     # compile, including KSP
agents-cli run "Split 120 dollars between 4 people with an 18% tip"
./gradlew ktlintCheck                     # ktlint (ktlintFormat formats)
./gradlew test                            # unit tests
```

## SDK gaps

No A2A server in the SDK (the template's `A2aServer.kt` serves the card and non-streaming A2A calls;
no streaming), no code executors, no SQL session service and no YAML agent config.

## Upstream examples

Before you implement a capability, read the example that shows it.
[google/adk-kotlin](https://github.com/google/adk-kotlin) keeps them in
[`examples/src/main/kotlin/com/google/adk/kt/examples/`](https://github.com/google/adk-kotlin/tree/v1.4.0/examples/src/main/kotlin/com/google/adk/kt/examples),
one directory per topic:

| Directory | Shows |
|---|---|
| `tools`, `mcp` | Function tools, an agent as a tool, Google Search, MCP tools |
| `hitl`, `longrunning` | Tool confirmation, asking the user for input, long-running tools |
| `structural`, `transfer` | Sequential, parallel and loop agents, agent transfer |
| `workflow` | Graph workflows. The template serves an agent as root: a workflow root needs changes in `Main.kt` and `A2aServer.kt` |
| `callbacks`, `skills`, `environment` | Callbacks, agent skills, shell and file tools |
| `sessions`, `memory`, `artifacts` | `VertexAiSessionService`, Memory Bank and RAG memory, saving artifacts |
| `caching`, `compaction` | Context caching, context compaction |
| `a2a`, `plugins`, `anthropic`, `chatcompletions`, `springai`, `litertlm` | Remote A2A agents, BigQuery analytics, other models. Each needs another `google-adk-kotlin-*` module in `build.gradle.kts` |

```bash
git clone --filter=blob:none --depth 1 --sparse --branch v1.4.0 \
  https://github.com/google/adk-kotlin /tmp/adk-kotlin
git -C /tmp/adk-kotlin sparse-checkout set examples/src/main/kotlin/com/google/adk/kt/examples
```

Clone the tag of your `adkVersion` in `build.gradle.kts`: `main` uses newer APIs. Copy the agent
and tool code, add any dependency it imports, and keep the template's `gemini()` for the model. If
no example fits, the recipes in `references/recipes.md` are Python: study one for design and port
the code by hand.

## Read more

- `curl https://adk.dev/llms.txt`: the docs index, covering every ADK language.
- [google/adk-kotlin](https://github.com/google/adk-kotlin): the SDK source, the most reliable
  reference for this young SDK.
- Exact signatures: run `javap` on the jar Gradle downloaded, for example
  `javap -cp ~/.gradle/caches/modules-2/files-2.1/com.google.adk/google-adk-kotlin-core-jvm/1.4.0/*/google-adk-kotlin-core-jvm-1.4.0.jar com.google.adk.kt.agents.LlmAgent`.
