package com.example.tp1.indexing

import android.content.Intent
import android.app.Application
import android.database.sqlite.SQLiteException
import android.database.sqlite.SQLiteFullException
import android.net.Uri
import android.os.Bundle
import android.os.Looper
import android.provider.DocumentsContract
import android.util.AtomicFile
import androidx.test.platform.app.InstrumentationRegistry
import androidx.lifecycle.SavedStateHandle
import androidx.lifecycle.ViewModelStore
import com.example.tp1.browser.BrowserEntry
import com.example.tp1.browser.DocumentBrowser
import com.example.tp1.OfflineModelAcquisitionRule
import com.example.tp1.extraction.DocumentExtractor
import com.example.tp1.extraction.ExtractionWork
import com.example.tp1.extraction.ExtractedDocument
import com.example.tp1.extraction.ExtractionFailure
import com.example.tp1.extraction.MarkdownChunk
import com.example.tp1.extraction.NativeConversion
import com.example.tp1.extraction.hex
import com.example.tp1.extraction.reportChunkTokens
import com.example.tp1.chat.CHAT_SYSTEM_PROMPT
import com.example.tp1.chat.ChatConnection
import com.example.tp1.chat.ChatPreparation
import com.example.tp1.chat.ChatViewModel
import com.example.tp1.inference.EmbeddingSession
import com.example.tp1.inference.InferenceSession
import com.example.tp1.inference.ManualInference
import com.example.tp1.inference.Model
import com.example.tp1.inference.ModelManager
import com.example.tp1.sources.SelectedSource
import com.example.tp1.sources.SourceKind
import com.example.tp1.sources.SourceStore
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.MessageDigest
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test

class DocumentIndexTest {
    @get:Rule val offlineAcquisition = OfflineModelAcquisitionRule()
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val resolver = context.contentResolver
    private val provider = Uri.parse("content://com.example.tp1.test.documents")
    private val sources = SourceStore(context)
    private val flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION
    private lateinit var source: SelectedSource
    private lateinit var entry: BrowserEntry
    private val selected = mutableSetOf<String>()
    private var markdown = "A warranty lasts two years. 日本語 😀"
    private var opens = 0
    private var embeds = 0
    private var closes = 0
    private var extractions = 0

    private fun fixture(method: String, arg: String? = null, extras: Bundle? = null): Bundle {
        instrumentation.uiAutomation.adoptShellPermissionIdentity("android.permission.MANAGE_DOCUMENTS")
        return try { checkNotNull(resolver.call(provider, method, arg, extras)) }
        finally { instrumentation.uiAutomation.dropShellPermissionIdentity() }
    }

    private fun configure(bytes: ByteArray = "{\\rtf1\\ansi Fixture}".toByteArray(), name: String = "index.rtf"): Uri =
        Uri.parse(fixture("fixture-extraction", extras = Bundle().apply {
            putByteArray("bytes", bytes); putString("name", name); putString("mime", "application/rtf"); putLong("size", -1)
        }).getString("uri"))

    private fun select(uri: Uri, kind: SourceKind = SourceKind.Document): SelectedSource {
        selected += uri.toString()
        return sources.add(sources.restore().sources, listOf(uri.toString()), kind, flags).sources.single { it.record.uri == uri.toString() }
    }

    @Before fun prepare() {
        source = select(configure())
        entry = DocumentBrowser(resolver).root(source)
    }

    @After fun cleanup() {
        for (uri in selected) sources.remove(sources.restore().sources, uri)
        IndexStore.closeCatalogForTests(context)
    }

    private fun vector() = FloatArray(512).apply { this[0] = 1f }
    private fun passage(text: String = markdown) = MarkdownChunk(text, 0, text.toByteArray().size, 0,
        text.toByteArray().size, text.codePointCount(0, text.length), 12)

    private val extractor get() = DocumentExtractor(context) { _, _, output, _ ->
        assertNotEquals(Looper.getMainLooper(), Looper.myLooper())
        output.writeText(markdown, Charsets.UTF_8)
        NativeConversion("ok", "", "rtf", longArrayOf(), 0)
    }

