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

@file:OptIn(com.google.adk.kt.webserver.ExperimentalAppInfoFeature::class)

package {{cookiecutter.java_package}}.e2e.integration

import {{cookiecutter.java_package}}.A2aServer
import com.google.adk.kt.agents.LlmAgent
import com.google.adk.kt.apps.App
import com.google.adk.kt.models.LlmRequest
import com.google.adk.kt.models.LlmResponse
import com.google.adk.kt.models.Model
import com.google.adk.kt.types.Content
import com.google.adk.kt.types.Part
import com.google.adk.kt.webserver.AdkServerConfig
import com.google.adk.kt.webserver.adkApiModule
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import io.ktor.server.engine.EmbeddedServer
import io.ktor.server.engine.embeddedServer
import io.ktor.server.netty.Netty
import io.ktor.server.netty.NettyApplicationEngine
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.runBlocking
import org.junit.jupiter.api.AfterEach
import org.junit.jupiter.api.BeforeEach
import java.net.URI
import java.net.http.HttpClient
import java.net.http.HttpRequest
import java.net.http.HttpResponse
import java.time.Duration
import java.util.UUID
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

/** End-to-end HTTP integration tests for the ADK API and A2A endpoints. */
class ServerE2ETest {
    private lateinit var server: EmbeddedServer<NettyApplicationEngine, NettyApplicationEngine.Configuration>
    private lateinit var baseUrl: String
    private val client: HttpClient =
        HttpClient
            .newBuilder()
            .connectTimeout(Duration.ofSeconds(10))
            .build()

    @BeforeEach
    fun startServer() {
        val agent =
            LlmAgent(
                name = "{{cookiecutter.root_agent_name}}",
                model = StubModel(),
                description = "A helpful AI assistant.",
            )
        val config =
            AdkServerConfig
                .inMemory(App("{{cookiecutter.app_name}}", agent))
                .copy(includeAppInfo = true)
        server =
            embeddedServer(Netty, port = 0) {
                adkApiModule(config)
                A2aServer("{{cookiecutter.app_name}}", agent, config.sessionService, "http://localhost:8080")
                    .install(this)
            }.start(wait = false)
        val connectors = runBlocking { server.engine.resolvedConnectors() }
        val port = connectors.first().port
        baseUrl = "http://127.0.0.1:$port"
    }

    @AfterEach
    fun stopServer() {
        if (::server.isInitialized) {
            server.stop(100, 1000)
        }
    }

    @Test
    fun testAgentCardEndpoint() {
        val response = get("/.well-known/agent-card.json")
        assertEquals(200, response.statusCode())

        val body = JsonParser.parseString(response.body()).asJsonObject
        assertEquals("{{cookiecutter.root_agent_name}}", body.get("name")?.asString)
        assertNotNull(body.get("description")?.asString)

        val interfaces = body.getAsJsonArray("supportedInterfaces")
        assertNotNull(interfaces)
        assertTrue(interfaces.size() > 0)

        val skills = body.getAsJsonArray("skills")
        assertNotNull(skills)
        assertTrue(skills.any { it.asJsonObject.get("id")?.asString == "{{cookiecutter.root_agent_name}}" })
    }

    @Test
    fun testAppInfoEndpoint() {
        val response = get("/apps/{{cookiecutter.app_name}}/app-info")
        assertEquals(200, response.statusCode())

        val body = JsonParser.parseString(response.body()).asJsonObject
        assertEquals("{{cookiecutter.root_agent_name}}", body.get("rootAgentName")?.asString)
        val agents = body.getAsJsonObject("agents")
        assertNotNull(agents)
        assertTrue(agents.has("{{cookiecutter.root_agent_name}}"))
    }

    @Test
    fun testGetTaskAndSharedSession() {
        val sendBody =
            """
            {
              "jsonrpc": "2.0",
              "id": "${UUID.randomUUID()}",
              "method": "message/send",
              "params": {
                "message": {
                  "kind": "message",
                  "messageId": "${UUID.randomUUID()}",
                  "role": "user",
                  "parts": [{"kind": "text", "text": "Hello"}]
                }
              }
            }
            """.trimIndent()
        val sendResponse = postA2A(sendBody)
        assertEquals(200, sendResponse.statusCode())

        val sendJson = JsonParser.parseString(sendResponse.body()).asJsonObject
        val createdTask = sendJson.getAsJsonObject("result")
        assertNotNull(createdTask)
        val taskId = createdTask.get("id")?.asString
        val contextId = createdTask.get("contextId")?.asString
        assertNotNull(taskId)
        assertNotNull(contextId)
        assertEquals("completed", createdTask.getAsJsonObject("status")?.get("state")?.asString)

        val getTaskBody =
            """
            {
              "jsonrpc": "2.0",
              "id": "${UUID.randomUUID()}",
              "method": "tasks/get",
              "params": {"id": "$taskId"}
            }
            """.trimIndent()
        val getTaskResponse = postA2A(getTaskBody)
        assertEquals(200, getTaskResponse.statusCode())

        val fetchedTask = JsonParser.parseString(getTaskResponse.body()).asJsonObject.getAsJsonObject("result")
        assertNotNull(fetchedTask)
        assertEquals(taskId, fetchedTask.get("id")?.asString)

        val sessionResponse =
            get("/apps/{{cookiecutter.app_name}}/users/a2a-$contextId/sessions/$contextId")
        assertEquals(200, sessionResponse.statusCode())
        val sessionJson: JsonObject = JsonParser.parseString(sessionResponse.body()).asJsonObject
        assertEquals(contextId, sessionJson.get("id")?.asString)
    }

    @Test
    fun testA2AErrorHandling() {
        val requestBody =
            """
            {
              "jsonrpc": "2.0",
              "id": "${UUID.randomUUID()}",
              "method": "invalid/method",
              "params": {}
            }
            """.trimIndent()
        val response = postA2A(requestBody)
        val body = JsonParser.parseString(response.body()).asJsonObject
        assertNotNull(body.get("error"))
    }

    private fun get(path: String): HttpResponse<String> {
        val request =
            HttpRequest
                .newBuilder()
                .uri(URI.create(baseUrl + path))
                .timeout(Duration.ofSeconds(15))
                .GET()
                .build()
        return client.send(request, HttpResponse.BodyHandlers.ofString())
    }

    private fun postA2A(body: String): HttpResponse<String> {
        val request =
            HttpRequest
                .newBuilder()
                .uri(URI.create("$baseUrl/a2a/remote/v1/message:send"))
                .header("Content-Type", "application/json")
                .timeout(Duration.ofSeconds(15))
                .POST(HttpRequest.BodyPublishers.ofString(body))
                .build()
        return client.send(request, HttpResponse.BodyHandlers.ofString())
    }

    private class StubModel : Model {
        override val name = "stub-model"

        override fun generateContent(
            request: LlmRequest,
            stream: Boolean,
        ): Flow<LlmResponse> =
            flowOf(
                LlmResponse(
                    content = Content("model", listOf(Part(text = "Hello from stub model!"))),
                ),
            )
    }
}
