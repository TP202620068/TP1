package com.example.tp1.eval

import com.example.tp1.chat.CHAT_SYSTEM_PROMPT
import com.example.tp1.chat.prepareChatRequest
import com.example.tp1.indexing.RetrievalMatch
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
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.runBlocking
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Test

/**
 * SMK-SLM: one candidate GGUF profile per process (one `am instrument` per profile, launched by
 * eval/scripts/smk_slm.py). Uses the app's prompt path unchanged; the evidence is SYNTHETIC.
 * The test records raw facts and never asserts quality: the PC script decides pass/fail.
 */
@ManualInference
class SlmSmokeTest {
    @Test fun provisionLoadAndGenerate() = runBlocking<Unit> {
        val config = EvalOutput.jsonArgument("tp1.config")
        val runId = config.getString("run_id")
        val a = config.getJSONObject("artifact")
        val s = config.getJSONObject("sampling")
        val artifact = ModelArtifact(a.getString("file"), a.getString("url"), a.getLong("bytes"), a.getString("sha256"))
        val profile = ModelProfile(
            artifact,
            ModelSampling(s.getDouble("temperature").toFloat(), s.getInt("top_k"), s.getDouble("repetition_penalty").toFloat(),
                s.getInt("repetition_window"), s.getDouble("frequency_penalty").toFloat(), s.getDouble("presence_penalty").toFloat()),
            requireSingleLeadingBos = a.getBoolean("require_single_leading_bos")
        )
        val raw = JSONObject().put("run_id", runId).put("code", a.getString("code"))
            .put("system_prompt", CHAT_SYSTEM_PROMPT)
        val memory = JSONArray().put(EvalOutput.memory("baseline"))
        raw.put("memory", memory)
        val directory = File(EvalOutput.context.noBackupFilesDir, "eval-models")
        val destination = File(directory, artifact.name)
        try {
            // Provision from the target-app cache copy made by `run-as cp`; verifies size and SHA-256.
            val input = File(EvalOutput.context.cacheDir, artifact.name)
            val provisionStart = EvalOutput.nanos()
            input.inputStream().use { ModelFile.provision(destination, artifact, it) { } }
            input.delete()
            raw.put("t_provision_ns", EvalOutput.nanos() - provisionStart)

            val models = ModelManager(directory, { profile }, { error("Smoke runs never download") })
            val engine = LlamaEngine(models)
            val loadStart = EvalOutput.nanos()
            val session = try { InferenceSession.open(Model.Test, engine, CHAT_SYSTEM_PROMPT) }
            catch (error: Throwable) {
                raw.put("loaded", false).put("load_error", "${error.javaClass.name}: ${error.message}")
                throw error
            }
            raw.put("loaded", true).put("t_load_ns", EvalOutput.nanos() - loadStart)
            memory.put(EvalOutput.memory("after_load"))
            try {
                val synthetic = config.getJSONObject("synthetic")
                val evidence = synthetic.getJSONArray("evidence")
                val matches = (0 until evidence.length()).map { index ->
                    RetrievalMatch(evidence.getString(index), 1.0, index + 1L, "synthetic", 0, "sintetico-$index.txt",
                        "content://synthetic/source", "content://synthetic/document/$index")
                }
                val request = prepareChatRequest(synthetic.getString("question"), emptyList(), matches,
                    session::countPassageTokens, session::prepare)
                check(request.messages.isNotEmpty()) { "Synthetic request did not fit" }
                raw.put("formatted_prompt", engine.formatPrompt(CHAT_SYSTEM_PROMPT, request.messages))
                val maxNewTokens = config.getInt("max_new_tokens")
                val generations = JSONArray().also { raw.put("generations", it) }
                val seeds = listOf(config.getInt("warmup_seed")) +
                    config.getJSONArray("measured_seeds").let { arr -> (0 until arr.length()).map(arr::getInt) }
                seeds.forEachIndexed { index, seed ->
                    val record = JSONObject().put("index", index).put("warmup", index == 0).put("seed", seed)
                    generations.put(record)
                    try { timed(engine, request.messages, maxNewTokens, seed, record) }
                    catch (error: Throwable) { record.put("error", "${error.javaClass.name}: ${error.message}"); throw error }
                    memory.put(EvalOutput.memory("after_generation_$index"))
                    engine.reset()
                }
            } finally { session.close() }
            memory.put(EvalOutput.memory("after_close"))
        } catch (error: Throwable) {
            raw.put("error", "${error.javaClass.name}: ${error.message}")
            throw error
        } finally {
            destination.setWritable(true)
            destination.delete()
            EvalOutput.write(runId, "smk_slm_raw.json", raw)
        }
    }

    /** Collects events live so first-text and finish timestamps reflect native progress. */
    private suspend fun timed(
        engine: LlamaEngine, messages: List<com.example.tp1.inference.ChatMessage>, maxNewTokens: Int, seed: Int, record: JSONObject
    ) {
        val text = StringBuilder()
        val start = EvalOutput.nanos()
        var first: Long? = null
        record.put("t_request_ns", start)
        engine.generate(CHAT_SYSTEM_PROMPT, messages, maxNewTokens, seed).collect { event ->
            when (event) {
                is GenerationEvent.Started -> record.put("input_tokens", event.inputTokens).put("bos_count", event.bosCount)
                    .put("context_tokens", event.contextTokens).put("threads", event.threads)
                is GenerationEvent.Text -> { if (first == null) first = EvalOutput.nanos(); text.append(event.value) }
                is GenerationEvent.Finished -> record.put("t_finish_ns", EvalOutput.nanos()).put("finish_reason", event.reason.name)
                    .put("generated_tokens", event.generatedTokens).put("incomplete_utf8_bytes", event.incompleteUtf8Bytes)
                    .put("detail", event.detail ?: JSONObject.NULL)
            }
        }
        record.put("t_first_text_ns", first ?: JSONObject.NULL).put("text", text.toString())
    }
}
