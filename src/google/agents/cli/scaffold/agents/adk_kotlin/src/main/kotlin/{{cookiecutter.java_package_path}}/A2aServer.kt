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
import com.google.adk.kt.runners.InMemoryRunner
import com.google.adk.kt.sessions.SessionKey
import com.google.adk.kt.sessions.SessionService
import com.google.adk.kt.types.Content
import com.google.adk.kt.types.Part
import com.google.gson.JsonParser
import io.ktor.http.ContentType
import io.ktor.server.application.Application
import io.ktor.server.request.receiveText
import io.ktor.server.response.respondText
import io.ktor.server.routing.get
import io.ktor.server.routing.post
import io.ktor.server.routing.routing
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import org.a2aproject.sdk.common.A2AHeaders
import org.a2aproject.sdk.compat03.conversion.Convert_v0_3_To10RequestHandler
import org.a2aproject.sdk.compat03.json.JsonUtil_v0_3
import org.a2aproject.sdk.compat03.spec.AgentCapabilities_v0_3
import org.a2aproject.sdk.compat03.spec.AgentCard_v0_3
import org.a2aproject.sdk.compat03.spec.GetTaskRequest_v0_3
import org.a2aproject.sdk.compat03.spec.InternalError_v0_3
import org.a2aproject.sdk.compat03.spec.JSONRPCErrorResponse_v0_3
import org.a2aproject.sdk.compat03.spec.SendMessageRequest_v0_3
import org.a2aproject.sdk.compat03.transport.jsonrpc.handler.JSONRPCHandler_v0_3
import org.a2aproject.sdk.grpc.utils.JSONRPCUtils
import org.a2aproject.sdk.grpc.utils.ProtoUtils
import org.a2aproject.sdk.jsonrpc.common.json.JsonUtil
import org.a2aproject.sdk.jsonrpc.common.wrappers.A2AResponse
import org.a2aproject.sdk.jsonrpc.common.wrappers.GetTaskRequest
import org.a2aproject.sdk.jsonrpc.common.wrappers.GetTaskResponse
import org.a2aproject.sdk.jsonrpc.common.wrappers.SendMessageRequest
import org.a2aproject.sdk.jsonrpc.common.wrappers.SendMessageResponse
import org.a2aproject.sdk.server.AgentCardValidator
import org.a2aproject.sdk.server.ServerCallContext
import org.a2aproject.sdk.server.agentexecution.AgentExecutor
import org.a2aproject.sdk.server.agentexecution.RequestContext
import org.a2aproject.sdk.server.auth.UnauthenticatedUser
import org.a2aproject.sdk.server.events.InMemoryQueueManager
import org.a2aproject.sdk.server.events.MainEventBus
import org.a2aproject.sdk.server.events.MainEventBusProcessor
import org.a2aproject.sdk.server.requesthandlers.DefaultRequestHandler
import org.a2aproject.sdk.server.tasks.AgentEmitter
import org.a2aproject.sdk.server.tasks.InMemoryTaskStore
import org.a2aproject.sdk.spec.A2AError
import org.a2aproject.sdk.spec.AgentCapabilities
import org.a2aproject.sdk.spec.AgentCard
import org.a2aproject.sdk.spec.AgentInterface
import org.a2aproject.sdk.spec.AgentSkill
import org.a2aproject.sdk.spec.InternalError
import org.a2aproject.sdk.spec.MethodNotFoundError
import org.a2aproject.sdk.spec.TextPart
import org.a2aproject.sdk.spec.TransportProtocol
import org.a2aproject.sdk.spec.util.Utils.DEFAULT_AGENT_CARD_PATH
import org.a2aproject.sdk.transport.jsonrpc.handler.JSONRPCHandler
import java.util.concurrent.Executors

/** Path of the A2A JSON-RPC endpoint; the agent card is served at the root. */
private const val RPC_PATH = "/a2a/remote/v1/message:send"

/**
 * Serves [agent] over A2A next to the ADK API: the agent card at [DEFAULT_AGENT_CARD_PATH] and
 * blocking JSON-RPC at [RPC_PATH], as A2A 1.0 `SendMessage` or A2A 0.3 `message/send`.
 *
 * ADK Kotlin ships an A2A client but no server, so this wires the A2A Java SDK's request handler
 * by hand, as its CDI-based reference servers would. Each A2A context id maps to one ADK session.
 */
