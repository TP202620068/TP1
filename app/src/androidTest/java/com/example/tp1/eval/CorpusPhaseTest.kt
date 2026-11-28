package com.example.tp1.eval

import android.content.Intent
import android.database.sqlite.SQLiteDatabase
import android.net.Uri
import android.provider.DocumentsContract
import androidx.test.platform.app.InstrumentationRegistry
import com.example.tp1.OfflineModelAcquisitionRule
import com.example.tp1.browser.BrowserEntry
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
 * EXP-P100 / REC-R1: the CorpusExportTest path split into phases, so a long corpus can be indexed in batches and
 * resumed. Same production path (SourceStore tree grant, DocumentBrowser, DocumentExtractor, DocumentIndexer,
 * IndexStore, DocumentRetriever) and the same timing seams; nothing about quality is asserted.
 *
 * The payload is a JSON file (EvalOutput.jsonConfigFile) with "phase":
 *  - index:  indexes the units of one batch. The first batch needs a fresh install; later batches (and a repeated
 *            batch after a crash) reuse the saved source from state.json. A document already published in IndexStore
 *            comes back from DocumentIndexer as unchanged without new embeddings; one interrupted mid-way is redone.
 *  - status: listing of the index database with SELECT statements only (IndexStore itself is not opened).
 *  - export: fragments.json and vectors.json from IndexStore, with core offsets from core_<unit>.json.
 *  - query:  one REC run: warm-up queries (not measured), then every query once, in its own run directory.
 * Unlike CorpusExportTest, no phase removes the source: that would invalidate the index between phases.
 */
