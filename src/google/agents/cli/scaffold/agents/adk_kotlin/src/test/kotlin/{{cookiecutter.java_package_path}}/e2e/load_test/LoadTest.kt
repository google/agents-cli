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

// Directory matches adk_java's e2e/load_test layout.
@file:Suppress("ktlint:standard:package-name")

package {{cookiecutter.java_package}}.e2e.load_test

import org.junit.jupiter.api.Tag
import java.net.URI
import java.net.http.HttpClient
import java.net.http.HttpRequest
import java.net.http.HttpResponse
import java.time.Duration
import java.time.Instant
import java.util.UUID
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.min
import kotlin.random.Random
import kotlin.test.Test

/**
 * Load tests for the A2A server using concurrent users.
 *
 * Configuration via system properties or environment variables:
 * - `staging.url` or `_STAGING_URL`: Target server URL (required)
 * - `load.duration`: Test duration in seconds (default: 30)
 * - `load.users`: Number of concurrent users (default: 10)
 * - `load.ramp`: Ramp-up rate in users per second (default: 2.0)
 * - `_ID_TOKEN`: Bearer token for authentication (optional)
 *
 * Run with: `./gradlew loadTest -Pstaging.url=http://localhost:8080`
 */
@Tag("load")
class LoadTest {
    private val successCount = AtomicLong(0)
    private val failureCount = AtomicLong(0)
    private val rateLimited = AtomicLong(0)
    private val latencies = CopyOnWriteArrayList<Long>()
    private val errors = CopyOnWriteArrayList<String>()

    @Test
    fun testLoad() {
        val baseUrl = getConfig("staging.url", "_STAGING_URL", null)
        if (baseUrl.isNullOrEmpty()) {
            println("No staging URL provided, skipping load test")
            return
        }

        val durationSeconds = getConfig("load.duration", "LOAD_DURATION", "30")!!.toLong()
        val users = getConfig("load.users", "LOAD_USERS", "10")!!.toInt()
        val ramp = getConfig("load.ramp", "LOAD_RAMP", "2.0")!!.toDouble()
        require(durationSeconds > 0) { "load.duration must be positive, got $durationSeconds" }
        require(users > 0) { "load.users must be positive, got $users" }
        require(ramp > 0) { "load.ramp must be positive, got $ramp" }
        val idToken = System.getenv("_ID_TOKEN")

        println("═══════════════════════════════════════════════════════════════")
        println("  A2A LOAD TEST CONFIGURATION")
        println("═══════════════════════════════════════════════════════════════")
        println("  Target URL:       $baseUrl")
        println("  A2A Endpoint:     $A2A_ENDPOINT")
        println("  Duration:         ${durationSeconds}s")
        println("  Concurrent Users: $users")
        println("  Ramp-up Rate:     ${"%.1f".format(ramp)} users/sec")
        println("═══════════════════════════════════════════════════════════════")

        val startTime = Instant.now()
        val doneLatch = CountDownLatch(1)
        val executor = Executors.newFixedThreadPool(users)
        val scheduler = Executors.newSingleThreadScheduledExecutor()

        try {
            scheduler.schedule({ doneLatch.countDown() }, durationSeconds, TimeUnit.SECONDS)

            val rampIntervalMs = (1000.0 / ramp).toLong()
            for (i in 0 until users) {
                executor.submit { runUser(baseUrl, idToken, doneLatch) }
                if (doneLatch.await(rampIntervalMs, TimeUnit.MILLISECONDS)) {
                    break
                }
            }

            doneLatch.await()
        } finally {
            scheduler.shutdownNow()
            executor.shutdownNow()
            executor.awaitTermination(5, TimeUnit.SECONDS)
        }

        val totalDuration = Duration.between(startTime, Instant.now())
        printResults(totalDuration)

        val total = successCount.get() + failureCount.get()
        if (total == 0L) {
            throw AssertionError("No requests completed during load test")
        }
        val failureRate = failureCount.get().toDouble() / total
        if (failureRate > 0.1) {
            throw AssertionError("Failure rate too high: ${"%.2f".format(failureRate * 100)}%")
        }
    }

    private fun runUser(
        baseUrl: String,
        idToken: String?,
        done: CountDownLatch,
    ) {
        val client =
            HttpClient
                .newBuilder()
                .connectTimeout(Duration.ofSeconds(10))
                .build()

        while (done.count > 0) {
            try {
                try {
                    sendA2AMessage(client, baseUrl, idToken)
                } catch (e: InterruptedException) {
                    throw e
                } catch (e: Exception) {
                    addFailure(e.message ?: e::class.simpleName.orEmpty())
                }
                if (done.await(Random.nextLong(1000, 3000), TimeUnit.MILLISECONDS)) {
                    break
                }
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                break
            }
        }
    }

