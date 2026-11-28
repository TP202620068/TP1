package com.example.tp1.extraction

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

class PlainTextTest {
    private val bom = byteArrayOf(0xEF.toByte(), 0xBB.toByte(), 0xBF.toByte())

    private fun code(bytes: ByteArray, limit: Long = 1024): String {
        try { plainTextMarkdown(bytes, limit) } catch (error: ExtractionFailure) { return error.code }
        fail("Expected extraction failure")
        error("unreachable")
    }

    @Test fun keepsUnicodeLineEndingsAndMarkdownCharactersByteForByte() {
        val text = "# Título\r\nEspañol 日本語 🙂 ñ ñ\rfin | *x* _y_\n"
        val bytes = text.toByteArray(Charsets.UTF_8)
        val markdown = plainTextMarkdown(bytes, bytes.size.toLong())
        assertEquals(text, markdown)
        assertArrayEquals(bytes, markdown.toByteArray(Charsets.UTF_8))
    }

    @Test fun removesOnlyOneLeadingUtf8Bom() {
        assertEquals("texto", plainTextMarkdown(bom + "texto".toByteArray(), 5))
        assertEquals("﻿texto", plainTextMarkdown(bom + bom + "texto".toByteArray(), 8))
        assertEquals("a﻿b", plainTextMarkdown("a﻿b".toByteArray(), 16))
        assertEquals("", plainTextMarkdown(bom, 0))
        assertEquals("", plainTextMarkdown(ByteArray(0), 0))
    }

    @Test fun rejectsInvalidUtf8WithoutGuessingAnEncoding() {
        for (bytes in listOf(
            byteArrayOf(0xC3.toByte(), 0x28),                       // truncated two-byte sequence
            "caf".toByteArray() + byteArrayOf(0xE9.toByte()),       // Latin-1 é
            byteArrayOf(0xC0.toByte(), 0xAF.toByte()),              // overlong '/'
            byteArrayOf(0xED.toByte(), 0xA0.toByte(), 0x80.toByte()), // UTF-16 surrogate
            byteArrayOf(0xFF.toByte(), 0xFE.toByte(), 0x61, 0x00)   // UTF-16LE with BOM
        )) assertEquals(TEXT_ENCODING, code(bytes))
        assertEquals(TEXT_ENCODING, code("a\u0000b".toByteArray()))
    }

    @Test fun outputLimitCountsBytesAfterTheBom() {
        val bytes = "ñ日".toByteArray(Charsets.UTF_8) // 2 + 3 bytes
        assertEquals("ñ日", plainTextMarkdown(bytes, 5))
        assertEquals("resourceLimit", code(bytes, 4))
        assertEquals("ñ日", plainTextMarkdown(bom + bytes, 5))
    }

    @Test fun plainTextIsChosenByTxtExtensionOrByTextPlainWithoutExtension() {
        assertTrue(isPlainText("txt", null))
        assertTrue(isPlainText("txt", "application/octet-stream"))
        assertTrue(isPlainText(null, "text/plain"))
        assertFalse(isPlainText("log", "text/plain"))
        assertFalse(isPlainText("csv", "text/plain"))
        assertFalse(isPlainText(null, "application/octet-stream"))
        assertFalse(isPlainText(null, null))
    }
}
