package com.example.tp1.extraction

import android.graphics.Canvas
import android.graphics.Color
import android.graphics.ColorSpace
import android.graphics.ImageDecoder
import android.graphics.PorterDuff
import com.google.android.gms.tasks.Task
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.text.TextRecognition
import com.google.mlkit.vision.text.TextRecognizer
import com.google.mlkit.vision.text.latin.TextRecognizerOptions
import java.io.DataInputStream
import java.io.File
import java.io.IOException
import kotlin.coroutines.resume
import kotlin.coroutines.suspendCoroutine

internal const val OCR_EMPTY = "OCR_EMPTY"
internal const val OCR_ERROR = "OCR_ERROR"

internal enum class OcrImageFormat(val mime: String) {
    Jpeg("image/jpeg"), Png("image/png"), Webp("image/webp")
}

internal fun ocrImageFormat(header: ByteArray): OcrImageFormat? = when {
    header.matchesAt(0, 0xff, 0xd8, 0xff) -> OcrImageFormat.Jpeg
    header.matchesAt(0, 0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a) -> OcrImageFormat.Png
    header.matchesAt(0, 0x52, 0x49, 0x46, 0x46) && header.matchesAt(8, 0x57, 0x45, 0x42, 0x50) -> OcrImageFormat.Webp
    else -> null
}

private fun ByteArray.matchesAt(offset: Int, vararg bytes: Int) =
    size >= offset + bytes.size && bytes.indices.all { this[offset + it] == bytes[it].toByte() }

internal fun ocrSampleSize(width: Int, height: Int): Int? {
    val pixels = width.toLong() * height
    if (width !in 1..8192 || height !in 1..8192 || pixels > 24_000_000) return null
    return if (pixels > 8_000_000) 2 else 1
}

internal fun openImageRecognizer(): TextRecognizer = TextRecognition.getClient(TextRecognizerOptions.DEFAULT_OPTIONS)

internal suspend fun recognizeImage(
    input: File, format: OcrImageFormat, outputBytes: Long, openRecognizer: () -> TextRecognizer, checkCurrent: () -> Unit
): String {
    val text = try {
        val bitmap = ocrStep("Cannot decode image") {
            if (format == OcrImageFormat.Png && input.isAnimatedPng()) throw IOException("Animated PNG")
            ImageDecoder.decodeBitmap(ImageDecoder.createSource(input)) { decoder, info, _ ->
                if (info.mimeType != format.mime || info.isAnimated) throw IOException("Unexpected or animated image format")
                val sample = ocrSampleSize(info.size.width, info.size.height) ?: throw IOException("Image dimensions exceed OCR limits")
                decoder.setTargetSampleSize(sample)
                decoder.allocator = ImageDecoder.ALLOCATOR_SOFTWARE
                decoder.setTargetColorSpace(ColorSpace.get(ColorSpace.Named.SRGB))
                decoder.isMutableRequired = true
                decoder.setOnPartialImageListener { false }
            }
        }
        try {
            val recognizer = ocrStep("Cannot prepare image recognition") {
                if (bitmap.hasAlpha()) Canvas(bitmap).drawColor(Color.WHITE, PorterDuff.Mode.DST_OVER)
                openRecognizer()
            }
            try {
                checkCurrent()
                ocrStep("Cannot recognize image text") {
                    // ImageDecoder already applies the encoded rotation and reflection.
                    recognizer.process(InputImage.fromBitmap(bitmap, 0)).awaitCompletion().result.text
                }
            } finally { ocrStep("Cannot close image recognizer") { recognizer.close() } }
        } finally { bitmap.recycle() }
    } finally {
        checkCurrent()
    }
    if (text.isBlank()) throw ExtractionFailure(OCR_EMPTY, "Image contains no readable text")
    if (text.length > outputBytes || text.toByteArray(Charsets.UTF_8).size > outputBytes) {
        throw ExtractionFailure(OCR_ERROR, "Recognized text exceeds app byte limit")
    }
    return text
}

private inline fun <T> ocrStep(detail: String, block: () -> T): T = try { block() }
catch (_: Exception) { throw ExtractionFailure(OCR_ERROR, detail) }

// A cancelled coroutine does not release ML Kit's access to the bitmap.
private suspend fun <T> Task<T>.awaitCompletion(): Task<T> = suspendCoroutine { continuation ->
    addOnCompleteListener({ it.run() }) { continuation.resume(it) }
}

// Some Android PNG decoders expose only the first frame of an APNG as a bitmap.
private fun File.isAnimatedPng(): Boolean {
    DataInputStream(inputStream().buffered()).use { png ->
        if (png.skipBytes(8) != 8) throw IOException("Missing PNG signature")
        while (true) {
            val length = png.readInt()
            if (length !in 0..Int.MAX_VALUE - 4) throw IOException("Invalid PNG chunk length")
            when (png.readInt()) {
                0x6163544c -> return true // acTL precedes the first IDAT in an APNG.
                0x49444154 -> return false // IDAT
            }
            if (png.skipBytes(length + 4) != length + 4) throw IOException("Truncated PNG chunk")
        }
    }
}
