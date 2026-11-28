package com.example.tp1.eval

import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.PowerManager
import androidx.test.platform.app.InstrumentationRegistry
import com.example.tp1.OfflineModelAcquisitionRule
import com.example.tp1.chat.CHAT_SYSTEM_PROMPT
import com.example.tp1.chat.prepareChatRequest
import com.example.tp1.extraction.hex
import com.example.tp1.indexing.DocumentRetriever
import com.example.tp1.indexing.RAG_CHUNKS
import com.example.tp1.indexing.RetrievalMatch
import com.example.tp1.indexing.RetrievalResult
import com.example.tp1.indexing.selectRagMatches
import com.example.tp1.inference.GenerationEvent
import com.example.tp1.inference.InferenceSession
import com.example.tp1.inference.LlamaEngine
import com.example.tp1.inference.ManualInference
import com.example.tp1.inference.Model
import com.example.tp1.inference.ModelArtifact
import com.example.tp1.inference.ModelFile
import com.example.tp1.inference.ModelManager
import com.example.tp1.inference.ModelProfile
import com.example.tp1.inference.ModelSampling
import java.io.File
import java.security.MessageDigest
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Rule
import org.junit.Test

/**
 * GEN (T5): one candidate SLM profile per process, on the T02 index, following ChatViewModel.generate per query:
 * DocumentRetriever.retrieve(k = RAG_CHUNKS) with Jina -> selectRagMatches -> (empty: abstain by threshold, no SLM
 * load, as ChatViewModel.kt:207-210) -> open the SLM session (the app unloads it for every retrieval, because only one
 * model may hold the native memory permit) -> prepareChatRequest with that session's tokenizer -> (no passage fits:
 * abstain by context budget, ChatViewModel.kt:220-226) -> generate -> close. The only deviation from the app is the
 * fixed seed: engine.generate(CHAT_SYSTEM_PROMPT, messages, 256, seed) instead of session.stream (seed = -1).
 * Candidate GGUFs are not in the Model enum; the ModelManager profile seam of SlmSmokeTest supplies them.
 * Phases: "provision" (verify and keep one GGUF in noBackupFilesDir/eval-models) and "generate" (one GEN run).
 * generation.json holds ids, timings and hashes; answers.json and prompts.json hold text and stay local on the PC.
 */
