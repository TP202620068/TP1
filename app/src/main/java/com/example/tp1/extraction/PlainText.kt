package com.example.tp1.extraction

import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.charset.CodingErrorAction

internal const val TEXT_ENCODING = "textEncoding"

/** Plain text is a fallback for content AnyDoc cannot identify; signatures still choose a parser first. */
internal fun isPlainText(extensionHint: String?, mimeType: String?): Boolean =
    extensionHint == "txt" || (extensionHint == null && mimeType == "text/plain")

/**
 * Strict UTF-8 text as canonical Markdown, unchanged except for one leading UTF-8 BOM. No encoding is guessed,
 * line endings are kept, and nothing is escaped, so canonical byte offsets equal file offsets after the BOM.
 */
internal fun plainTextMarkdown(bytes: ByteArray, outputBytes: Long): String {
    val bom = bytes.size >= 3 && bytes[0] == 0xEF.toByte() && bytes[1] == 0xBB.toByte() && bytes[2] == 0xBF.toByte()
    val body = if (bom) ByteBuffer.wrap(bytes, 3, bytes.size - 3) else ByteBuffer.wrap(bytes)
    if (body.remaining().toLong() > outputBytes) throw ExtractionFailure("resourceLimit", "Markdown exceeds app byte limit")
    val text = try {
        Charsets.UTF_8.newDecoder().onMalformedInput(CodingErrorAction.REPORT)
            .onUnmappableCharacter(CodingErrorAction.REPORT).decode(body).toString()
    } catch (_: CharacterCodingException) {
        throw ExtractionFailure(TEXT_ENCODING, "Text is not valid UTF-8")
    }
    if ('\u0000' in text) throw ExtractionFailure(TEXT_ENCODING, "Text contains NUL characters")
    return text
}
