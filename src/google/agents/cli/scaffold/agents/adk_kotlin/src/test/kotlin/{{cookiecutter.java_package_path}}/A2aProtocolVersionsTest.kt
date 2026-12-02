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

import com.google.adk.kt.agents.SequentialAgent
import com.google.adk.kt.sessions.InMemorySessionService
import com.google.gson.JsonParser
import kotlin.test.Test
import kotlin.test.assertContains

class A2aProtocolVersionsTest {
    // A workflow agent with no sub-agents completes without a model call.
    private val server =
        A2aServer("app", SequentialAgent(name = "empty_agent"), InMemorySessionService(), "http://localhost:8080")

    private val sendMessage10 =
        """{"jsonrpc":"2.0","id":"1","method":"SendMessage","params":{"message":
            {"role":"ROLE_USER","messageId":"m1","parts":[{"text":"hi"}]}}}"""

    @Test
    fun answersAnA2a10SendMessage() {
        assertContains(server.handle(sendMessage10, "1.0"), "TASK_STATE_COMPLETED")
    }

    @Test
    fun answersAnA2a10SendMessageWithoutTheVersionHeader() {
        assertContains(server.handle(sendMessage10, null), "TASK_STATE_COMPLETED")
    }

    @Test
    fun rejectsAnA2a10SendMessageThatAsksForAnotherVersion() {
        assertContains(server.handle(sendMessage10, "0.3"), "is not supported")
    }

    @Test
    fun answersAnA2a03MessageSend() {
        val body =
            """{"jsonrpc":"2.0","id":"1","method":"message/send","params":{"message":
                {"kind":"message","role":"user","messageId":"m1","parts":[{"kind":"text","text":"hi"}]}}}"""
        // A 0.3 client sends no version header.
        assertContains(server.handle(body, null), "\"state\":\"completed\"")
    }

    @Test
    fun answersAnA2a03TasksGet() {
        val sendBody =
            """{"jsonrpc":"2.0","id":"1","method":"message/send","params":{"message":
                {"kind":"message","role":"user","messageId":"m1","parts":[{"kind":"text","text":"hi"}]}}}"""
        val taskId =
            JsonParser
                .parseString(server.handle(sendBody, null))
                .asJsonObject
                .getAsJsonObject("result")
                .get("id")
                .asString
        val getBody = """{"jsonrpc":"2.0","id":"2","method":"tasks/get","params":{"id":"$taskId"}}"""
        val response = server.handle(getBody, null)
        assertContains(response, "\"id\":\"$taskId\"")
        assertContains(response, "\"state\":\"completed\"")
    }
}