class A2aServer(
    private val appName: String,
    private val agent: BaseAgent,
    private val sessionService: SessionService,
    appUrl: String,
) {
    private val executor = Executors.newCachedThreadPool()
    private val runner =
        InMemoryRunner
            .builder()
            .agent(agent)
            .appName(appName)
            .sessionService(sessionService)
            .build()
    val agentCard: AgentCard = agentCard(appUrl)
    private val handler: JSONRPCHandler
    private val handler03: JSONRPCHandler_v0_3

    init {
        val taskStore = InMemoryTaskStore()
        val eventBus = MainEventBus()
        val queueManager = InMemoryQueueManager(taskStore, eventBus)
        // No push notification sender: the card doesn't offer push notifications.
        val eventProcessor = MainEventBusProcessor(eventBus, taskStore, { _, _ -> }, queueManager)
        // CDI starts this loop through @PostConstruct; without CDI it needs its own thread.
        Thread(eventProcessor, "a2a-event-bus").apply { isDaemon = true }.start()
        val requestHandler =
            DefaultRequestHandler
                .builder()
                .agentExecutor(AdkAgentExecutor())
                .taskStore(taskStore)
                .queueManager(queueManager)
                .mainEventBusProcessor(eventProcessor)
                .executor(executor)
                .eventConsumerExecutor(executor)
                // The server has no authentication, so tasks have no owner to check.
                .authorizationRequired(false)
                .pushNotificationsEnabled(false)
                .build()
        // The SDK checks the card against the transports its CDI servers register. These routes
        // are the JSON-RPC transport, so there is nothing registered to check it against.
        System.setProperty(AgentCardValidator.SKIP_JSONRPC_PROPERTY, "true")
        handler = JSONRPCHandler(agentCard, requestHandler, executor)
        // The 0.3 handler reads only the capabilities from its card; the served card stays the 1.0 one.
        val card03 =
            AgentCard_v0_3
                .Builder()
                .name(agent.name)
                .description(agent.description)
                .url(appUrl.removeSuffix("/") + RPC_PATH)
                .version("1.0.0")
                .capabilities(AgentCapabilities_v0_3.Builder().streaming(false).build())
                .defaultInputModes(listOf("text/plain"))
                .defaultOutputModes(listOf("text/plain"))
                .skills(listOf())
                .build()
        handler03 = JSONRPCHandler_v0_3(card03, executor, Convert_v0_3_To10RequestHandler(requestHandler))
    }

    /** Adds the agent card and JSON-RPC routes to [application]. */
    fun install(application: Application) {
        application.routing {
            get(DEFAULT_AGENT_CARD_PATH) {
                call.respondText(JsonUtil.toJson(agentCard), ContentType.Application.Json)
            }
            post(RPC_PATH) {
                val version = call.request.headers[A2AHeaders.A2A_VERSION]
                val body = call.receiveText()
                // handle() blocks until the agent replies, so keep it off Ktor's event loop.
                val response = withContext(Dispatchers.IO) { handle(body, version) }
                call.respondText(response, ContentType.Application.Json)
            }
        }
    }

    internal fun handle(
        body: String,
        protocolVersion: String?,
    ): String {
        // A2A 0.3 requests carry no version header; their method names tell them apart.
        val method = methodOf(body)
        if (method == SendMessageRequest_v0_3.METHOD || method == GetTaskRequest_v0_3.METHOD) {
            return handle03(method, body, callContext(protocolVersion))
        }
        // The SDK reads a missing header as 0.3, but the methods left exist only in 1.0.
        val context = callContext(protocolVersion ?: AgentInterface.CURRENT_PROTOCOL_VERSION)
        val response: A2AResponse<*> =
            try {
                when (val request = JSONRPCUtils.parseRequestBody(body, "")) {
                    is SendMessageRequest -> handler.onMessageSend(request, context)
                    is GetTaskRequest -> handler.onGetTask(request, context)
                    else -> return JSONRPCUtils.toJsonRPCErrorResponse(request.id, MethodNotFoundError())
                }
            } catch (e: A2AError) {
                return JSONRPCUtils.toJsonRPCErrorResponse(null, e)
            } catch (e: Exception) {
                return JSONRPCUtils.toJsonRPCErrorResponse(null, InternalError(e.message))
            }
        response.error?.let { return JSONRPCUtils.toJsonRPCErrorResponse(response.id, it) }
        val result =
            when (response) {
                is SendMessageResponse -> ProtoUtils.ToProto.taskOrMessage(response.result)
                is GetTaskResponse -> ProtoUtils.ToProto.task(response.result)
                else -> error("Unexpected response ${response::class.simpleName}")
            }
        return JSONRPCUtils.toJsonRPCResultResponse(response.id, result)
    }

    private fun methodOf(body: String): String? =
        runCatching {
            JsonParser
                .parseString(body)
                .asJsonObject
                .get("method")
                ?.asString
        }.getOrNull()

    private fun callContext(protocolVersion: String?) =
        ServerCallContext(UnauthenticatedUser.INSTANCE, mutableMapOf(), setOf(), protocolVersion)

    /** Answers an A2A 0.3 request in the 0.3 wire format. */
    private fun handle03(
        method: String,
        body: String,
        context: ServerCallContext,
    ): String =
        try {
            val response =
                if (method == SendMessageRequest_v0_3.METHOD) {
                    handler03.onMessageSend(JsonUtil_v0_3.fromJson(body, SendMessageRequest_v0_3::class.java), context)
                } else {
                    handler03.onGetTask(JsonUtil_v0_3.fromJson(body, GetTaskRequest_v0_3::class.java), context)
                }
            JsonUtil_v0_3.toJson(response)
        } catch (e: Exception) {
            JsonUtil_v0_3.toJson(JSONRPCErrorResponse_v0_3(InternalError_v0_3(e.message)))
        }

    /**
     * Runs the agent on the message's text and completes the task with the final reply.
     *
     * It emits nothing until the reply is ready: a blocking `message/send` waits for the first
     * event without a time limit, but gives the agent only a few seconds after it.
     */
    private inner class AdkAgentExecutor : AgentExecutor {
        override fun execute(
            context: RequestContext,
            emitter: AgentEmitter,
        ) {
            val reply =
                try {
                    // The SDK assigns a new context id when the request has none.
                    val sessionId = context.contextId ?: error("A2A requests carry a context id")
                    val userId = "a2a-$sessionId"
                    val message = Content("user", listOf(Part(text = context.getUserInput("\n"))))
                    runBlocking {
                        val key = SessionKey(appName, userId, sessionId)
                        // Create the session under the context id, so follow-ups continue the conversation.
                        sessionService.getSession(key, null) ?: sessionService.createSession(key, emptyMap())
                    }
                    finalReply(runner.run(userId, sessionId, message).asSequence())
                } catch (e: Exception) {
                    // A failed task with the reason, rather than a bare JSON-RPC internal error.
                    val reason = e.message ?: e::class.simpleName.orEmpty()
                    emitter.fail(emitter.newAgentMessage(listOf(TextPart(reason)), null))
                    return
                }
            emitter.addArtifact(listOf(TextPart(reply)))
            emitter.complete()
        }

        override fun cancel(
            context: RequestContext,
            emitter: AgentEmitter,
        ) {
            emitter.cancel()
        }
    }

    private fun agentCard(appUrl: String): AgentCard =
        AgentCard
            .builder()
            .name(agent.name)
            .description(agent.description)
            .version("1.0.0")
            .supportedInterfaces(
                listOf(AgentInterface(TransportProtocol.JSONRPC.asString(), appUrl.removeSuffix("/") + RPC_PATH)),
            ).capabilities(AgentCapabilities.builder().streaming(false).build())
            .defaultInputModes(listOf("text/plain"))
            .defaultOutputModes(listOf("text/plain"))
            .skills(skills(agent))
            .build()
}

