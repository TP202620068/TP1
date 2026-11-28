package com.example.tp1.eval

import android.content.Intent
import android.net.Uri
import android.provider.DocumentsContract
import androidx.test.platform.app.InstrumentationRegistry
import com.example.tp1.OfflineModelAcquisitionRule
import com.example.tp1.browser.BrowserFolder
import com.example.tp1.browser.DocumentBrowser
import com.example.tp1.extraction.DocumentExtractor
import com.example.tp1.extraction.ExtractedDocument
import com.example.tp1.extraction.ExtractionFailure
import com.example.tp1.extraction.MarkdownChunk
import com.example.tp1.extraction.hex
import com.example.tp1.indexing.DocumentIndexer
import com.example.tp1.indexing.DocumentRetriever
import com.example.tp1.indexing.IndexEmbeddings
import com.example.tp1.indexing.IndexResult
import com.example.tp1.indexing.IndexStore
import com.example.tp1.indexing.RetrievalEmbeddings
import com.example.tp1.indexing.RetrievalResult
import com.example.tp1.inference.EmbeddingSession
import com.example.tp1.inference.ManualInference
import com.example.tp1.inference.Model
import com.example.tp1.inference.ModelManager
import com.example.tp1.sources.SelectedSource
import com.example.tp1.sources.SourceKind
import com.example.tp1.sources.SourceStore
import java.security.MessageDigest
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Rule
import org.junit.Test

/**
 * EXP-ENS: indexes the staged eval corpus through the production path (SourceStore tree grant, DocumentBrowser,
 * DocumentExtractor, DocumentIndexer, IndexStore) and runs R1 with DocumentRetriever. Constructor seams receive the
 * same production functions, only wrapped to record timestamps and the values they return. Nothing is asserted about
 * quality; the PC scripts compute every figure from the exported files.
 */
