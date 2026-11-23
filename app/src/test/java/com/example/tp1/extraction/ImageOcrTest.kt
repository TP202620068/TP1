package com.example.tp1.extraction

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class ImageOcrTest {
    @Test fun routesOnlyMatchingImageSignatures() {
        assertEquals(OcrImageFormat.Jpeg, ocrImageFormat(byteArrayOf(-1, -40, -1)))
        assertEquals(OcrImageFormat.Png, ocrImageFormat(byteArrayOf(-119, 80, 78, 71, 13, 10, 26, 10)))
        assertEquals(OcrImageFormat.Webp, ocrImageFormat("RIFF1234WEBP".toByteArray()))
        for (nonImage in listOf("", "%PDF-1.7", "GIF89a", "RIFF1234WAVE", "RIFFWEBP", "RIFF1234WEB")) {
            assertNull(ocrImageFormat(nonImage.toByteArray()))
        }
        assertNull(ocrImageFormat(byteArrayOf(-1, -40)))
        assertNull(ocrImageFormat(byteArrayOf(-119, 80, 78, 71, 13, 10, 26, 0)))
    }

    @Test fun capsSourceDimensionsAndSamplesOnlyAboveDecodedPixelBudget() {
        assertEquals(1, ocrSampleSize(4_000, 2_000))
        assertEquals(2, ocrSampleSize(4_000, 2_001))
        assertEquals(2, ocrSampleSize(6_000, 4_000))
        assertNull(ocrSampleSize(6_000, 4_001))
        assertEquals(1, ocrSampleSize(8_192, 300))
        assertNull(ocrSampleSize(8_193, 300))
        assertNull(ocrSampleSize(0, 300))
        assertNull(ocrSampleSize(300, -1))
        assertNull(ocrSampleSize(Int.MAX_VALUE, Int.MAX_VALUE))
    }
}