/** The text of the final responses, with a blank line between events. */
internal fun finalReply(events: Sequence<Event>): String =
    events
        .filter { it.isFinalResponse && !it.partial }
        .map { event ->
            event.content
                ?.parts
                .orEmpty()
                .mapNotNull { part -> part.text?.takeUnless { part.thought == true } }
                .joinToString("")
        }.filter { it.isNotEmpty() }
        .joinToString("\n\n")

/** The skill tag ADK Python and Go give each workflow agent; other non-LLM agents are custom. */
private val WORKFLOW_TYPES =
    mapOf(
        SequentialAgent::class to "sequential_workflow",
        ParallelAgent::class to "parallel_workflow",
        LoopAgent::class to "loop_workflow",
    )

/** The agent's own skills, then each direct sub-agent's, so a workflow or toolless agent still lists its work. */
private fun skills(agent: BaseAgent): List<AgentSkill> =
    primarySkills(agent) +
        agent.subAgents.flatMap { sub ->
            primarySkills(sub).map { skill ->
                newSkill(
                    "${sub.name}_${skill.id()}",
                    "${sub.name}: ${skill.name()}",
                    skill.description(),
                    listOf("sub_agent:${sub.name}") + skill.tags(),
                )
            }
        }

private fun primarySkills(agent: BaseAgent): List<AgentSkill> = if (agent is LlmAgent) llmSkills(agent) else orchestratorSkills(agent)

private fun llmSkills(agent: LlmAgent): List<AgentSkill> =
    listOf(newSkill(agent.name, "model", describe(agent), listOf("llm"))) +
        agent.tools.map { tool ->
            newSkill(
                "${agent.name}-${tool.name}",
                tool.name,
                tool.description.ifBlank { "Tool: ${tool.name}" },
                listOf("llm", "tools"),
            )
        }

private fun orchestratorSkills(agent: BaseAgent): List<AgentSkill> {
    val workflowType = WORKFLOW_TYPES[agent::class]
    val type = workflowType ?: "custom_agent"
    val skills = mutableListOf(newSkill(agent.name, if (workflowType != null) "workflow" else "custom", describe(agent), listOf(type)))
    if (agent.subAgents.isNotEmpty()) {
        val orchestrates = agent.subAgents.joinToString("; ") { "${it.name}: ${describe(it)}" }
        skills += newSkill("${agent.name}-sub-agents", "sub-agents", "Orchestrates: $orchestrates", listOf(type, "orchestration"))
    }
    return skills
}

private fun describe(agent: BaseAgent): String = agent.description.ifBlank { "An ADK agent" }

private fun newSkill(
    id: String,
    name: String,
    description: String,
    tags: List<String>,
): AgentSkill =
    AgentSkill
        .builder()
        .id(id)
        .name(name)
        .description(description)
        .tags(tags)
        .build()
