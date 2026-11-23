package com.example.tp1.extraction

import android.Manifest
import android.content.pm.PackageManager
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class OcrTelemetryTest {
    @Test fun installedAppHasNoTelemetryBackendOrUploadComponents() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val flags = PackageManager.GET_SERVICES or PackageManager.GET_RECEIVERS or
            PackageManager.GET_PERMISSIONS or PackageManager.MATCH_DISABLED_COMPONENTS
        val app = context.packageManager.getPackageInfo(context.packageName, PackageManager.PackageInfoFlags.of(flags.toLong()))
        val components = app.services.orEmpty().map { it.name } + app.receivers.orEmpty().map { it.name }
        assertTrue(components.none { it.startsWith("com.google.android.datatransport.") })
        val permissions = app.requestedPermissions.orEmpty()
        assertFalse(Manifest.permission.ACCESS_NETWORK_STATE in permissions)
        assertTrue(Manifest.permission.INTERNET in permissions)
    }
}