    // Deliberate orchestration stand-in, not a tokenizer or real-model numerical claim.
    private fun indexer(beforeEmbed: suspend () -> Unit = {}, close: suspend () -> Unit = {}, limit: Int = 1024) =
        DocumentIndexer(context, acquireModel = {}, maxInputTokens = limit, extract = { selected, document ->
            extractions++
            configure(markdown.toByteArray(Charsets.UTF_8))
            extractor.extract(selected, document)
        }, openEmbeddings = {
            assertTrue("Extraction files must be gone before model loading", ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
            opens++
            IndexEmbeddings({ text -> if (text.isBlank()) emptyList() else listOf(passage(text)) }, {
                embeds++; beforeEmbed(); vector()
            }, { closes++; close() })
        })

    private fun read() = IndexStore(context).use { it.read(source, entry) }
    private fun complete(result: IndexResult) = result as IndexResult.Complete

    @Test fun persistsOnlyChunkTextVectorsAndNeededIdentityAfterReopen() = runBlocking<Unit> {
        val result = complete(indexer().index(source, entry))
        val file = IndexStore.snapshotFile(context)
        assertTrue(file.isFile)
        assertTrue(file.canonicalPath.startsWith(context.noBackupFilesDir.canonicalPath + "/"))
        assertFalse(file.readBytes().toString(Charsets.ISO_8859_1).contains("A warranty lasts two years."))
        assertFalse(File(context.noBackupFilesDir, "index").exists())
        assertFalse(File(file.path + ".new").exists())
        IndexStore.closeCatalogForTests(context)
        val saved = checkNotNull(read())
        assertEquals(result.documentId, saved.documentId)
        assertEquals(result.generation, saved.generation)
        assertEquals(markdown, saved.chunks.single().text)
        assertEquals(passage().inputTokens, saved.chunks.single().inputTokens)
        assertArrayEquals(vector(), saved.chunks.single().vector, 0f)
        assertEquals(0, saved.chunks.single().startByte)
        assertEquals(markdown.toByteArray().size, saved.chunks.single().endByte)
        assertEquals(1024, saved.identity.maxInputTokens)
        assertEquals("f243c19458bcd8162632b89bfeaf02b077b24c2d812e5ece1b73bd380732ba29", saved.identity.modelSha256)
        assertEquals(MessageDigest.getInstance("SHA-256").digest(markdown.toByteArray()).hex(), saved.identity.inputSha256)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
        assertFalse(File(context.noBackupFilesDir, "extraction-v1").exists())
        IndexStore.withDatabaseForTests(context) { db ->
            db.rawQuery("PRAGMA database_list", null).use {
                while (it.moveToNext()) assertTrue(it.getString(2).isEmpty())
            }
            db.rawQuery("PRAGMA temp_store", null).use { assertTrue(it.moveToFirst()); assertEquals(2, it.getInt(0)) }
            db.rawQuery("PRAGMA foreign_key_check", null).use { assertFalse(it.moveToFirst()) }
            db.rawQuery("SELECT * FROM documents LIMIT 0", null).use {
                assertFalse(it.columnNames.any { name -> "recipe" in name || "markdown" in name || "fingerprint" in name })
            }
            db.rawQuery("SELECT * FROM chunks LIMIT 0", null).use {
                assertTrue("start_byte" in it.columnNames && "end_byte" in it.columnNames)
                assertFalse(it.columnNames.any { name -> "core" in name })
            }
        }
        assertEquals(1, closes)
    }

    @Test fun snapshotReuseAndUnchangedRefreshAvoidExtractionAndModelWork() = runBlocking<Unit> {
        val indexer = indexer()
        val first = complete(indexer.index(source, entry))
        assertTrue(complete(indexer.index(source, entry)).unchanged)
        val refreshed = complete(indexer.index(source, entry, refresh = true))
        assertTrue(refreshed.unchanged)
        assertEquals(first.generation, refreshed.generation)
        assertEquals(1, opens)
        assertEquals(1, embeds)
        assertEquals(2, extractions)
    }

    @Test fun changedMarkdownAndProcessingSettingsReplaceWithoutChangingDocumentId() = runBlocking<Unit> {
        val indexer = indexer()
        val first = complete(indexer.index(source, entry))
        markdown = "Replacement text with different content."
        val second = complete(indexer.index(source, entry, refresh = true))
        assertEquals(first.documentId, second.documentId)
        assertNotEquals(first.generation, second.generation)
        assertEquals(markdown, read()!!.chunks.single().text)
        val changedLimit = complete(indexer(limit = 64).index(source, entry))
        assertFalse(changedLimit.unchanged)
        assertEquals(64, read()!!.identity.maxInputTokens)
    }

    @Test fun differentModelChecksumIsNotReused() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        IndexStore.withDatabaseForTests(context) { db ->
            db.execSQL("UPDATE documents SET model_sha256=? WHERE id=?", arrayOf<Any>("a".repeat(64), old.documentId))
        }
        val replaced = complete(indexer().index(source, entry))
        assertFalse(replaced.unchanged)
        assertNotEquals(old.generation, replaced.generation)
        assertEquals(2, embeds)
    }

