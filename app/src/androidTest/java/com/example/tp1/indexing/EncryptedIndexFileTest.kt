package com.example.tp1.indexing

import androidx.test.platform.app.InstrumentationRegistry
import java.io.File
import java.io.IOException
import java.security.KeyStore
import java.util.UUID
import javax.crypto.AEADBadTagException
import org.junit.After
import org.junit.Assert.*
import org.junit.Test

class EncryptedIndexFileTest {
    private val context = InstrumentationRegistry.getInstrumentation().targetContext
    private val alias = "tp1-index-test-${UUID.randomUUID()}"
    private val file = File(context.noBackupFilesDir, "$alias.aesgcm")
    private val container = EncryptedIndexFile(file, alias)
    private val keyStore get() = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }

    @After fun cleanup() {
        file.delete()
        keyStore.deleteEntry(alias)
    }

    @Test fun roundTripUsesNonExportableKeyAndFreshIv() {
        val payload = ByteArray(128 * 1024) { (it % 127).toByte() }
        container.write({}, {}) { it.write(payload) }
        val initial = file.readBytes()
        container.read { assertArrayEquals(payload, it.readBytes()) }
        val key = checkNotNull(keyStore.getKey(alias, null))
        assertEquals("AES", key.algorithm)
        assertNull(key.encoded)

        container.write({}, {}) { it.write(payload) }
        assertFalse(initial.copyOfRange(4, 16).contentEquals(file.readBytes().copyOfRange(4, 16)))
        container.read { assertArrayEquals(payload, it.readBytes()) }
    }

    @Test fun alteredTruncatedAndMissingKeyNeverRestoreOrReplaceExistingData() {
        container.write({}, {}) { it.writeUTF("Synthetic index passage") }
        val valid = file.readBytes()
        val altered = valid.copyOf().apply { this[16] = (this[16].toInt() xor 1).toByte() }
        file.writeBytes(altered)
        val rejected = assertThrows(IndexStorageFailure::class.java) {
            container.read { fail("Unauthenticated payload was restored") }
        }
        assertTrue(rejected.cause?.cause is AEADBadTagException)
        assertArrayEquals(altered, file.readBytes())

        file.writeBytes(valid.copyOf(valid.size - 1))
        assertThrows(IndexStorageFailure::class.java) { container.read { fail("Truncated payload was restored") } }
        file.writeBytes(valid)
        keyStore.deleteEntry(alias)
        assertThrows(IndexStorageFailure::class.java) { container.read { fail("Payload was restored without a key") } }
        assertThrows(IndexStorageFailure::class.java) { container.write({}, {}) { it.writeUTF("Replacement") } }
        assertArrayEquals(valid, file.readBytes())
        assertFalse(keyStore.containsAlias(alias))
    }

    @Test fun interruptionBeforeAndAfterRenameLeavesOnlyCompleteSnapshots() {
        container.write({}, {}) { it.writeInt(1) }
        val initial = file.readBytes()
        assertThrows(IndexStorageFailure::class.java) {
            container.write({ throw IOException("Before rename") }, {}) { it.writeInt(2) }
        }
        assertArrayEquals(initial, file.readBytes())
        assertThrows(IndexStorageFailure::class.java) {
            container.write({}, { throw IOException("After rename") }) { it.writeInt(3) }
        }
        container.read { assertEquals(3, it.readInt()) }
    }
}
