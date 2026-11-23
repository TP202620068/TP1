package com.example.tp1.extraction

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import java.io.ByteArrayOutputStream

internal fun spanishOcrBitmap(blank: Boolean = false): Bitmap =
    Bitmap.createBitmap(840, 220, Bitmap.Config.ARGB_8888).apply {
        Canvas(this).apply {
            drawColor(Color.WHITE)
            if (!blank) {
                val paint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.BLACK; textSize = 50f }
                drawText("Mañana vence la factura", 24f, 78f, paint)
                paint.textSize = 30f
                drawText("Importe total: 47826 soles", 24f, 132f, paint)
            }
        }
    }

internal fun Bitmap.encodeOcrFixture(format: Bitmap.CompressFormat): ByteArray = ByteArrayOutputStream().use {
    check(compress(format, 95, it))
    it.toByteArray()
}

internal fun spanishOcrPng(blank: Boolean = false): ByteArray = spanishOcrBitmap(blank).let { bitmap ->
    try { bitmap.encodeOcrFixture(Bitmap.CompressFormat.PNG) } finally { bitmap.recycle() }
}