    @Test fun successfulEmptyReplacesOldChunksButExtractionFailureDoesNot() = runBlocking<Unit> {
        val first = complete(indexer().index(source, entry))
        val failed = DocumentIndexer(context, acquireModel = {}, extract = { _, _ -> throw ExtractionFailure("needsOcr", "Synthetic failure") })
        try { failed.index(source, entry, refresh = true); fail("Extraction failure ignored") }
        catch (error: ExtractionFailure) { assertEquals("needsOcr", error.code) }
        assertEquals(first.generation, read()!!.generation)
        markdown = " \n"
        val empty = complete(indexer().index(source, entry, refresh = true))
        assertEquals(0, empty.chunks)
        assertTrue(read()!!.chunks.isEmpty())
        assertNotEquals(first.generation, empty.generation)
        assertTrue(complete(indexer().index(source, entry)).unchanged)
        assertEquals(2, opens)
    }

    @Test fun nativeFailureAndCancelledReplacementPreserveOldGenerationAndClose() = runBlocking<Unit> {
        val previous = complete(indexer().index(source, entry))
        markdown = "Changed native failure fixture"
        try { indexer(beforeEmbed = { throw IOException("Synthetic native failure") }).index(source, entry, true); fail("Failure ignored") }
        catch (_: IOException) { }
        assertEquals(previous.generation, read()!!.generation)
        val entered = CompletableDeferred<Unit>()
        val blocked = CompletableDeferred<Unit>()
        val pending = async(Dispatchers.IO) {
            indexer(beforeEmbed = { entered.complete(Unit); blocked.await() }).index(source, entry, refresh = true)
        }
        withTimeout(5_000) { entered.await() }
        pending.cancelAndJoin()
        assertEquals(previous.generation, read()!!.generation)
        assertEquals(opens, closes)
    }

