package com.example.tp1.extraction

import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.pdf.PdfDocument
import android.media.ExifInterface
import android.media.Image
import android.net.Uri
import android.os.Bundle
import android.provider.DocumentsContract.Document
import android.util.AtomicFile
import androidx.test.platform.app.InstrumentationRegistry
import com.example.tp1.browser.BrowserEntry
import com.example.tp1.browser.DocumentBrowser
import com.example.tp1.sources.SelectedSource
import com.example.tp1.sources.SourceKind
import com.example.tp1.sources.SourceStore
import com.google.android.gms.common.Feature
import com.google.android.gms.tasks.CancellationTokenSource
import com.google.android.gms.tasks.Task
import com.google.android.gms.tasks.TaskCompletionSource
import com.google.android.odml.image.MlImage
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.text.Text
import com.google.mlkit.vision.text.TextRecognizer
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileInputStream
import java.io.FileNotFoundException
import java.io.FileOutputStream
import java.io.IOException
import java.nio.ByteBuffer
import java.security.MessageDigest
import java.util.Base64
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONArray
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test

class DocumentExtractorTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val provider = Uri.parse("content://com.example.tp1.test.documents")
    private val resolver = context.contentResolver
    private val flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION
    private val store = SourceStore(context)
    private lateinit var source: SelectedSource
    private lateinit var entry: BrowserEntry

    private fun fixtureCall(method: String, extras: Bundle? = null): Bundle {
        instrumentation.uiAutomation.adoptShellPermissionIdentity("android.permission.MANAGE_DOCUMENTS")
        return try {
            checkNotNull(resolver.call(provider, method, null, extras))
        } finally { instrumentation.uiAutomation.dropShellPermissionIdentity() }
    }

    private fun configure(bytes: ByteArray = "name,value\nTP1,fixture\n".toByteArray(), name: String = "fixture.csv",
                          mime: String? = "text/csv", size: Long = -1, slow: Boolean = false): Uri {
        val result = fixtureCall("fixture-extraction", Bundle().apply {
            putByteArray("bytes", bytes)
            putString("name", name)
            putString("mime", mime)
            putLong("size", size)
            putBoolean("slow", slow)
        })
        return Uri.parse(result.getString("uri"))
    }

    private fun select(uri: Uri) {
        val existing = store.restore().sources
        source = store.add(existing, listOf(uri.toString()), SourceKind.Document, flags).sources.single { it.record.uri == uri.toString() }
        entry = DocumentBrowser(resolver).root(source)
    }

    @Before fun prepare() { select(configure()) }

    @After fun cleanup() {
        if (::source.isInitialized) store.remove(store.restore().sources, source.record.uri)
    }

    private fun success(output: File, text: String = "Completed Markdown") = NativeConversion("ok", "", "csv", longArrayOf(), 0).also {
        output.writeText(text, Charsets.UTF_8)
    }

    private suspend fun failure(block: suspend () -> Unit): ExtractionFailure {
        try { block() } catch (error: ExtractionFailure) { return error }
        error("Expected extraction failure")
    }

    @Test fun bundledOcrReadsSpanishStillImagesRegardlessOfProviderMetadata() = runBlocking {
        val extractor = DocumentExtractor(context) { _, _, _, _ -> error("Image reached AnyDoc") }
        val image = spanishOcrBitmap()
        try {
            val webp = image.encodeOcrFixture(Bitmap.CompressFormat.WEBP_LOSSLESS)
            val rotated = orientedJpeg(image, Matrix().apply { setRotate(270f) }, ExifInterface.ORIENTATION_ROTATE_90)
            val mirrored = orientedJpeg(image, Matrix().apply { setScale(-1f, 1f) }, ExifInterface.ORIENTATION_FLIP_HORIZONTAL)
            val sampledPng = Bitmap.createBitmap(4000, 2100, Bitmap.Config.ARGB_8888).let {
                try {
                    Canvas(it).apply { drawColor(Color.WHITE); drawBitmap(image, 0f, 0f, null) }
                    it.encodeOcrFixture(Bitmap.CompressFormat.PNG)
                } finally { it.recycle() }
            }
            val fixtures = listOf(
                Triple("no-extension", null, sampledPng),
                Triple("wrong.pdf", "application/pdf", webp),
                Triple("rotated.jpg", "image/jpeg", rotated),
                Triple("mirrored.jpg", "image/jpeg", mirrored)
            )
            for ((name, mime, bytes) in fixtures) {
                configure(bytes, name, mime)
                val extracted = extractor.extract(source, entry)
                assertTrue(name, extracted.markdown.contains("Mañana vence la factura", ignoreCase = true))
                assertTrue(name, extracted.markdown.contains("47826 soles", ignoreCase = true))
                assertEquals(name, extracted.displayName)
                assertEquals(MessageDigest.getInstance("SHA-256").digest(bytes).hex(), extracted.inputSha256)
                assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
            }
        } finally { image.recycle() }
    }

    @Test fun blankImagesAndDecodeErrorsAreDifferentAndLeaveNoStaging() = runBlocking {
        configure(spanishOcrPng(blank = true), "blank.png")
        assertEquals(OCR_EMPTY, failure { DocumentExtractor(context).extract(source, entry) }.code)
        val oversized = Bitmap.createBitmap(8193, 32, Bitmap.Config.ARGB_8888).let {
            try { it.encodeOcrFixture(Bitmap.CompressFormat.PNG) } finally { it.recycle() }
        }
        val badImages = listOf(
            byteArrayOf(-1, -40, -1),
            spanishOcrPng().let { it.copyOf(it.size / 2) },
            oversized,
            // Two-frame WebP and APNG fixtures.
            Base64.getDecoder().decode("UklGRoQAAABXRUJQVlA4WAoAAAACAAAAAQAAAQAAQU5JTQYAAAD/////AABBTk1GKgAAAAAAAAAAAAEAAAEAAGQAAABWUDhMEQAAAC8BQAAAB9D//ve//4GI6H8AAEFOTUYmAAAAAAAAAAAAAQAAAQAAZAAAAFZQOEwOAAAALwFAAAAHEBH9D0RE/wM="),
            Base64.getDecoder().decode("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAACGFjVEwAAAACAAAAAPONk3AAAAAaZmNUTAAAAAAAAAACAAAAAgAAAAAAAAAAAAEACgAA6FTcAAAAAA5JREFUeJxj+P+f4f9/AAv6A/3gJYoQAAAAGmZjVEwAAAABAAAAAgAAAAIAAAAAAAAAAAABAAoAAHMnNtQAAAAPZmRBVAAAAAJ4nGNgAAEAAAYAAXgtqlcAAAAASUVORK5CYII=")
        )
        for (bytes in badImages) {
            configure(bytes, "bad-image")
            val extractor = DocumentExtractor(context, openRecognizer = { throw AssertionError("Bad image reached OCR") }) {
                _, _, _, _ -> throw AssertionError("Bad image reached AnyDoc")
            }
            assertEquals(OCR_ERROR, failure { extractor.extract(source, entry) }.code)
            assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
        }
        configure(spanishOcrPng())
        val output = TaskCompletionSource<Text>().apply { setResult(Text("ñ", emptyList<Text.TextBlock>())) }
        val extractor = DocumentExtractor(context, ExtractionLimits(outputBytes = 1), openRecognizer = { GatedRecognizer(output) })
        assertEquals(OCR_ERROR, failure { extractor.extract(source, entry) }.code)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun cancellationAndRemovalKeepOcrResourcesUntilTheTaskTerminates() = runBlocking {
        for (removeSource in listOf(false, true)) {
            select(configure(spanishOcrPng()))
            val task = TaskCompletionSource<Text>()
            val recognizer = GatedRecognizer(task)
            val extractor = DocumentExtractor(context, openRecognizer = { recognizer })
            val pending = async(Dispatchers.IO) { extractor.extract(source, entry) }
            try {
                val bitmap = withTimeout(5_000) { recognizer.submitted.await() }
                if (removeSource) {
                    store.remove(store.restore().sources, source.record.uri)
                    select(configure())
                } else pending.cancel()
                assertNull(withTimeoutOrNull(150) { pending.join() })
                assertFalse(bitmap.isRecycled)
                assertFalse(recognizer.closed.get())
                assertTrue(ExtractionWork.permit.isLocked)
                assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().any { File(it, "input").isFile })
                if (removeSource) task.setResult(Text("Must not be returned", emptyList<Text.TextBlock>()))
                else task.setException(IOException("Recognition failed after cancellation"))
                assertNull(try { withTimeout(5_000) { pending.await() } }
                    catch (error: CancellationException) {
                        assertTrue(pending.isCompleted)
                        null
                    })
                assertTrue(recognizer.closed.get())
                assertTrue(bitmap.isRecycled)
                assertFalse(ExtractionWork.permit.isLocked)
                assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
            } finally {
                task.trySetException(IOException("Test finished"))
                pending.cancelAndJoin()
            }
        }
    }

    @Test fun independentlyCancelledRecognizerIsAnOcrError() = runBlocking {
        configure(spanishOcrPng())
        val cancellation = CancellationTokenSource()
        val recognizer = GatedRecognizer(TaskCompletionSource(cancellation.token))
        val extractor = DocumentExtractor(context, openRecognizer = { recognizer })
        val result = async(Dispatchers.IO) { failure { extractor.extract(source, entry) } }
        val bitmap = try { withTimeout(5_000) { recognizer.submitted.await() } }
        finally { cancellation.cancel() }
        assertEquals(OCR_ERROR, withTimeout(5_000) { result.await() }.code)
        assertTrue(recognizer.closed.get())
        assertTrue(bitmap.isRecycled)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    private fun orientedJpeg(image: Bitmap, transform: Matrix, orientation: Int): ByteArray {
        val encoded = Bitmap.createBitmap(image, 0, 0, image.width, image.height, transform, true)
        val file = File.createTempFile("ocr-exif", ".jpg", context.cacheDir)
        return try {
            file.writeBytes(encoded.encodeOcrFixture(Bitmap.CompressFormat.JPEG))
            ExifInterface(file.absolutePath).apply {
                setAttribute(ExifInterface.TAG_ORIENTATION, orientation.toString())
                saveAttributes()
            }
            file.readBytes()
        } finally { file.delete(); encoded.recycle() }
    }

    private class GatedRecognizer(private val completion: TaskCompletionSource<Text>) : TextRecognizer {
        val submitted = CompletableDeferred<Bitmap>()
        val closed = AtomicBoolean(false)

        override fun process(image: InputImage): Task<Text> {
            submitted.complete(checkNotNull(image.bitmapInternal))
            return completion.task
        }

        override fun process(image: MlImage): Task<Text> = error("Expected bitmap input")
        override fun process(image: Bitmap, rotationDegrees: Int): Task<Text> = error("Expected InputImage")
        override fun process(image: Image, rotationDegrees: Int): Task<Text> = error("Expected InputImage")
        override fun process(image: Image, rotationDegrees: Int, matrix: Matrix): Task<Text> = error("Expected InputImage")
        override fun process(buffer: ByteBuffer, width: Int, height: Int, rotationDegrees: Int, format: Int): Task<Text> =
            error("Expected InputImage")
        override fun getDetectorType(): Int = error("Detector type not used")
        override fun getOptionalFeatures(): Array<Feature> = emptyArray()
        override fun close() { closed.set(true) }
    }

    @Test fun nativeCsvOfficeAndTextPdfReturnReadableUnicodeAndInputIdentityWithoutFiles() = runBlocking<Unit> {
        val extractor = DocumentExtractor(context)
        for ((name, expected) in listOf("sample.csv" to "日本語", "sample.rtf" to "TP1 office fixture")) {
            val bytes = instrumentation.context.assets.open("extraction/$name").use { it.readBytes() }
            configure(bytes, name)
            val extracted = extractor.extract(source, entry)
            assertTrue(extracted.markdown.contains(expected))
            assertEquals(MessageDigest.getInstance("SHA-256").digest(bytes).hex(), extracted.inputSha256)
            assertEquals(name, extracted.displayName)
            assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
        }
        val pdf = PdfDocument()
        val bytes = try {
            val page = pdf.startPage(PdfDocument.PageInfo.Builder(300, 300, 1).create())
            page.canvas.drawText("TP1 text PDF fixture", 20f, 50f, Paint().apply { textSize = 16f })
            pdf.finishPage(page)
            ByteArrayOutputStream().use { stream -> pdf.writeTo(stream); stream.toByteArray() }
        } finally { pdf.close() }
        configure(bytes, "suffixless", "application/pdf")
        repeat(3) {
            assertTrue(extractor.extract(source, entry).markdown.contains("TP1 text PDF fixture"))
        }
        configure("Unsupported fixture".toByteArray(), "unsupported.bin", "application/octet-stream")
        assertEquals("unsupported", failure { extractor.extract(source, entry) }.code)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun plainTextFallsBackOnlyAfterAnyDocAndKeepsBytesUnchanged() = runBlocking<Unit> {
        val extractor = DocumentExtractor(context)
        val text = "Línea uno — Español 日本語\r\n# no es título\nNOAA maneja muchas especies de peces\n"
        val bytes = text.toByteArray(Charsets.UTF_8)
        for ((name, mime) in listOf("nota.txt" to "text/plain", "suffixless" to "text/plain", "nota.txt" to null)) {
            configure(bytes, name, mime)
            val extracted = extractor.extract(source, entry)
            assertEquals(text, extracted.markdown)
            assertEquals(MessageDigest.getInstance("SHA-256").digest(bytes).hex(), extracted.inputSha256)
            assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
        }
        configure(byteArrayOf(0xEF.toByte(), 0xBB.toByte(), 0xBF.toByte()) + bytes, "bom.txt", "text/plain")
        assertEquals(text, extractor.extract(source, entry).markdown)
        val pdf = PdfDocument()
        val pdfBytes = try {
            val page = pdf.startPage(PdfDocument.PageInfo.Builder(300, 300, 1).create())
            page.canvas.drawText("TP1 signature wins", 20f, 50f, Paint().apply { textSize = 16f })
            pdf.finishPage(page)
            ByteArrayOutputStream().use { stream -> pdf.writeTo(stream); stream.toByteArray() }
        } finally { pdf.close() }
        configure(pdfBytes, "falso.txt", "text/plain")
        assertTrue(extractor.extract(source, entry).markdown.contains("TP1 signature wins"))
        configure(bytes, "datos.log", "text/plain")
        assertEquals("unsupported", failure { extractor.extract(source, entry) }.code)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun plainTextWithInvalidUtf8IsAnEncodingFailureAndLeavesNoFiles() = runBlocking<Unit> {
        val extractor = DocumentExtractor(context)
        configure("Informaci".toByteArray() + byteArrayOf(0xF3.toByte()) + "n".toByteArray(), "latin1.txt", "text/plain")
        assertEquals(TEXT_ENCODING, failure { extractor.extract(source, entry) }.code)
        configure("a".toByteArray() + byteArrayOf(0) + "b".toByteArray(), "nul.txt", "text/plain")
        assertEquals(TEXT_ENCODING, failure { extractor.extract(source, entry) }.code)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun nativeMixedPdfRequiresOcrWithOneBasedPageNumbers() = runBlocking<Unit> {
        val pdf = PdfDocument()
        val scan = Bitmap.createBitmap(300, 300, Bitmap.Config.ARGB_8888)
        val bytes = try {
            val paint = Paint().apply { color = Color.BLACK; textSize = 16f }
            Canvas(scan).apply {
                drawColor(Color.WHITE)
                repeat(10) { drawText("Scanned fixture line $it", 10f, 30f + it * 24f, paint) }
            }
            val text = pdf.startPage(PdfDocument.PageInfo.Builder(300, 300, 1).create())
            text.canvas.drawText("Readable first page", 20f, 50f, paint)
            pdf.finishPage(text)
            val image = pdf.startPage(PdfDocument.PageInfo.Builder(300, 300, 2).create())
            image.canvas.drawBitmap(scan, 0f, 0f, null)
            pdf.finishPage(image)
            ByteArrayOutputStream().use { stream -> pdf.writeTo(stream); stream.toByteArray() }
        } finally { pdf.close(); scan.recycle() }
        configure(bytes, "mixed.pdf", "application/pdf")
        val error = failure { DocumentExtractor(context).extract(source, entry) }
        assertEquals("needsOcr", error.code)
        assertEquals(2L, error.pageCount)
        assertArrayEquals(longArrayOf(2), error.ocrPages)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun actualByteLimitsIgnoreUnknownAndIncorrectProviderSizes() = runBlocking<Unit> {
        val bytes = "name,value\nTP1,fixture\n".toByteArray()
        for (reported in listOf(-1L, 0L)) {
            configure(bytes, size = reported)
            val extractor = DocumentExtractor(context, ExtractionLimits(bytes.size.toLong() - 1, 100)) { _, _, _, _ ->
                error("Oversized input reached native conversion")
            }
            assertEquals("resourceLimit", failure { extractor.extract(source, entry) }.code)
        }
        val extracted = DocumentExtractor(context, ExtractionLimits(bytes.size.toLong(), 100)) { _, hint, output, _ ->
            assertEquals("csv", hint)
            success(output)
        }.extract(source, entry)
        assertEquals(MessageDigest.getInstance("SHA-256").digest(bytes).hex(), extracted.inputSha256)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun failuresAndOversizedOutputLeaveNoTemporaryFiles() = runBlocking<Unit> {
        val original = DocumentExtractor(context) { _, _, output, _ -> success(output, "Previous valid text") }.extract(source, entry)
        val ocr = DocumentExtractor(context) { _, _, _, _ -> NativeConversion("needsOcr", "Scanned pages", "pdf", longArrayOf(1, 3), 4) }
        val error = failure { ocr.extract(source, entry) }
        assertArrayEquals(longArrayOf(1, 3), error.ocrPages)
        assertEquals(4L, error.pageCount)
        val oversized = DocumentExtractor(context, ExtractionLimits(outputBytes = 1)) { _, _, output, _ -> success(output) }
        assertEquals("resourceLimit", failure { oversized.extract(source, entry) }.code)
        assertEquals("Previous valid text", original.markdown)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun cancellationDuringCopyClosesProviderAndNeverCallsNative() = runBlocking<Unit> {
        configure(ByteArray(256 * 1024) { 'a'.code.toByte() }, slow = true)
        val called = AtomicBoolean(false)
        val extractor = DocumentExtractor(context) { _, _, output, _ -> called.set(true); success(output) }
        val job = async(Dispatchers.IO) { extractor.extract(source, entry) }
        try {
            withTimeout(5_000) {
                while (ExtractionWork.operations(context).listFiles().orEmpty().none { File(it, "input").length() > 0 }) delay(10)
            }
        } finally { job.cancelAndJoin() }
        assertFalse(called.get())
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun cancellingNativeKeepsInputAndSerializationUntilReturn() = runBlocking<Unit> {
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val secondEntered = CountDownLatch(1)
        val input = AtomicReference<File>()
        val first = async(Dispatchers.IO) {
            DocumentExtractor(context) { staged, _, output, _ ->
                input.set(staged)
                entered.countDown()
                check(release.await(5, TimeUnit.SECONDS))
                success(output, "Cancelled result")
            }.extract(source, entry)
        }
        try {
            assertTrue(entered.await(5, TimeUnit.SECONDS))
            first.cancel()
            assertTrue(input.get().isFile)
            val second = async(Dispatchers.IO) {
                DocumentExtractor(context) { _, _, output, _ -> secondEntered.countDown(); success(output, "New result") }.extract(source, entry)
            }
            assertFalse(secondEntered.await(150, TimeUnit.MILLISECONDS))
            release.countDown()
            first.join()
            assertEquals("New result", second.await().markdown)
            assertFalse(input.get().exists())
        } finally {
            release.countDown()
            first.cancelAndJoin()
        }
    }

    @Test fun sourceRemovalAndReaddRejectRunningExtractionWithoutDeletingItsNativeInput() = runBlocking<Unit> {
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val input = AtomicReference<File>()
        val pending = async(Dispatchers.IO) {
            DocumentExtractor(context) { staged, _, output, _ ->
                input.set(staged)
                entered.countDown()
                check(release.await(5, TimeUnit.SECONDS))
                success(output, "Stale result")
            }.extract(source, entry)
        }
        try {
            assertTrue(entered.await(5, TimeUnit.SECONDS))
            store.remove(store.restore().sources, source.record.uri)
            assertTrue(input.get().isFile)
            select(configure())
            release.countDown()
            try { pending.await(); fail("Removed source result was published") } catch (_: CancellationException) { }
            assertFalse(input.get().exists())
            assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
        } finally {
            release.countDown()
            pending.cancelAndJoin()
        }
    }

    @Test fun revokedGrantAndInvalidSelectionsAreRejected() = runBlocking<Unit> {
        val browser = DocumentBrowser(resolver)
        assertThrows(SecurityException::class.java) { browser.openRead(source, entry.copy(sourceUri = "content://other")) }
        assertThrows(SecurityException::class.java) { browser.openRead(source, entry.copy(uri = entry.uri + "-sibling")) }
        assertThrows(SecurityException::class.java) { browser.openRead(source, entry.copy(directory = true)) }
        configure(mime = Document.MIME_TYPE_DIR)
        assertThrows(FileNotFoundException::class.java) { browser.openRead(source, entry) }
        configure()
        val original = DocumentExtractor(context) { _, _, output, _ -> success(output) }.extract(source, entry)
        val revoked = DocumentExtractor(context) { _, _, output, _ ->
            fixtureCall("fixture-extraction-revoke")
            success(output, "Unauthorized result")
        }
        try { revoked.extract(source, entry); fail("Revoked source result was published") } catch (_: SecurityException) { }
        assertEquals("Completed Markdown", original.markdown)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
        assertThrows(SecurityException::class.java) { browser.openRead(source, entry) }
    }

    @Test fun localOutputReadFailureIsStorageAndStillCleansStaging() = runBlocking<Unit> {
        val error = failure {
            DocumentExtractor(context) { _, _, output, _ ->
                success(output).also { check(output.setReadable(false, false)) }
            }.extract(source, entry)
        }
        assertEquals("storage", error.code)
        assertTrue(error.cause is IOException)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun nativeOutputCreationFailureIsStorageAndCleansStaging() = runBlocking<Unit> {
        val error = failure {
            DocumentExtractor(context) { input, hint, output, limits ->
                output.writeText("Do not overwrite")
                AnyDocNative.convert(input.absolutePath, hint, output.absolutePath, limits)
            }.extract(source, entry)
        }
        assertEquals("storage", error.code)
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun malformedUtf8OutputIsRejectedAndCleaned() = runBlocking<Unit> {
        try {
            DocumentExtractor(context) { _, _, output, _ ->
                output.writeBytes(byteArrayOf(0xc3.toByte(), 0x28))
                NativeConversion("ok", "", "csv", longArrayOf(), 0)
            }.extract(source, entry)
            fail("Malformed Markdown accepted")
        } catch (_: java.nio.charset.CharacterCodingException) { }
        assertTrue(ExtractionWork.operations(context).listFiles().orEmpty().isEmpty())
    }

    @Test fun uncertainRemovalWithUnknownRecordsRequiresFreshAuthorizedExtraction() = runBlocking<Unit> {
        val file = File(context.filesDir, "sources.json")
        val saved = file.readText()
        val unknown = org.json.JSONObject().put("future", "preserve")
        var failAfterCommit = false
        var failRead = false
        val storage = object : AtomicFile(file) {
            override fun finishWrite(stream: FileOutputStream?) {
                super.finishWrite(stream)
                if (failAfterCommit) { failAfterCommit = false; failRead = true }
            }

            override fun openRead(): FileInputStream {
                if (failRead) { failRead = false; throw IOException("Simulated post-commit verification failure") }
                return super.openRead()
            }
        }
        try {
            file.writeText(JSONArray(saved).put(unknown).toString())
            val uncertain = SourceStore(context, storage = storage)
            val existing = uncertain.restore().sources
            failAfterCommit = true
            assertThrows(IOException::class.java) { uncertain.remove(existing, source.record.uri) }
            val restored = uncertain.restore()
            assertTrue(restored.damagedRecords)
            assertFalse(restored.sources.any { it.record.uri == source.record.uri })
            select(configure())
            val records = JSONArray(file.readText())
            assertEquals("preserve", records.getJSONObject(records.length() - 1).getString("future"))
            val fresh = DocumentExtractor(context) { _, _, output, _ -> success(output, "Fresh text") }.extract(source, entry)
            assertEquals("Fresh text", fresh.markdown)
        } finally {
            file.writeText(saved)
        }
    }

    @Test fun startupRetiresObsoleteCacheAndAbandonedTemporaryFiles() {
        val legacy = File(context.noBackupFilesDir, "extraction-v1/fixture").apply { mkdirs() }
        File(legacy, "document.md").writeText("Obsolete derived text")
        File(legacy, "provenance.json").writeText("{}")
        val abandoned = File(ExtractionWork.operations(context), "abandoned").apply { mkdirs() }
        File(abandoned, "output").writeText("Interrupted output")
        val initialized = ExtractionWork.javaClass.getDeclaredField("initialized").apply { isAccessible = true }
        initialized.setBoolean(ExtractionWork, false)
        store.restore()
        assertFalse(legacy.parentFile!!.exists())
        assertFalse(abandoned.exists())
    }

    @Test fun providerNamesCannotChooseStagingPathsOrPassUnsafeHints() = runBlocking<Unit> {
        for ((name, expected) in listOf("../reports/UPPER.CSV" to "csv", "report.csv/../../payload" to null, "report.verylongextension" to null)) {
            configure(name = name)
            DocumentExtractor(context) { input, hint, output, _ ->
                assertEquals("input", input.name)
                assertEquals("output", output.name)
                assertEquals(expected, hint)
                success(output)
            }.extract(source, entry)
        }
    }
}