@ManualInference
class GenerationTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext.applicationContext
    private val jina = ModelManager(context)

    @get:Rule val offline = OfflineModelAcquisitionRule { model ->
        check(jina.isAvailable(model)) { "$model is not provisioned; run ModelProvisioningTest first" }
    }

    private fun sha256(text: String) = MessageDigest.getInstance("SHA-256").digest(text.toByteArray(Charsets.UTF_8)).hex()
    private fun objects(array: JSONArray) = (0 until array.length()).map(array::getJSONObject)
    private fun strings(array: JSONArray) = (0 until array.length()).map(array::getString)
    private fun describe(error: Throwable): JSONObject = JSONObject().put("class", error.javaClass.name)
        .put("message", error.message ?: JSONObject.NULL)
    private val directory get() = File(context.noBackupFilesDir, "eval-models")

    private fun artifact(a: JSONObject) = ModelArtifact(a.getString("file"), a.getString("url"), a.getLong("bytes"), a.getString("sha256"))

    @Test fun phase() = runBlocking<Unit> {
        val config = EvalOutput.jsonConfigFile()
        when (val phase = config.getString("phase")) {
            "provision" -> provision(config)
            "generate" -> generate(config)
            else -> error("Unknown phase $phase")
        }
    }

    /** Copies the GGUF from the target-app cache (run-as cp) into eval-models, verifying size and SHA-256. */
    private fun provision(config: JSONObject) {
        val runId = config.getString("run_id")
        val art = artifact(config.getJSONObject("artifact"))
        val destination = File(directory, art.name)
        val record = JSONObject().put("file", art.name).put("sha256", art.sha256)
        if (destination.isFile) {
            record.put("already_present", true)
        } else {
            val input = File(context.cacheDir, art.name)
            val t0 = EvalOutput.nanos()
            input.inputStream().use { ModelFile.provision(destination, art, it) { } }
            input.delete()
            record.put("already_present", false).put("t_provision_ns", EvalOutput.nanos() - t0)
        }
        // Re-hash what stays on the device for the whole of T5.
        val digest = MessageDigest.getInstance("SHA-256")
        destination.inputStream().use { s -> val b = ByteArray(1 shl 20); while (true) { val n = s.read(b); if (n <= 0) break; digest.update(b, 0, n) } }
        val hash = digest.digest().hex()
        record.put("device_sha256", hash).put("verified", hash == art.sha256).put("bytes", destination.length())
        EvalOutput.write(runId, "provision_${art.name}.json", record)
        check(hash == art.sha256) { "Provisioned GGUF hash differs" }
    }

    private fun battery(): JSONObject {
        val intent = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val power = context.getSystemService(Context.POWER_SERVICE) as PowerManager
        return JSONObject().put("battery_c", (intent?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, Int.MIN_VALUE) ?: Int.MIN_VALUE) / 10.0)
            .put("battery_level", intent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1)
            .put("thermal_status", power.currentThermalStatus)
    }

    private suspend fun generate(config: JSONObject) {
        val runId = config.getString("rec_run_id")
        val seed = config.getInt("seed")
        val maxNewTokens = config.getInt("max_new_tokens")
        val a = config.getJSONObject("artifact")
        val s = config.getJSONObject("sampling")
        val profile = ModelProfile(artifact(a),
            ModelSampling(s.getDouble("temperature").toFloat(), s.getInt("top_k"), s.getDouble("repetition_penalty").toFloat(),
                s.getInt("repetition_window"), s.getDouble("frequency_penalty").toFloat(), s.getDouble("presence_penalty").toFloat()),
            requireSingleLeadingBos = a.getBoolean("require_single_leading_bos"))
        check(File(directory, profile.artifact.name).isFile) { "GGUF not provisioned: run the provision phase" }
        val slm = ModelManager(directory, { profile }, { error("Generation runs never download") })
        val state = checkNotNull(EvalOutput.readJson(config.getString("index_run_id"), "state.json")) { "No index state" }
        val unitByDocumentId = mutableMapOf<Long, String>()
        state.getJSONObject("units").let { u -> u.keys().forEach { k -> u.getJSONObject(k).optLong("document_id", -1).takeIf { it >= 0 }?.let { unitByDocumentId[it] = k } } }
        fun ids(matches: List<RetrievalMatch>) = JSONArray(matches.map { m ->
            JSONObject().put("document_id", m.documentId).put("unit_id", unitByDocumentId[m.documentId] ?: JSONObject.NULL)
                .put("ordinal", m.ordinal).put("score", m.score)
        })

        val queries = objects(config.getJSONArray("queries")).associateBy { it.getString("query_id") }
        val plan = strings(config.getJSONArray("warmup_query_ids")).map { it to true } +
            strings(config.getJSONArray("measured_query_ids")).map { it to false }
        val records = JSONArray()
        val answers = JSONArray()
        val prompts = JSONArray()
        val memory = JSONArray().put(EvalOutput.memory("baseline"))
        val run = JSONObject().put("run_id", runId).put("seed", seed).put("max_new_tokens", maxNewTokens)
            .put("gguf", profile.artifact.name).put("gguf_sha256", profile.artifact.sha256)
            .put("system_prompt_sha256", sha256(CHAT_SYSTEM_PROMPT)).put("rag_chunks", RAG_CHUNKS)
            .put("thermal_start", battery())
        try {
            for ((position, step) in plan.withIndex()) {
                val (qid, warmup) = step
                val text = checkNotNull(queries[qid]) { "Unknown query $qid" }.getString("texto")
                val r = JSONObject().put("query_id", qid).put("position", position).put("warmup", warmup)
                records.put(r)
                r.put("thermal_before", battery()).put("peak_reset_error", EvalOutput.resetPeakRss() ?: JSONObject.NULL)
                val t0 = EvalOutput.nanos()
                r.put("t0_ns", t0)
                try {
                    // 1. Retrieval (Jina is loaded and closed inside, as in the app).
                    val result = DocumentRetriever(context).retrieve(text, RAG_CHUNKS)
                    r.put("t_retrieval_end_ns", EvalOutput.nanos())
                    check(result is RetrievalResult.Complete) { "Retrieval busy" }
                    val matches = result.matches
                    val selected = selectRagMatches(matches)
                    r.put("retrieved", ids(matches)).put("selected", ids(selected))
                    if (selected.isEmpty()) {
                        r.put("abstention", "threshold").put("t_end_ns", EvalOutput.nanos())
                        continue
                    }
                    // 2. SLM session, reopened after retrieval as ChatViewModel.loadConnection does.
                    val engine = LlamaEngine(slm)
                    val session = InferenceSession.open(Model.Test, engine, CHAT_SYSTEM_PROMPT)
                    r.put("t_load_end_ns", EvalOutput.nanos())
                    try {
                        val request = prepareChatRequest(text, emptyList(), selected, session::countPassageTokens, session::prepare)
                        r.put("t_prepare_end_ns", EvalOutput.nanos()).put("included", ids(request.included))
                            .put("included_count", request.included.size).put("selected_count", selected.size)
                            .put("documents", JSONArray(request.documents.map { it.toString() }))
                        if (request.included.isEmpty()) {
                            r.put("abstention", "context_budget")
                        } else {
                            val prompt = engine.formatPrompt(CHAT_SYSTEM_PROMPT, request.messages)
                            r.put("prompt_sha256", sha256(prompt))
                            if (!warmup) prompts.put(JSONObject().put("query_id", qid).put("prompt", prompt))
                            val answer = StringBuilder()
                            var first: Long? = null
                            r.put("t_request_ns", EvalOutput.nanos())
                            engine.generate(CHAT_SYSTEM_PROMPT, request.messages, maxNewTokens, seed).collect { event ->
                                when (event) {
                                    is GenerationEvent.Started -> r.put("t_started_ns", EvalOutput.nanos())
                                        .put("input_tokens", event.inputTokens).put("bos_count", event.bosCount)
                                        .put("context_tokens", event.contextTokens).put("threads", event.threads)
                                    is GenerationEvent.Text -> { if (first == null) first = EvalOutput.nanos(); answer.append(event.value) }
                                    is GenerationEvent.Finished -> r.put("t_finish_ns", EvalOutput.nanos())
                                        .put("finish_reason", event.reason.name).put("generated_tokens", event.generatedTokens)
                                        .put("incomplete_utf8_bytes", event.incompleteUtf8Bytes)
                                }
                            }
                            r.put("t_first_text_ns", first ?: JSONObject.NULL).put("answer_sha256", sha256(answer.toString()))
                                .put("answer_chars", answer.length).put("abstention", JSONObject.NULL)
                            if (!warmup) answers.put(JSONObject().put("query_id", qid).put("answer", answer.toString()))
                        }
                    } finally {
                        val c0 = EvalOutput.nanos()
                        session.close()
                        r.put("t_close_ns", EvalOutput.nanos() - c0)
                    }
                    r.put("t_end_ns", EvalOutput.nanos())
                } catch (error: CancellationException) { throw error
                } catch (error: Throwable) {
                    r.put("error", describe(error)).put("t_end_ns", EvalOutput.nanos())
                } finally {
                    r.put("memory", EvalOutput.memory("after_$qid")).put("thermal_after", battery())
                }
            }
        } finally {
            run.put("thermal_end", battery())
            memory.put(EvalOutput.memory("end"))
            EvalOutput.write(runId, "generation.json", JSONObject().put("run", run).put("records", records).put("memory", memory))
            EvalOutput.write(runId, "answers.json", JSONObject().put("run_id", runId).put("answers", answers))
            EvalOutput.write(runId, "prompts.json", JSONObject().put("run_id", runId).put("prompts", prompts))
        }
    }
}