@ManualInference
class CorpusPhaseTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext.applicationContext
    private val models = ModelManager(context)

    @get:Rule val offline = OfflineModelAcquisitionRule { model ->
        check(models.isAvailable(model)) { "$model is not provisioned; run ModelProvisioningTest first" }
    }

    private fun sha256(bytes: ByteArray) = MessageDigest.getInstance("SHA-256").digest(bytes).hex()
    private fun describe(error: Throwable): JSONObject = JSONObject().put("class", error.javaClass.name)
        .put("message", error.message ?: JSONObject.NULL)
        .put("cause", error.cause?.let(::describe) ?: JSONObject.NULL)
    private fun objects(array: JSONArray) = (0 until array.length()).map(array::getJSONObject)
    private fun strings(array: JSONArray) = (0 until array.length()).map(array::getString)

    @Test fun phase() = runBlocking<Unit> {
        val config = EvalOutput.jsonConfigFile()
        when (val phase = config.getString("phase")) {
            "preflight" -> preflight(config)
            "index" -> index(config)
            "status" -> status(config)
            "export" -> export(config)
            "query" -> query(config)
            else -> error("Unknown phase $phase")
        }
    }

    // ---- source and listing -------------------------------------------------------------------------------

    private class Corpus(val source: SelectedSource, val entries: List<BrowserEntry>, val units: List<JSONObject>)

    /** Grants the tree on the first batch (fresh install required); afterwards reuses the source in state.json. */
    private fun corpus(config: JSONObject, state: JSONObject?, grant: Boolean): Corpus {
        val sources = SourceStore(context)
        val units = objects(config.getJSONArray("units"))
        val source = if (state == null) {
            check(grant) { "No state.json for ${config.getString("index_run_id")}; run the first index batch" }
            val before = sources.restore()
            check(before.sources.isEmpty() && !before.damagedRecords) { "App has saved sources; reinstall before the first batch" }
            check(!IndexStore.databaseFile(context).exists()) { "Index database already exists; reinstall before the first batch" }
            instrumentation.uiAutomation.adoptShellPermissionIdentity("android.permission.MANAGE_DOCUMENTS")
            val granted = try {
                checkNotNull(context.contentResolver.call(Uri.parse("content://${EvalCorpusProvider.AUTHORITY}"), "eval-corpus-grant", null, null))
            } finally { instrumentation.uiAutomation.dropShellPermissionIdentity() }
            val treeUri = granted.getString("uri")!!
            // Compare the provider listing before saving anything: a mismatch must not leave a saved source (INC-0015).
            val offered = granted.getStringArrayList("files").orEmpty()
            check(offered == units.map { it.getString("file") }) { "Provider files $offered differ from manifest; nothing saved" }
            val flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION
            sources.add(sources.restore().sources, listOf(treeUri), SourceKind.Tree, flags).sources.single { it.record.uri == treeUri }
        } else {
            val uri = state.getString("source_uri")
            sources.restore().sources.singleOrNull { it.record.uri == uri } ?: error("Saved source $uri not found")
        }
        check(source.available) { "Corpus tree grant is not available" }
        val browser = DocumentBrowser(context.contentResolver)
        val root = browser.root(source)
        val entries = browser.children(source, BrowserFolder(root.uri, root.metadata.name)).entries
            .filter { !it.directory }.sortedBy { it.metadata.name }
        check(entries.map { it.metadata.name } == units.map { it.getString("file") }) {
            "Provider files ${entries.map { it.metadata.name }} differ from manifest ${units.map { it.getString("file") }}"
        }
        return Corpus(source, entries, units)
    }

    private fun saveState(runId: String, state: JSONObject) = EvalOutput.write(runId, "state.json", state)

    // ---- preflight (no grant, no saved source, real index untouched) ------------------------------------------

    /**
     * Checks before the first batch, without effects on the app state: the provider listing and SHA-256 against the
     * manifest (read-only provider call, no URI grant), the provisioned Jina file, a clean app (no saved source, no
     * index database) and that an empty IndexStore opens. The IndexStore probe uses a throw-away file in cacheDir that
     * is deleted afterwards; the real database file is never created. Writes preflight_<n>.json and fails if any
     * check fails.
     */
    private suspend fun preflight(config: JSONObject) {
        val runId = config.getString("index_run_id")
        val units = objects(config.getJSONArray("units"))
        val checks = JSONObject()
        val details = JSONObject()

        instrumentation.uiAutomation.adoptShellPermissionIdentity("android.permission.MANAGE_DOCUMENTS")
        val listing = try {
            checkNotNull(context.contentResolver.call(Uri.parse("content://${EvalCorpusProvider.AUTHORITY}"), "eval-corpus-files", null, null))
        } finally { instrumentation.uiAutomation.dropShellPermissionIdentity() }
        val names = listing.getStringArrayList("files").orEmpty()
        val hashes = listing.getStringArrayList("sha256").orEmpty()
        val expected = units.map { it.getString("file") }
        val hashMismatch = units.zip(hashes).filter { (u, h) -> u.getString("sha256") != h }.map { it.first.getString("unit_id") }
        checks.put("provider_lists_manifest_files", names == expected)
        checks.put("provider_sha256_match_manifest", names == expected && hashMismatch.isEmpty())
        details.put("provider_files", names.size).put("provider_ignored_entries", listing.getInt("ignored_entries"))
            .put("sha256_mismatch", JSONArray(hashMismatch))
            .put("missing", JSONArray(expected - names.toSet())).put("unexpected", JSONArray(names - expected.toSet()))

        val model = Model.JinaV5NanoRetrieval
        val jina = models.location(model)
        val jinaSha = if (jina.isFile) jina.inputStream().use { input ->
            val digest = MessageDigest.getInstance("SHA-256")
            val buffer = ByteArray(1 shl 16)
            while (true) { val n = input.read(buffer); if (n <= 0) break; digest.update(buffer, 0, n) }
            digest.digest().hex()
        } else null
        checks.put("jina_present_and_verified", models.isAvailable(model) && jinaSha == models.profile(model).artifact.sha256)
        details.put("jina_sha256", jinaSha ?: JSONObject.NULL).put("jina_expected_sha256", models.profile(model).artifact.sha256)

        val restored = SourceStore(context).restore()
        checks.put("no_saved_sources", restored.sources.isEmpty() && !restored.damagedRecords)
        checks.put("no_index_database", !IndexStore.databaseFile(context).exists())
        details.put("saved_sources", restored.sources.size)

        val probeDir = java.io.File(context.cacheDir, "eval-preflight")
        val opened = try {
            probeDir.mkdirs()
            IndexStore(context, java.io.File(probeDir, "index.db")).use { true }
        } catch (error: Throwable) {
            details.put("index_store_error", describe(error)); false
        } finally { probeDir.deleteRecursively() }
        checks.put("index_store_opens_empty", opened)
        checks.put("probe_removed", !probeDir.exists())
        checks.put("real_index_untouched", !IndexStore.databaseFile(context).exists())

        val passed = checks.keys().asSequence().all { checks.getBoolean(it) }
        var n = 1
        while (EvalOutput.exists(runId, "preflight_$n.json")) n++
        EvalOutput.write(runId, "preflight_$n.json", JSONObject().put("run_id", runId).put("t_ns", EvalOutput.nanos())
            .put("passed", passed).put("checks", checks).put("details", details))
        check(passed) { "Preflight failed: $checks" }
    }

    // ---- index ------------------------------------------------------------------------------------------------

    private suspend fun index(config: JSONObject) {
        val runId = config.getString("index_run_id")
        val batch = config.getString("batch")
        require(batch.matches(Regex("L[0-9]{2}"))) { "Invalid batch $batch" }
        val batchUnits = strings(config.getJSONArray("batch_units")).toSet()
        val previous = EvalOutput.readJson(runId, "state.json")
        val corpus = corpus(config, previous, grant = true)
        val state = previous ?: JSONObject().put("run_id", runId).put("source_uri", corpus.source.record.uri)
            .put("model_sha256", models.profile(Model.JinaV5NanoRetrieval).artifact.sha256)
            .put("embedding_dims", EmbeddingSession.DIMENSIONS).put("units", JSONObject()).put("attempts", JSONArray())
        val attempt = state.getJSONArray("attempts").length() + 1
        val attemptName = "documents_${batch}_a$attempt.json"
        state.getJSONArray("attempts").put(JSONObject().put("attempt", attempt).put("batch", batch).put("file", attemptName)
            .put("t_start_ns", EvalOutput.nanos()))
        saveState(runId, state)

        val memory = JSONArray().put(EvalOutput.memory("baseline"))
        val documents = JSONArray()
        val unitState = state.getJSONObject("units")
        try {
            for ((index, entry) in corpus.entries.withIndex()) {
                val unit = corpus.units[index].getString("unit_id")
                if (unit !in batchUnits) continue
                val record = JSONObject().put("unit_id", unit).put("batch", batch).put("attempt", attempt)
                    .put("file", entry.metadata.name).put("manifest_sha256", corpus.units[index].getString("sha256"))
                    .put("provider_document_id", DocumentsContract.getDocumentId(Uri.parse(entry.uri)))
                    .put("mime_type", entry.metadata.mimeType ?: JSONObject.NULL).put("size_bytes", entry.metadata.size ?: JSONObject.NULL)
                documents.put(record)
                val embedNs = JSONArray()
                val embedTokens = JSONArray()
                var extracted: ExtractedDocument? = null
                var captured: List<MarkdownChunk>? = null
                val indexer = DocumentIndexer(context, models,
                    extract = { s, e ->
                        record.put("t_extract_start_ns", EvalOutput.nanos())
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
                                    captured = it
                                }
                            },
                            embed = { text ->
                                val e0 = EvalOutput.nanos()
                                session.embedDocument(text).also {
                                    embedNs.put(EvalOutput.nanos() - e0)
                                    embedTokens.put(captured?.firstOrNull { c -> c.text == text }?.inputTokens ?: JSONObject.NULL)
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
                record.put("t_index_start_ns", EvalOutput.nanos())
                val t0 = EvalOutput.nanos()
                try {
                    when (val result = indexer.index(corpus.source, entry)) {
                        is IndexResult.Complete -> {
                            record.put("status", "indexed").put("document_id", result.documentId)
                                .put("generation", result.generation).put("chunk_count", result.chunks)
                                .put("unchanged", result.unchanged)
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
                // Canonical Markdown and core offsets are written only when this attempt extracted and chunked the
                // document; a resumed (unchanged) document keeps the files of the attempt that indexed it.
                extracted?.let { doc ->
                    val bytes = doc.markdown.toByteArray(Charsets.UTF_8)
                    record.put("input_sha256", doc.inputSha256).put("display_name", doc.displayName)
                        .put("markdown_sha256", sha256(bytes)).put("markdown_bytes", bytes.size)
                    EvalOutput.writeText(runId, "canonical_$unit.md", doc.markdown)
                }
                if (record.optString("status") == "indexed" && !record.optBoolean("unchanged")) {
                    val core = JSONArray()
                    captured.orEmpty().forEachIndexed { ordinal, c ->
                        core.put(JSONObject().put("ordinal", ordinal).put("start_byte", c.startByte).put("end_byte", c.endByte)
                            .put("core_start_byte", c.coreStartByte).put("core_end_byte", c.coreEndByte)
                            .put("input_tokens", c.inputTokens).put("text_sha256", sha256(c.text.toByteArray(Charsets.UTF_8))))
                    }
                    EvalOutput.write(runId, "core_$unit.json", JSONObject().put("unit_id", unit)
                        .put("document_id", record.getLong("document_id")).put("generation", record.getString("generation"))
                        .put("chunks", core))
                }
                record.put("canonical_present", EvalOutput.exists(runId, "canonical_$unit.md"))
                    .put("core_present", EvalOutput.exists(runId, "core_$unit.json"))
                unitState.put(unit, JSONObject().put("status", record.optString("status"))
                    .put("document_id", record.opt("document_id") ?: JSONObject.NULL).put("batch", batch).put("attempt", attempt))
                // Checkpoint after every document: a crash loses at most the document in progress.
                EvalOutput.write(runId, attemptName, JSONObject().put("run_id", runId).put("batch", batch)
                    .put("attempt", attempt).put("complete", false).put("documents", documents))
                saveState(runId, state)
            }
        } finally {
            memory.put(EvalOutput.memory("end"))
            EvalOutput.write(runId, "memory_${batch}_a$attempt.json", JSONObject().put("run_id", runId).put("samples", memory))
        }
        EvalOutput.write(runId, attemptName, JSONObject().put("run_id", runId).put("batch", batch)
            .put("attempt", attempt).put("complete", true).put("documents", documents))
        state.getJSONArray("attempts").getJSONObject(attempt - 1).put("t_end_ns", EvalOutput.nanos()).put("complete", true)
        saveState(runId, state)
    }

    // ---- status (read-only) -----------------------------------------------------------------------------------

    private fun storeListing(): JSONObject {
        val file = IndexStore.databaseFile(context)
        val out = JSONObject().put("database_exists", file.exists())
        if (!file.exists()) return out
        // SELECT statements only. IndexStore is not opened because its constructor runs recovery. OPEN_READWRITE so
        // SQLite can attach the WAL index files a read-only connection may be unable to create.
        SQLiteDatabase.openDatabase(file.path, null, SQLiteDatabase.OPEN_READWRITE).use { db ->
            val docs = JSONArray()
            db.rawQuery("SELECT id, source_uri, document_uri, active_generation, invalidated, display_name, input_sha256, " +
                "model_sha256, chunk_count FROM documents ORDER BY id", null).use { c ->
                while (c.moveToNext()) docs.put(JSONObject().put("document_id", c.getLong(0)).put("source_uri", c.getString(1))
                    .put("document_uri", c.getString(2)).put("active_generation", c.getString(3) ?: JSONObject.NULL)
                    .put("invalidated", c.getInt(4)).put("display_name", c.getString(5)).put("input_sha256", c.getString(6))
                    .put("model_sha256", c.getString(7)).put("chunk_count", c.getInt(8)))
            }
            out.put("documents", docs)
            db.rawQuery("SELECT count(*) FROM chunks c JOIN documents d ON d.id = c.document_id " +
                "WHERE d.invalidated = 0 AND c.generation = d.active_generation", null).use { c ->
                c.moveToFirst(); out.put("active_chunks", c.getLong(0))
            }
            db.rawQuery("SELECT count(*) FROM chunks", null).use { c -> c.moveToFirst(); out.put("all_chunk_rows", c.getLong(0)) }
        }
        return out
    }

    private fun status(config: JSONObject) {
        val runId = config.getString("index_run_id")
        val label = config.getString("label")
        require(label.matches(Regex("[a-z0-9_]+"))) { "Invalid label" }
        EvalOutput.write(runId, "status_$label.json", JSONObject().put("run_id", runId).put("label", label)
            .put("t_ns", EvalOutput.nanos()).put("state", EvalOutput.readJson(runId, "state.json") ?: JSONObject.NULL)
            .put("store", storeListing()))
    }

    // ---- export -----------------------------------------------------------------------------------------------

    private fun export(config: JSONObject) {
        val runId = config.getString("index_run_id")
        val state = checkNotNull(EvalOutput.readJson(runId, "state.json")) { "No state.json for $runId" }
        val corpus = corpus(config, state, grant = false)
        val fragments = JSONArray()
        val vectorRows = mutableListOf<Triple<String, Long, Pair<Int, FloatArray>>>()
        val missingCore = JSONArray()
        IndexStore(context).use { store ->
            for ((index, entry) in corpus.entries.withIndex()) {
                val unit = corpus.units[index].getString("unit_id")
                val snapshot = store.read(corpus.source, entry) ?: continue
                val core = EvalOutput.readJson(runId, "core_$unit.json")
                    ?.takeIf { it.getLong("document_id") == snapshot.documentId && it.getString("generation") == snapshot.generation }
                    ?.getJSONArray("chunks")?.let(::objects)?.associateBy { it.getInt("ordinal") }
                if (core == null) missingCore.put(unit)
                for (chunk in snapshot.chunks) {
                    val match = core?.get(chunk.ordinal)?.takeIf {
                        it.getInt("start_byte") == chunk.startByte && it.getInt("end_byte") == chunk.endByte &&
                            it.getString("text_sha256") == sha256(chunk.text.toByteArray(Charsets.UTF_8))
                    }
                    fragments.put(JSONObject().put("unit_id", unit).put("document_id", snapshot.documentId)
                        .put("generation", snapshot.generation).put("ordinal", chunk.ordinal).put("text", chunk.text)
                        .put("input_tokens", chunk.inputTokens).put("start_byte", chunk.startByte).put("end_byte", chunk.endByte)
                        .put("core_start_byte", match?.getInt("core_start_byte") ?: JSONObject.NULL)
                        .put("core_end_byte", match?.getInt("core_end_byte") ?: JSONObject.NULL)
                        .put("text_sha256", sha256(chunk.text.toByteArray(Charsets.UTF_8))))
                    vectorRows += Triple(unit, snapshot.documentId, chunk.ordinal to chunk.vector)
                }
            }
        }
        EvalOutput.write(runId, "fragments.json", JSONObject().put("run_id", runId).put("fragments", fragments))
        EvalOutput.writeStream(runId, "vectors.json") { w ->
            w.write("{\"run_id\":${JSONObject.quote(runId)},\"dims\":${EmbeddingSession.DIMENSIONS},")
            w.write("\"model_sha256\":${JSONObject.quote(state.getString("model_sha256"))},\"float_format\":\"Float.toString (float32)\",\"vectors\":[")
            vectorRows.forEachIndexed { i, (unit, documentId, value) ->
                if (i > 0) w.write(",")
                w.write("\n{\"unit_id\":${JSONObject.quote(unit)},\"document_id\":$documentId,\"ordinal\":${value.first},\"vector\":[")
                value.second.forEachIndexed { j, x -> if (j > 0) w.write(","); w.write(x.toString()) }
                w.write("]}")
            }
            w.write("\n]}\n")
        }
        EvalOutput.write(runId, "export.json", JSONObject().put("run_id", runId).put("t_ns", EvalOutput.nanos())
            .put("fragments", fragments.length()).put("missing_core", missingCore).put("store", storeListing()))
    }

    // ---- query (one REC run) ----------------------------------------------------------------------------------

    private suspend fun query(config: JSONObject) {
        val indexRunId = config.getString("index_run_id")
        val runId = config.getString("rec_run_id")
        val k = config.getInt("k")
        val state = checkNotNull(EvalOutput.readJson(indexRunId, "state.json")) { "No state.json for $indexRunId" }
        val unitByDocumentId = mutableMapOf<Long, String>()
        state.getJSONObject("units").let { units ->
            units.keys().forEach { u -> units.getJSONObject(u).optLong("document_id", -1).takeIf { it >= 0 }?.let { unitByDocumentId[it] = u } }
        }
        val queries = objects(config.getJSONArray("queries"))
        val warmup = strings(config.getJSONArray("warmup_query_ids"))
        val byId = queries.associateBy { it.getString("query_id") }
        val memory = JSONArray().put(EvalOutput.memory("baseline"))
        // Index size next to every REC, to relate latency with the number of searched fragments.
        val store = storeListing()
        val retrieval = JSONArray()
        val queryVectors = mutableMapOf<String, FloatArray>()
        val plan = warmup.map { it to true } + queries.map { it.getString("query_id") to false }
        try {
            for ((position, step) in plan.withIndex()) {
                val (qid, isWarmup) = step
                val text = checkNotNull(byId[qid]) { "Unknown query $qid" }.getString("texto")
                val record = JSONObject().put("query_id", qid).put("position", position).put("warmup", isWarmup).put("k", k)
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
                                if (!isWarmup) queryVectors.putIfAbsent(qid, it.copyOf())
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
            EvalOutput.write(runId, "retrieval_r1.json", JSONObject().put("run_id", runId).put("index_run_id", indexRunId)
                .put("k", k).put("warmup_query_ids", JSONArray(warmup)).put("index_store", store).put("records", retrieval))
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
        }
    }
}