    @Test fun cancellationAfterCommitWaitsForCloseAndDoesNotErasePublishedGeneration() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        markdown = "Committed replacement"
        val closing = CompletableDeferred<Unit>()
        val release = CompletableDeferred<Unit>()
        val pending = async(Dispatchers.IO) {
            indexer(close = { closing.complete(Unit); release.await() }).index(source, entry, true)
        }
        try {
            withTimeout(5_000) { closing.await() }
            assertNotEquals(old.generation, read()!!.generation)
            pending.cancel()
            assertFalse(pending.isCompleted)
        } finally {
            release.complete(Unit)
            pending.cancelAndJoin()
        }
        assertEquals(markdown, read()!!.chunks.single().text)
    }

    @Test fun oldGenerationRemainsVisibleWhileCandidateIsStagedAndAcrossAnotherOpen() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        IndexStore(context).use { store ->
            val ticket = store.request(source, entry)
            val candidate = store.stage(ticket)
            store.append(candidate, 0, passage("Hidden candidate"), vector(), 1024)
            assertEquals(old.generation, read()!!.generation)
            store.publish(candidate, read()!!.identity, 1, currentCoroutineContext())
            store.discard(candidate)
            assertEquals("Hidden candidate", read()!!.chunks.single().text)
        }
    }

    @Test fun abandonedUnpublishedRowsAreRecoveredOnReopen() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        val store = IndexStore(context)
        val candidate = store.stage(store.request(source, entry))
        store.append(candidate, 0, passage("Abandoned candidate"), vector(), 1024)
        store.close()
        IndexStore.closeCatalogForTests(context)
        assertEquals(old.generation, read()!!.generation)
        IndexStore.withDatabaseForTests(context) { db ->
            db.rawQuery("SELECT count(*) FROM chunks WHERE generation=?", arrayOf(candidate.generation)).use {
                assertTrue(it.moveToFirst()); assertEquals(0, it.getInt(0))
            }
        }
    }

    @Test fun newerRequestPreventsDelayedPublication() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        markdown = "New request fixture"
        val entered = CompletableDeferred<Unit>()
        val release = CompletableDeferred<Unit>()
        val pending = async(Dispatchers.IO) { indexer(beforeEmbed = { entered.complete(Unit); release.await() }).index(source, entry, true) }
        withTimeout(5_000) { entered.await() }
        IndexStore(context).use { it.request(source, entry) }
        release.complete(Unit)
        try { pending.await(); fail("Stale request published") } catch (_: CancellationException) { }
        assertEquals(old.generation, read()!!.generation)
    }

    @Test fun standaloneExtractionDoesNotPublishOrChangeTheIndexedSnapshot() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        markdown = "Superseding Markdown"
        assertEquals(markdown, extractor.extract(source, entry).markdown)
        assertEquals(old.generation, read()!!.generation)
        assertTrue(complete(indexer().index(source, entry)).unchanged)
        assertFalse(complete(indexer().index(source, entry, refresh = true)).unchanged)
    }

    @Test fun invalidMetadataAndSelectionFailBeforeModelOpen() = runBlocking<Unit> {
        val invalid = DocumentIndexer(context, acquireModel = {}, extract = { _, _ -> ExtractedDocument(markdown, "fixture", "invalid-hash") },
            openEmbeddings = { opens++; error("Invalid metadata reached model loading") })
        try { invalid.index(source, entry); fail("Invalid metadata accepted") } catch (_: IllegalArgumentException) { }
        assertEquals(0, opens)
        for (bad in listOf(entry.copy(uri = entry.uri + "-sibling"), entry.copy(sourceUri = "content://other"), entry.copy(directory = true))) {
            try { indexer().index(source, bad); fail("Invalid selection accepted") } catch (_: SecurityException) { }
        }
    }

    @Test fun revokedAccessDeniesCachedReadAndPublication() = runBlocking<Unit> {
        indexer().index(source, entry)
        markdown = "Revocation fixture"
        try {
            indexer(beforeEmbed = { fixture("fixture-extraction-revoke") }).index(source, entry, true)
            fail("Revoked result published")
        } catch (_: SecurityException) { }
        assertThrows(SecurityException::class.java) { read() }
    }

    @Test fun removalAndReaddCannotReviveActiveOrPendingRows() = runBlocking<Unit> {
        indexer().index(source, entry)
        markdown = "Removed pending fixture"
        val entered = CompletableDeferred<Unit>()
        val release = CompletableDeferred<Unit>()
        val pending = async(Dispatchers.IO) { indexer(beforeEmbed = { entered.complete(Unit); release.await() }).index(source, entry, true) }
        withTimeout(5_000) { entered.await() }
        sources.remove(sources.restore().sources, source.record.uri)
        assertThrows(SecurityException::class.java) { read() }
        source = select(configure())
        entry = DocumentBrowser(resolver).root(source)
        release.complete(Unit)
        try { pending.await(); fail("Removed result published") } catch (_: CancellationException) { }
        assertNull(read())
        assertFalse(complete(indexer().index(source, entry)).unchanged)
    }

    @Test fun durableRemovalSurvivesCatalogReloadAndSameUriReadd() = runBlocking<Unit> {
        indexer().index(source, entry)
        sources.remove(sources.restore().sources, source.record.uri)
        IndexStore.closeCatalogForTests(context)
        source = selectWithoutRestore(configure())
        entry = DocumentBrowser(resolver).root(source)
        assertNull(read())
    }

    @Test fun failedInvalidationKeepsSavedMembershipAndReadGrant() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        val temporary = File(IndexStore.snapshotFile(context).path + ".new")
        assertTrue(temporary.mkdir())
        try {
            assertThrows(IndexStorageFailure::class.java) { sources.remove(sources.restore().sources, source.record.uri) }
            assertTrue(sources.restore().sources.any { it.record.uri == source.record.uri })
            assertTrue(resolver.persistedUriPermissions.any { it.isReadPermission && it.uri.toString() == source.record.uri })
            assertEquals(old.generation, read()!!.generation)
        } finally { assertTrue(temporary.delete()) }
        IndexStore.closeCatalogForTests(context)
        assertEquals(old.generation, read()!!.generation)
    }

    @Test fun interruptedRemovalCannotReuseIndexedTextWhenUnknownRecordsSkipRecovery() = runBlocking<Unit> {
        indexer().index(source, entry)
        val interrupted = AssertionError("Synthetic process death after source-record commit")
        val storage = object : AtomicFile(File(context.filesDir, "sources.json")) {
            override fun finishWrite(stream: FileOutputStream?) {
                super.finishWrite(stream)
                // Bypass exception cleanup, as if the process died immediately after committing.
                throw interrupted
            }
        }
        val store = SourceStore(context, storage = storage)
        val existing = store.restore().sources
        assertSame(interrupted, assertThrows(AssertionError::class.java) { store.remove(existing, source.record.uri) })
        source = selectWithoutRestore(configure())
        entry = DocumentBrowser(resolver).root(source)
        assertNull(read())
        markdown = "Fresh Markdown after interrupted removal"
        assertFalse(complete(indexer().index(source, entry)).unchanged)
        assertEquals(markdown, read()!!.chunks.single().text)
    }

    private fun selectWithoutRestore(uri: Uri): SelectedSource {
        val store = SourceStore(context)
        // Unknown records deliberately prevent source pruning, as in a future-schema restore.
        val records = File(context.filesDir, "sources.json")
        val array = org.json.JSONArray(records.readText()).put(org.json.JSONObject().put("future", "index-fixture"))
        records.writeText(array.toString())
        try { return store.add(store.restore().sources, listOf(uri.toString()), SourceKind.Document, flags).sources.single { it.record.uri == uri.toString() } }
        finally {
            val saved = org.json.JSONArray(records.readText())
            val clean = org.json.JSONArray()
            for (i in 0 until saved.length()) if ((saved.optJSONObject(i)?.optString("future")) != "index-fixture") clean.put(saved.get(i))
            records.writeText(clean.toString())
        }
    }

    @Test fun independentlySelectedOverlappingSourcesKeepIdenticalContentSeparate() = runBlocking<Unit> {
        val first = complete(indexer().index(source, entry))
        val treeUri = Uri.parse(fixture("fixture-authorize").getString("uri"))
        val tree = select(treeUri, SourceKind.Tree)
        val child = entry.copy(sourceUri = tree.record.uri,
            uri = DocumentsContract.buildDocumentUriUsingTree(treeUri, "extract").toString())
        val second = complete(indexer().index(tree, child))
        assertNotEquals(first.documentId, second.documentId)
        assertEquals(read()!!.identity.inputSha256, IndexStore(context).use { it.read(tree, child) }!!.identity.inputSha256)
        sources.remove(sources.restore().sources, source.record.uri)
        assertEquals(second.generation, IndexStore(context).use { it.read(tree, child) }!!.generation)
    }

    @Test fun schemaConstraintsAndCorruptVectorReadsFail() = runBlocking<Unit> {
        indexer().index(source, entry)
        IndexStore.withDatabaseForTests(context) { db ->
            assertThrows(SQLiteException::class.java) { db.execSQL("INSERT INTO documents(source_uri,document_uri) VALUES(?,?)", arrayOf(source.record.uri, entry.uri)) }
            assertThrows(SQLiteException::class.java) { db.execSQL("INSERT INTO chunks SELECT * FROM chunks LIMIT 1") }
            assertThrows(SQLiteException::class.java) { db.execSQL("UPDATE chunks SET vector=?", arrayOf(byteArrayOf(0))) }
            assertThrows(SQLiteException::class.java) { db.execSQL("UPDATE chunks SET document_id=-1") }
            assertThrows(SQLiteException::class.java) { db.execSQL("UPDATE chunks SET start_byte=-1") }
            assertThrows(SQLiteException::class.java) { db.execSQL("UPDATE chunks SET end_byte=end_byte+1") }
            val corrupt = ByteBuffer.allocate(2048).order(ByteOrder.LITTLE_ENDIAN).putFloat(Float.NaN).array()
            db.execSQL("UPDATE chunks SET vector=? WHERE document_id=?", arrayOf(corrupt, read()!!.documentId))
        }
        assertThrows(IOException::class.java) { read() }
        try { indexer().index(source, entry); fail("Corrupt active vector reused") } catch (_: IOException) { }
        assertEquals(1, opens)
    }

    @Test fun databaseFailureAndCancellationBeforeCommitRollBackButAfterCommitKeepsPublication() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        IndexStore(context).use { store ->
            val candidate = store.stage(store.request(source, entry))
            store.append(candidate, 0, passage("Replacement"), vector(), 1024)
            val cancelled = kotlinx.coroutines.Job().apply { cancel() }
            assertThrows(CancellationException::class.java) {
                store.publish(candidate, read()!!.identity, 1, cancelled)
            }
            assertEquals(old.generation, read()!!.generation)
            IndexStore.withDatabaseForTests(context) { db ->
                db.execSQL("CREATE TRIGGER fail_publish BEFORE UPDATE OF active_generation ON documents BEGIN SELECT RAISE(ABORT, 'fixture'); END")
                try {
                    assertThrows(SQLiteException::class.java) { store.publish(candidate, read()!!.identity, 1, kotlin.coroutines.EmptyCoroutineContext) }
                } finally { db.execSQL("DROP TRIGGER fail_publish") }
            }
            assertEquals(old.generation, read()!!.generation)
            store.publish(candidate, read()!!.identity, 1, currentCoroutineContext())
            cancelled.cancel()
            store.discard(candidate)
            assertEquals(candidate.generation, read()!!.generation)
        }
    }

    @Test fun oversizedSnapshotPreservesPublishedGenerationAndAllowsSmallerReplacement() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        val identity = checkNotNull(read()).identity
        val file = IndexStore.snapshotFile(context)
        val original = file.readBytes()
        val large = passage("x".repeat(60 * 1024))
        val vector = vector()
        val coroutine = currentCoroutineContext()
        IndexStore(context).use { store ->
            val candidate = store.stage(store.request(source, entry))
            repeat(540) { store.append(candidate, it, large, vector, identity.maxInputTokens) }
            assertThrows(IndexCapacityFailure::class.java) {
                store.publish(candidate, identity, 540, coroutine)
            }
            store.discard(candidate)
        }
        assertArrayEquals(original, file.readBytes())
        assertFalse(File(file.path + ".new").exists())
        IndexStore.closeCatalogForTests(context)
        assertEquals(old.generation, checkNotNull(read()).generation)

        markdown = "Replacement that fits"
        val replacement = complete(indexer().index(source, entry, refresh = true))
        assertNotEquals(old.generation, replacement.generation)
        IndexStore.closeCatalogForTests(context)
        assertEquals(markdown, checkNotNull(read()).chunks.single().text)
    }

    @Test fun inMemoryCatalogFullReportsCapacityAndPreservesPublishedGeneration() = runBlocking<Unit> {
        val old = complete(indexer().index(source, entry))
        IndexStore(context).use { store ->
            val candidate = store.stage(store.request(source, entry))
            IndexStore.withDatabaseForTests(context) { db ->
                val maximum = db.maximumSize
                db.setMaximumSize(1)
                try {
                    val failure = assertThrows(IndexCapacityFailure::class.java) {
                        store.append(candidate, 0, passage("x".repeat(60 * 1024)), vector(), 1024)
                    }
                    assertTrue(failure.cause is SQLiteFullException)
                } finally { db.setMaximumSize(maximum) }
            }
            store.discard(candidate)
        }
        assertEquals(old.generation, checkNotNull(read()).generation)
    }

    @Test @ManualInference fun authorizedAnyDocRtfThroughProductionChunkerAndPinnedJinaPersistsAfterReopen() = runBlocking<Unit> {
        val models = ModelManager(context)
        val owners = ViewModelStore()
        val chat = withContext(Dispatchers.Main) {
            ChatViewModel(context.applicationContext as Application, SavedStateHandle(), {}, {
                val loaded = InferenceSession.open(models, Model.Test, CHAT_SYSTEM_PROMPT)
                ChatConnection(loaded::prepare, loaded::stream, loaded::cancel, loaded::closeAsync, loaded::countPassageTokens)
            }).also { owners.put("chat", it); it.setForeground(true); it.setSelected(true) }
        }
        try {
            withTimeout(120_000) {
                while (chat.state.value.preparation != ChatPreparation.Ready) {
                    assertNotEquals(ChatPreparation.Error, chat.state.value.preparation)
                    delay(25)
                }
            }
            withContext(Dispatchers.Main) { chat.setSelected(false); chat.editDraft("Retained draft") }
            val available = ExtractionWork.permit.tryLock()
            if (available) ExtractionWork.permit.unlock()
            assertFalse(available)
            val rtf = "{\\rtf1\\ansi " + "The laptop warranty lasts two years. Keep the receipt for repairs.\\par ".repeat(30) + "}"
            configure(rtf.toByteArray())
            var extracted: ExtractedDocument? = null
            val result = complete(DocumentIndexer(context, extract = { selected, document ->
                DocumentExtractor(context).extract(selected, document).also { extracted = it }
            }).index(source, entry, refresh = true))
            val saved = checkNotNull(read())
            assertTrue(saved.chunks.size > 1)
            assertEquals(result.chunks, saved.chunks.size)
            assertEquals(ChatPreparation.Unprepared, chat.state.value.preparation)
            assertEquals("Retained draft", chat.state.value.draft)
            val markdown = checkNotNull(extracted).markdown
            assertTrue(markdown.contains("warranty"))
            assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
            val session = EmbeddingSession.open(models)
            try {
                val expected = session.chunkDocument(markdown)
                assertEquals(expected.map { it.text }, saved.chunks.map { it.text })
                assertEquals(expected.map { it.inputTokens }, saved.chunks.map { it.inputTokens })
                reportChunkTokens("anydoc-rtf", markdown, expected, session)
                for (chunk in saved.chunks) {
                    assertEquals(chunk.inputTokens, session.countDocumentTokens(chunk.text))
                    assertTrue(chunk.inputTokens <= session.maxInputTokens)
                    assertEquals(512, chunk.vector.size)
                    assertEquals(1.0, chunk.vector.sumOf { it.toDouble() * it }, 1e-5)
                    assertArrayEquals(session.embedDocument(chunk.text), chunk.vector, 0f)
                }
            } finally { session.close() }
            assertTrue(complete(DocumentIndexer(context).index(source, entry)).unchanged)
        } finally { withContext(Dispatchers.Main) { owners.clear() } }
    }
}
