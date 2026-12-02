// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     https://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package {{cookiecutter.java_package}}

import com.google.adk.kt.agents.BaseAgent
import com.google.adk.kt.agents.LlmAgent
import com.google.adk.kt.agents.LoopAgent
import com.google.adk.kt.agents.ParallelAgent
import com.google.adk.kt.agents.SequentialAgent
import com.google.adk.kt.events.Event
import com.google.adk.kt.models.LlmRequest
import com.google.adk.kt.models.LlmResponse
import com.google.adk.kt.models.Model
import com.google.adk.kt.sessions.InMemorySessionService
import com.google.adk.kt.tools.ExitLoopTool
import com.google.adk.kt.types.Content
import com.google.adk.kt.types.Part
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.emptyFlow
import kotlin.test.Test
import kotlin.test.assertEquals

class A2aServerTest {
    @Test
    fun agentCardAdvertisesTheJsonRpcEndpoint() {
        // A workflow agent needs no model, so building the card needs no credentials.
        val agent = SequentialAgent(name = "card_agent", description = "Answers questions.")
        val card = A2aServer("app", agent, InMemorySessionService(), "http://localhost:8080").agentCard
        assertEquals("card_agent", card.name())
        assertEquals("Answers questions.", card.description())
        assertEquals(
            "http://localhost:8080/a2a/remote/v1/message:send",
            card.supportedInterfaces().single().url(),
        )
    }

    @Test
    fun agentCardOfSequentialAgentListsItsAndItsSubAgentsSkills() {
        val agent =
            SequentialAgent(
                name = "pipeline",
                description = "Runs two steps.",
                subAgents =
                    listOf(
                        LlmAgent(name = "summarizer", model = NoModel, description = "Summarizes.", tools = listOf(ExitLoopTool())),
                        LlmAgent(name = "action_items", model = NoModel, description = "Lists action items."),
                    ),
            )
        val skills = cardOf(agent).skills()
        assertEquals(
            listOf(
                Triple("pipeline", "workflow", listOf("sequential_workflow")),
                Triple("pipeline-sub-agents", "sub-agents", listOf("sequential_workflow", "orchestration")),
                Triple("summarizer_summarizer", "summarizer: model", listOf("sub_agent:summarizer", "llm")),
                Triple("summarizer_summarizer-exit_loop", "summarizer: exit_loop", listOf("sub_agent:summarizer", "llm", "tools")),
                Triple("action_items_action_items", "action_items: model", listOf("sub_agent:action_items", "llm")),
            ),
            skills.map { Triple(it.id(), it.name(), it.tags()) },
        )
        assertEquals("Orchestrates: summarizer: Summarizes.; action_items: Lists action items.", skills[1].description())
        assertEquals("Summarizes.", skills[2].description())
    }

    @Test
    fun agentCardOfToollessLlmAgentHasAModelSkill() {
        val skills = cardOf(LlmAgent(name = "solo", model = NoModel)).skills()
        assertEquals(listOf("solo"), skills.map { it.id() })
        assertEquals("An ADK agent", skills.single().description())
    }

    @Test
    fun agentCardTagsEachWorkflowType() {
        val agents: List<BaseAgent> = listOf(ParallelAgent(name = "p"), LoopAgent(name = "l"))
        assertEquals(
            listOf("parallel_workflow", "loop_workflow"),
            agents.map { workflowTag(it) },
        )
    }

    @Test
    fun finalReplySeparatesEventsWithABlankLine() {
        val events =
            listOf(
                event("First reply."),
                event("Draft", partial = true),
                event("Hidden thought", thought = true),
                event("Second ", "reply."),
            )
        assertEquals("First reply.\n\nSecond reply.", finalReply(events.asSequence()))
    }

    @Test
    fun finalReplyOfOneEventIsItsText() {
        assertEquals("Only reply.", finalReply(sequenceOf(event("Only reply."))))
    }

    private fun workflowTag(agent: BaseAgent): String {
        val skill = cardOf(agent).skills().single()
        return skill.tags().single()
    }

    private fun cardOf(agent: BaseAgent) = A2aServer("app", agent, InMemorySessionService(), "http://localhost:8080").agentCard

    private fun event(
        vararg texts: String,
        partial: Boolean = false,
        thought: Boolean? = null,
    ) = Event(
        author = "agent",
        content = Content("model", texts.map { Part(text = it, thought = thought) }),
        partial = partial,
    )

    /** Building an agent needs a model, but these tests never call it. */
    private object NoModel : Model {
        override val name = "no-model"

        override fun generateContent(
            request: LlmRequest,
            stream: Boolean,
        ): Flow<LlmResponse> = emptyFlow()
    }
}
