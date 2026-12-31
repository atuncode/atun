package com.atuncode.mobile.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.util.concurrent.TimeUnit

/** One answer from the server: the reply text and the session id to resume next time. */
data class TurnResult(val answer: String, val session: String)

class AtunError(message: String) : Exception(message)

/**
 * Client for `atun serve --http` (atun/server/remote.py).
 *
 * The server speaks MCP over HTTP with `Authorization: Bearer <token>`; the tool that runs a turn is
 * `project_agent` and it returns {"answer", "session"}. Every request is a JSON-RPC 2.0 call to the
 * single MCP endpoint at `<base>/mcp`.
 */
class AtunClient(private val settings: Settings) {

    private val json = Json { ignoreUnknownKeys = true; isLenient = true }

    private val http: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(20, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.MINUTES)      // a turn can run long: the server's own limit is ATUN_REMOTE_TURN_TIMEOUT
        .writeTimeout(60, TimeUnit.SECONDS)
        .build()

    private val endpoint: String get() = settings.serverUrl.trimEnd('/') + "/mcp"

    /** Run one turn: `task` is what the user typed, `edit` allows the agent to change files (needs an exec-scoped token). */
    suspend fun ask(task: String, edit: Boolean, session: String?): TurnResult = withContext(Dispatchers.IO) {
        val args = buildJsonObject {
            put("task", task)
            put("project", settings.project)
            put("edit", edit)
            if (!session.isNullOrBlank()) put("session", session)
        }
        val result = callTool("project_agent", args)
        val answer = result["answer"]?.jsonPrimitive?.content ?: ""
        val newSession = result["session"]?.jsonPrimitive?.content ?: session.orEmpty()
        TurnResult(answer, newSession)
    }

    /** Ask the server to stop a running turn (best effort; the run id is the session id the server handed back). */
    suspend fun cancel(runId: String): Boolean = withContext(Dispatchers.IO) {
        runCatching {
            callTool("cancel_run", buildJsonObject { put("run_id", runId) })
            true
        }.getOrDefault(false)
    }

    /** Send a message to a turn that is already running. */
    suspend fun steer(runId: String, message: String): Boolean = withContext(Dispatchers.IO) {
        runCatching {
            callTool("steer_run", buildJsonObject { put("run_id", runId); put("message", message) })
            true
        }.getOrDefault(false)
    }

    /** Cheap reachability check: the server answers /healthz with a bare "ok". */
    suspend fun health(): Boolean = withContext(Dispatchers.IO) {
        val req = Request.Builder().url(settings.serverUrl.trimEnd('/') + "/healthz").get().build()
        runCatching { http.newCall(req).execute().use { it.isSuccessful } }.getOrDefault(false)
    }

    private fun callTool(name: String, args: JsonObject): JsonObject {
        val body = buildJsonObject {
            put("jsonrpc", "2.0")
            put("id", 1)
            put("method", "tools/call")
            put("params", buildJsonObject {
                put("name", name)
                put("arguments", args)
            })
        }.toString()

        val req = Request.Builder()
            .url(endpoint)
            .header("Authorization", "Bearer ${settings.token}")
            .header("Accept", "application/json, text/event-stream")
            .post(body.toRequestBody("application/json".toMediaType()))
            .build()

        http.newCall(req).execute().use { resp ->
            val text = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw AtunError("server answered ${resp.code}: ${text.take(300)}")
            return parseToolResult(text)
        }
    }

    /** MCP answers either as plain JSON or as an SSE stream (`data: {...}` lines); accept both. */
    private fun parseToolResult(text: String): JsonObject {
        val payload = text.lineSequence()
            .map { it.trim() }
            .firstOrNull { it.startsWith("data:") }
            ?.removePrefix("data:")?.trim()
            ?: text.trim()

        val root = runCatching { json.parseToJsonElement(payload).jsonObject }
            .getOrElse { throw AtunError("unreadable server reply: ${text.take(300)}") }

        root["error"]?.let { throw AtunError(it.toString().take(300)) }

        val result = root["result"]?.jsonObject ?: throw AtunError("no result in server reply")
        if (result["isError"]?.jsonPrimitive?.content?.lowercase() == "true") {
            throw AtunError(result["content"]?.toString()?.take(300) ?: "tool error")
        }
        // MCP wraps the tool's return value as content: [{"type":"text","text":"<json>"}]
        val first = result["content"]?.let { c ->
            runCatching { c.jsonArray.first().jsonObject }.getOrNull()
        }
        val inner = first?.get("text")?.jsonPrimitive?.content
        if (inner != null) {
            runCatching { json.parseToJsonElement(inner).jsonObject }.getOrNull()?.let { return it }
        }
        // Some servers return the object directly under result.
        return result
    }
}