@ManualInference
class CorpusExportTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext.applicationContext
    private val models = ModelManager(context)

    /** Never downloads: acquisition only re-verifies the provisioned artifact, as production does when it exists. */
    @get:Rule val offline = OfflineModelAcquisitionRule { model ->
        check(models.isAvailable(model)) { "$model is not provisioned; run ModelProvisioningTest first" }
    }

    private fun sha256(bytes: ByteArray) = MessageDigest.getInstance("SHA-256").digest(bytes).hex()
    private fun describe(error: Throwable): JSONObject = JSONObject().put("class", error.javaClass.name)
        .put("message", error.message ?: JSONObject.NULL)
        .put("cause", error.cause?.let(::describe) ?: JSONObject.NULL)

    @Test fun indexCorpusAndExportR1() = runBlocking<Unit> {
        val config = EvalOutput.jsonArgument("tp1.config")
        val runId = config.getString("run_id")
        val k = config.getInt("k")
        val reps = config.getInt("reps")
        val warmup = config.getInt("warmup")
        val expected = config.getJSONArray("units").let { arr -> (0 until arr.length()).map(arr::getJSONObject) }
        val queries = config.getJSONArray("queries").let { arr -> (0 until arr.length()).map(arr::getJSONObject) }
        val memory = JSONArray().put(EvalOutput.memory("baseline"))
        val run = JSONObject().put("run_id", runId).put("model_sha256", models.profile(Model.JinaV5NanoRetrieval).artifact.sha256)
            .put("embedding_dims", EmbeddingSession.DIMENSIONS)
        val sources = SourceStore(context)

        // Clean state: no saved sources and no index database (fresh install).
        val before = sources.restore()
        check(before.sources.isEmpty() && !before.damagedRecords) { "App has saved sources; reinstall before exporting" }
        check(!IndexStore.databaseFile(context).exists()) { "Index database already exists; reinstall before exporting" }

        // Grant the corpus tree exactly as a picker grant would be persisted.
        instrumentation.uiAutomation.adoptShellPermissionIdentity("android.permission.MANAGE_DOCUMENTS")
        val grant = try {
            checkNotNull(context.contentResolver.call(Uri.parse("content://${EvalCorpusProvider.AUTHORITY}"), "eval-corpus-grant", null, null))
        } finally { instrumentation.uiAutomation.dropShellPermissionIdentity() }
        val treeUri = grant.getString("uri")!!
        run.put("provider_files", JSONArray(grant.getStringArrayList("files")!!))
        val flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION
        val source: SelectedSource = sources.add(sources.restore().sources, listOf(treeUri), SourceKind.Tree, flags)
            .sources.single { it.record.uri == treeUri }
        check(source.available) { "Corpus tree grant was not accepted" }
        run.put("source_uri", treeUri)

        try {
            val browser = DocumentBrowser(context.contentResolver)
            val root = browser.root(source)
            val listing = browser.children(source, BrowserFolder(root.uri, root.metadata.name))
            val entries = listing.entries.filter { !it.directory }.sortedBy { it.metadata.name }
            run.put("listing_pending", listing.pending)
            check(entries.map { it.metadata.name } == expected.map { it.getString("file") }) {
                "Provider files ${entries.map { it.metadata.name }} differ from manifest ${expected.map { it.getString("file") }}"
            }

            // (a)(b) Index each document in manifest order, recording extraction, chunking and embedding.
            val documents = JSONArray()
            val captured = mutableMapOf<String, List<MarkdownChunk>>()
            val unitByDocumentId = mutableMapOf<Long, String>()
            for ((index, entry) in entries.withIndex()) {
                val unit = expected[index].getString("unit_id")
                val record = JSONObject().put("unit_id", unit).put("file", entry.metadata.name)
                    .put("manifest_sha256", expected[index].getString("sha256"))
                    .put("provider_document_id", DocumentsContract.getDocumentId(Uri.parse(entry.uri)))
                    .put("document_uri", entry.uri).put("mime_type", entry.metadata.mimeType ?: JSONObject.NULL)
                    .put("size_bytes", entry.metadata.size ?: JSONObject.NULL)
                documents.put(record)
                val embedNs = JSONArray()
                val embedTokens = JSONArray()
                var extracted: ExtractedDocument? = null
                val indexer = DocumentIndexer(context, models,
                    extract = { s, e ->
                        val t0 = EvalOutput.nanos()
                        record.put("t_extract_start_ns", t0)
                        DocumentExtractor(context).extract(s, e).also {
                            record.put("t_extract_end_ns", EvalOutput.nanos())
                            extracted = it
                        }
                    },
                    openEmbeddings = { limit ->
                        val t0 = EvalOutput.nanos()
                        val session = EmbeddingSession.open(models, limit)
                        record.put("t_model_open_ns", EvalOutput.nanos() - t0).put("max_input_tokens", limit)
                        IndexEmbeddings(
                            chunk = { markdown ->
                                val c0 = EvalOutput.nanos()
                                session.chunkDocument(markdown).also {
                                    record.put("t_chunking_ns", EvalOutput.nanos() - c0)
                                    captured[unit] = it
                                }
                            },
                            embed = { text ->
                                val e0 = EvalOutput.nanos()
                                session.embedDocument(text).also {
                                    embedNs.put(EvalOutput.nanos() - e0)
                                    embedTokens.put(captured[unit]?.firstOrNull { c -> c.text == text }?.inputTokens ?: JSONObject.NULL)
                                }
                            },
                            close = {
                                val x0 = EvalOutput.nanos()
                                session.close()
                                record.put("t_model_close_ns", EvalOutput.nanos() - x0)
                            }
                        )
                    })
                memory.put(EvalOutput.memory("before_index_$unit"))
                val t0 = EvalOutput.nanos()
                try {
                    when (val result = indexer.index(source, entry)) {
                        is IndexResult.Complete -> {
                            record.put("status", "indexed").put("document_id", result.documentId)
                                .put("generation", result.generation).put("chunk_count", result.chunks)
                                .put("unchanged", result.unchanged)
                            unitByDocumentId[result.documentId] = unit
                        }
                        IndexResult.Busy -> record.put("status", "busy")
                    }
                } catch (error: CancellationException) { throw error
                } catch (error: Throwable) {
                    record.put("status", "failed").put("error", describe(error))
                    (generateSequence(error) { it.cause }.firstOrNull { it is ExtractionFailure } as ExtractionFailure?)?.let { f ->
                        record.put("failure_code", f.code).put("failure_format", f.format ?: JSONObject.NULL)
                            .put("ocr_pages", JSONArray(f.ocrPages.toList())).put("page_count", f.pageCount)
                    }
                }
                record.put("t_index_total_ns", EvalOutput.nanos() - t0).put("embed_ns", embedNs).put("embed_input_tokens", embedTokens)
                memory.put(EvalOutput.memory("after_index_$unit"))
                extracted?.let { doc ->
                    val bytes = doc.markdown.toByteArray(Charsets.UTF_8)
                    record.put("input_sha256", doc.inputSha256).put("display_name", doc.displayName)
                        .put("markdown_sha256", sha256(bytes)).put("markdown_bytes", bytes.size)
                    EvalOutput.writeText(runId, "canonical_$unit.md", doc.markdown)
                }
            }
            EvalOutput.write(runId, "documents.json", JSONObject().put("run", run).put("documents", documents))

            // Export what IndexStore persisted (not the in-memory capture), with core offsets matched by ordinal and text.
            val fragments = JSONArray()
            val vectorRows = mutableListOf<Triple<String, Long, Pair<Int, FloatArray>>>()
            IndexStore(context).use { store ->
                for ((index, entry) in entries.withIndex()) {
                    val unit = expected[index].getString("unit_id")
                    val snapshot = store.read(source, entry) ?: continue
                    val core = captured[unit].orEmpty()
                    for (chunk in snapshot.chunks) {
                        val match = core.getOrNull(chunk.ordinal)?.takeIf {
                            it.text == chunk.text && it.startByte == chunk.startByte && it.endByte == chunk.endByte
                        }
                        fragments.put(JSONObject().put("unit_id", unit).put("document_id", snapshot.documentId)
                            .put("generation", snapshot.generation).put("ordinal", chunk.ordinal).put("text", chunk.text)
                            .put("input_tokens", chunk.inputTokens).put("start_byte", chunk.startByte).put("end_byte", chunk.endByte)
                            .put("core_start_byte", match?.coreStartByte ?: JSONObject.NULL)
                            .put("core_end_byte", match?.coreEndByte ?: JSONObject.NULL)
                            .put("text_sha256", sha256(chunk.text.toByteArray(Charsets.UTF_8))))
                        vectorRows += Triple(unit, snapshot.documentId, chunk.ordinal to chunk.vector)
                    }
                }
            }
            EvalOutput.write(runId, "fragments.json", JSONObject().put("run_id", runId).put("fragments", fragments))
            EvalOutput.writeStream(runId, "vectors.json") { w ->
                w.write("{\"run_id\":${JSONObject.quote(runId)},\"dims\":${EmbeddingSession.DIMENSIONS},")
                w.write("\"model_sha256\":${JSONObject.quote(run.getString("model_sha256"))},\"float_format\":\"Float.toString (float32)\",\"vectors\":[")
                vectorRows.forEachIndexed { i, (unit, documentId, value) ->
                    if (i > 0) w.write(",")
                    w.write("\n{\"unit_id\":${JSONObject.quote(unit)},\"document_id\":$documentId,\"ordinal\":${value.first},\"vector\":[")
                    value.second.forEachIndexed { j, x -> if (j > 0) w.write(","); w.write(x.toString()) }
                    w.write("]}")
                }
                w.write("\n]}\n")
            }

            // (c)(d) R1 through DocumentRetriever: warm-up (not measured) then measured repetitions per query.
            val retrieval = JSONArray()
            val queryVectors = mutableMapOf<String, FloatArray>()
            for (query in queries) {
                val qid = query.getString("query_id")
                val text = query.getString("texto")
                for (rep in 0 until warmup + reps) {
                    val record = JSONObject().put("query_id", qid).put("rep", rep).put("warmup", rep < warmup).put("k", k)
                    retrieval.put(record)
                    record.put("peak_reset_error", EvalOutput.resetPeakRss() ?: JSONObject.NULL)
                    val mem = JSONArray().put(EvalOutput.memory("q_before"))
                    record.put("memory", mem)
                    val retriever = DocumentRetriever(context, models, openEmbeddings = {
                        record.put("t_open_start_ns", EvalOutput.nanos())
                        val session = EmbeddingSession.open(models)
                        record.put("t_open_end_ns", EvalOutput.nanos())
                        RetrievalEmbeddings(
                            { q ->
                                record.put("t_embed_start_ns", EvalOutput.nanos())
                                session.embedQuery(q).also {
                                    record.put("t_embed_end_ns", EvalOutput.nanos())
                                    mem.put(EvalOutput.memory("q_after_embed"))
                                    queryVectors.putIfAbsent(qid, it.copyOf())
                                }
                            },
                            {
                                record.put("t_close_start_ns", EvalOutput.nanos())
                                session.close()
                                record.put("t_close_end_ns", EvalOutput.nanos())
                            })
                    })
                    record.put("t0_ns", EvalOutput.nanos())
                    try {
                        when (val result = retriever.retrieve(text, k)) {
                            is RetrievalResult.Complete -> {
                                record.put("t_end_ns", EvalOutput.nanos()).put("status", "complete")
                                record.put("results", JSONArray().apply {
                                    result.matches.forEachIndexed { rank, m ->
                                        put(JSONObject().put("rank", rank + 1).put("score", m.score).put("document_id", m.documentId)
                                            .put("unit_id", unitByDocumentId[m.documentId] ?: JSONObject.NULL)
                                            .put("ordinal", m.ordinal).put("generation", m.generation)
                                            .put("start_byte", m.startByte).put("end_byte", m.endByte))
                                    }
                                })
                            }
                            RetrievalResult.Busy -> record.put("t_end_ns", EvalOutput.nanos()).put("status", "busy")
                        }
                    } catch (error: CancellationException) { throw error
                    } catch (error: Throwable) {
                        record.put("t_end_ns", EvalOutput.nanos()).put("status", "failed").put("error", describe(error))
                    }
                    mem.put(EvalOutput.memory("q_after_search"))
                }
            }
            EvalOutput.write(runId, "retrieval_r1.json", JSONObject().put("run_id", runId).put("k", k).put("reps", reps)
                .put("warmup", warmup).put("records", retrieval))
            EvalOutput.writeStream(runId, "query_vectors.json") { w ->
                w.write("{\"run_id\":${JSONObject.quote(runId)},\"dims\":${EmbeddingSession.DIMENSIONS},\"vectors\":[")
                queryVectors.entries.forEachIndexed { i, (qid, v) ->
                    if (i > 0) w.write(",")
                    w.write("\n{\"query_id\":${JSONObject.quote(qid)},\"vector\":[")
                    v.forEachIndexed { j, x -> if (j > 0) w.write(","); w.write(x.toString()) }
                    w.write("]}")
                }
                w.write("\n]}\n")
            }
        } finally {
            memory.put(EvalOutput.memory("end"))
            EvalOutput.write(runId, "memory.json", JSONObject().put("run_id", runId).put("samples", memory))
            // Leave the app clean: removing the source invalidates its index rows and releases the grant.
            sources.remove(sources.restore().sources, treeUri)
        }
    }
}