    private fun sendA2AMessage(
        client: HttpClient,
        baseUrl: String,
        idToken: String?,
    ) {
        val messageId = UUID.randomUUID().toString()
        val requestBody =
            """
            {
                "jsonrpc": "2.0",
                "id": "$messageId",
                "method": "message/send",
                "params": {
                    "message": {
                        "kind": "message",
                        "messageId": "$messageId",
                        "role": "user",
                        "parts": [{"kind": "text", "text": "Hello! What can you help me with?"}]
                    }
                }
            }
            """.trimIndent()

        val requestBuilder =
            HttpRequest
                .newBuilder()
                .uri(URI.create(baseUrl + A2A_ENDPOINT))
                .header("Content-Type", "application/json")
                .timeout(Duration.ofSeconds(60))
                .POST(HttpRequest.BodyPublishers.ofString(requestBody))

        if (!idToken.isNullOrEmpty()) {
            requestBuilder.header("Authorization", "Bearer $idToken")
        }

        val start = Instant.now()
        val response = client.send(requestBuilder.build(), HttpResponse.BodyHandlers.ofString())
        val latencyMs = Duration.between(start, Instant.now()).toMillis()

        if (response.statusCode() == 429) {
            rateLimited.incrementAndGet()
            addFailure("Rate limited (429)")
            return
        }

        if (response.statusCode() != 200) {
            addFailure("HTTP ${response.statusCode()}: ${response.body()}")
            return
        }

        val body = response.body()
        if (body.contains("\"error\"")) {
            addFailure("JSON-RPC error: $body")
            return
        }

        successCount.incrementAndGet()
        latencies.add(latencyMs)
    }

    private fun addFailure(error: String) {
        failureCount.incrementAndGet()
        if (errors.size < 100) {
            errors.add(error)
        }
    }

    private fun printResults(totalDuration: Duration) {
        val sortedLatencies = latencies.sorted()

        var avgLatency = 0.0
        var minLatency = 0L
        var maxLatency = 0L
        var p50 = 0L
        var p95 = 0L
        var p99 = 0L

        if (sortedLatencies.isNotEmpty()) {
            avgLatency = sortedLatencies.sum().toDouble() / sortedLatencies.size
            minLatency = sortedLatencies.first()
            maxLatency = sortedLatencies.last()
            p50 = percentile(sortedLatencies, 0.50)
            p95 = percentile(sortedLatencies, 0.95)
            p99 = percentile(sortedLatencies, 0.99)
        }

        val durationSeconds = totalDuration.toMillis() / 1000.0
        val total = successCount.get() + failureCount.get()
        val rps = if (durationSeconds > 0) total / durationSeconds else 0.0
        val successRate = if (total > 0) successCount.get().toDouble() / total * 100 else 0.0

        println()
        println("═══════════════════════════════════════════════════════════════")
        println("  A2A LOAD TEST RESULTS")
        println("═══════════════════════════════════════════════════════════════")
        println("  Duration:       ${"%.2f".format(durationSeconds)}s")
        println()
        println("  REQUESTS")
        println("  ─────────────────────────────────────────────────────────────")
        println("  Total:          $total")
        println("  Successful:     ${successCount.get()} (${"%.1f".format(successRate)}%)")
        println("  Failed:         ${failureCount.get()}")
        println("  Rate Limited:   ${rateLimited.get()}")
        println("  Throughput:     ${"%.2f".format(rps)} req/sec")
        println()
        println("  LATENCY (ms)")
        println("  ─────────────────────────────────────────────────────────────")
        println("  Min:            $minLatency")
        println("  Avg:            ${"%.0f".format(avgLatency)}")
        println("  Max:            $maxLatency")
        println("  P50:            $p50")
        println("  P95:            $p95")
        println("  P99:            $p99")
        println("═══════════════════════════════════════════════════════════════")

        if (errors.isNotEmpty()) {
            println()
            println("  ERRORS (first 5)")
            println("  ─────────────────────────────────────────────────────────────")
            val shown = min(5, errors.size)
            for (i in 0 until shown) {
                println("  ${i + 1}. ${errors[i]}")
            }
            if (errors.size > 5) {
                println("  ... and ${errors.size - 5} more errors")
            }
        }
    }

    private fun percentile(
        sorted: List<Long>,
        p: Double,
    ): Long {
        if (sorted.isEmpty()) {
            return 0
        }
        val idx = ((sorted.size - 1) * p).toInt()
        return sorted[idx]
    }

    private fun getConfig(
        sysProp: String,
        envVar: String,
        defaultValue: String?,
    ): String? {
        val prop = System.getProperty(sysProp)?.takeIf { it.isNotEmpty() }
        if (prop != null) {
            return prop
        }
        return System.getenv(envVar)?.takeIf { it.isNotEmpty() } ?: defaultValue
    }

    companion object {
        private const val A2A_ENDPOINT = "/a2a/remote/v1/message:send"
    }
}
