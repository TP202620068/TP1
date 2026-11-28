package com.example.tp1.eval

import android.app.ActivityManager
import android.content.Context
import android.os.Debug
import android.os.SystemClock
import android.util.Base64
import androidx.test.platform.app.InstrumentationRegistry
import java.io.File
import org.json.JSONObject

/** Raw evaluation output. Scripts on the PC compute every reported figure from these files. */
internal object EvalOutput {
    val context: Context get() = InstrumentationRegistry.getInstrumentation().targetContext

    fun argument(name: String): String = checkNotNull(InstrumentationRegistry.getArguments().getString(name)) {
        "Missing instrumentation argument -e $name (run through eval/scripts)"
    }

    /** JSON payloads travel base64-encoded to avoid adb shell quoting. */
    fun jsonArgument(name: String): JSONObject = JSONObject(String(Base64.decode(argument(name), Base64.DEFAULT), Charsets.UTF_8))

    /**
     * Larger payloads (P100: 100 units, 70 queries) travel as a JSON file the eval scripts copy into
     * files/eval/config/ with run-as; -e tp1.configFile names it. Only that directory is accepted.
     */
    fun jsonConfigFile(name: String = "tp1.configFile"): JSONObject {
        val dir = File(context.filesDir, "eval/config").canonicalFile
        val file = File(argument(name)).canonicalFile
        require(file.parentFile == dir && file.name.endsWith(".json")) { "Config file must be in $dir" }
        return JSONObject(file.readText(Charsets.UTF_8))
    }

    fun readJson(runId: String, name: String): JSONObject? =
        File(runDirectory(runId), name).takeIf { it.isFile }?.let { JSONObject(it.readText(Charsets.UTF_8)) }

    fun exists(runId: String, name: String): Boolean = File(runDirectory(runId), name).isFile

    fun runDirectory(runId: String): File {
        require(runId.matches(Regex("[A-Z0-9-]+"))) { "Invalid run id" }
        return File(context.filesDir, "eval/$runId").also { it.mkdirs() }
    }

    fun write(runId: String, name: String, json: JSONObject) {
        val file = File(runDirectory(runId), name)
        val staged = File(file.parentFile, "$name.part")
        staged.writeText(json.toString(2), Charsets.UTF_8)
        check(staged.renameTo(file)) { "Cannot publish $name" }
    }

    /** Large outputs (vectors) are streamed; same staged-then-renamed publication as [write]. */
    fun writeStream(runId: String, name: String, body: (java.io.Writer) -> Unit) {
        val file = File(runDirectory(runId), name)
        val staged = File(file.parentFile, "$name.part")
        staged.bufferedWriter(Charsets.UTF_8).use(body)
        check(staged.renameTo(file)) { "Cannot publish $name" }
    }

    fun writeText(runId: String, name: String, text: String) = writeStream(runId, name) { it.write(text) }

    /** Resets VmHWM of this process (Linux clear_refs "5"). Returns null on success, the error otherwise. */
    fun resetPeakRss(): String? = try {
        File("/proc/self/clear_refs").writeText("5"); null
    } catch (error: Exception) { "${error.javaClass.name}: ${error.message}" }

    fun nanos(): Long = SystemClock.elapsedRealtimeNanos()

    /** VmHWM/VmRSS/RssAnon/RssFile in kB from /proc/self/status, plus native heap and system availability. */
    fun memory(label: String): JSONObject {
        val status = File("/proc/self/status").readLines().associate { line ->
            line.substringBefore(':') to line.substringAfter(':').trim()
        }
        fun kb(key: String) = status[key]?.substringBefore(' ')?.toLongOrNull()
        val info = ActivityManager.MemoryInfo().also {
            (context.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager).getMemoryInfo(it)
        }
        return JSONObject()
            .put("label", label).put("t_ns", nanos())
            .put("vm_hwm_kb", kb("VmHWM")).put("vm_rss_kb", kb("VmRSS"))
            .put("rss_anon_kb", kb("RssAnon")).put("rss_file_kb", kb("RssFile"))
            .put("native_heap_allocated_b", Debug.getNativeHeapAllocatedSize())
            .put("system_avail_mem_b", info.availMem).put("system_low_memory", info.lowMemory)
    }
}
