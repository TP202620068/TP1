package com.example.tp1.indexing

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyPermanentlyInvalidatedException
import android.security.keystore.KeyProperties
import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.ByteArrayInputStream
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.File
import java.io.IOException
import java.io.OutputStream
import java.security.DigestInputStream
import java.security.DigestOutputStream
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.security.MessageDigest
import java.security.ProviderException
import javax.crypto.AEADBadTagException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

private const val ANDROID_KEYSTORE = "AndroidKeyStore"
private const val TRANSFORMATION = "AES/GCM/NoPadding"
private const val IV_BYTES = 12
private const val TAG_BYTES = 16
private const val CHECKSUM_BYTES = 32
private const val BLOCK_BYTES = 32 * 1024
// bounded whole-snapshot decryption, use separately authenticated records for larger catalogs.
private const val MAX_PAYLOAD_BYTES = 32 * 1024 * 1024
private val HEADER = byteArrayOf('T'.code.toByte(), 'P'.code.toByte(), '1'.code.toByte(), 1)

/** One writer, under sourceLock. Only ciphertext ever reaches the filesystem. */
internal class EncryptedIndexFile(
    private val file: File,
    private val alias: String = "tp1-semantic-index-v1"
) {
    private val temporary = File(file.path + ".new")
    private val directory = checkNotNull(file.parentFile)

    fun exists(): Boolean = storage {
        try {
            Os.lstat(file.path)
            true
        } catch (error: ErrnoException) {
            if (error.errno != OsConstants.ENOENT) throw error
            false
        }
    }

    fun read(restore: (DataInputStream) -> Unit) = storage {
        file.inputStream().use { stream ->
            val encryptedBytes = stream.channel.size() - HEADER.size - IV_BYTES
            if (encryptedBytes !in (CHECKSUM_BYTES + TAG_BYTES).toLong()..
                (MAX_PAYLOAD_BYTES + CHECKSUM_BYTES + TAG_BYTES).toLong()) {
                throw IOException("Invalid encrypted index length")
            }
            val input = DataInputStream(BufferedInputStream(stream))
            val header = ByteArray(HEADER.size).also(input::readFully)
            if (!header.contentEquals(HEADER)) throw IOException("Unsupported encrypted index format")
            val iv = ByteArray(IV_BYTES).also(input::readFully)
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, key(create = false), GCMParameterSpec(TAG_BYTES * 8, iv))
            cipher.updateAAD(header)
            val block = ByteArray(BLOCK_BYTES)
            var remaining = encryptedBytes.toInt()
            while (remaining > 0) {
                val size = minOf(remaining, block.size)
                input.readFully(block, 0, size)
                // Android Keystore holds all GCM plaintext until doFinal authenticates it.
                if (cipher.update(block, 0, size)?.isNotEmpty() == true) throw IOException("Unexpected GCM output")
                remaining -= size
            }
            if (input.read() != -1) throw IOException("Unexpected trailing ciphertext")
            val clear = cipher.doFinal()
            try {
                val length = clear.size - CHECKSUM_BYTES
                if (length != encryptedBytes.toInt() - TAG_BYTES - CHECKSUM_BYTES) {
                    throw IOException("Invalid authenticated index length")
                }
                val digest = MessageDigest.getInstance("SHA-256")
                digest.update(clear, 0, length)
                if (!MessageDigest.isEqual(digest.digest(), clear.copyOfRange(length, clear.size))) {
                    throw IOException("Index checksum mismatch")
                }
                val payload = DataInputStream(ByteArrayInputStream(clear, 0, length))
                restore(payload)
                if (payload.read() != -1) throw IOException("Unexpected trailing index data")
                // A prior writer may have stopped between rename and directory sync.
                syncDirectory()
            } finally {
                clear.fill(0)
            }
        }
    }

    fun write(beforeReplace: () -> Unit, replaced: () -> Unit, save: (DataOutputStream) -> Unit) = storage {
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, key(create = !exists()))
        val iv = cipher.iv
        if (iv.size != IV_BYTES) throw IOException("Unexpected GCM IV size")
        cipher.updateAAD(HEADER)
        val fileDigest = MessageDigest.getInstance("SHA-256")
        try {
            temporary.outputStream().use { fileStream ->
                val encrypted = BufferedOutputStream(DigestOutputStream(fileStream, fileDigest))
                encrypted.write(HEADER)
                encrypted.write(iv)
                val digest = MessageDigest.getInstance("SHA-256")
                val encryption = object : OutputStream() {
                    private var size = 0

                    override fun write(value: Int) = write(byteArrayOf(value.toByte()), 0, 1)

                    override fun write(bytes: ByteArray, offset: Int, length: Int) {
                        if (length > MAX_PAYLOAD_BYTES - size) throw IndexCapacityFailure()
                        size += length
                        digest.update(bytes, offset, length)
                        cipher.update(bytes, offset, length)?.let(encrypted::write)
                    }
                }
                val payload = DataOutputStream(BufferedOutputStream(encryption, BLOCK_BYTES))
                save(payload)
                payload.flush()
                encrypted.write(cipher.doFinal(digest.digest()))
                encrypted.flush()
                fileStream.fd.sync()
            }
            val expected = fileDigest.digest()
            DigestInputStream(temporary.inputStream(), fileDigest).use { input ->
                val block = ByteArray(BLOCK_BYTES)
                while (input.read(block) != -1) { /* Hash the ciphertext just written. */ }
            }
            if (!MessageDigest.isEqual(expected, fileDigest.digest())) throw IOException("Encrypted index write verification failed")
            beforeReplace()
            Os.rename(temporary.path, file.path)
            replaced()
            syncDirectory()
        } finally {
            if (temporary.isFile) temporary.delete()
        }
    }

    private fun key(create: Boolean): SecretKey {
        val store = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        val existing = store.getKey(alias, null)
        if (existing is SecretKey) return existing
        if (!create || existing != null) throw IOException("Encrypted index key unavailable")
        return KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE).run {
            init(KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setKeySize(256)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setRandomizedEncryptionRequired(true)
                .build())
            generateKey()
        }
    }

    private fun syncDirectory() {
        val fd = Os.open(directory.path, OsConstants.O_RDONLY, 0)
        try { Os.fsync(fd) } finally { Os.close(fd) }
    }

    private inline fun <T> storage(operation: () -> T): T = try {
        operation()
    } catch (error: IndexCapacityFailure) {
        throw error
    } catch (error: IndexStorageFailure) {
        throw error
    } catch (error: AEADBadTagException) {
        throw IndexStorageFailure(IOException("Index authentication failed", error))
    } catch (error: KeyPermanentlyInvalidatedException) {
        throw IndexStorageFailure(IOException("Encrypted index key invalidated", error))
    } catch (error: GeneralSecurityException) {
        throw IndexStorageFailure(error)
    } catch (error: ProviderException) {
        throw IndexStorageFailure(error)
    } catch (error: ErrnoException) {
        throw IndexStorageFailure(error)
    } catch (error: IOException) {
        throw IndexStorageFailure(error)
    }
}
