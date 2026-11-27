package com.example.tp1.eval

import android.database.sqlite.SQLiteDatabase
import com.example.tp1.inference.ManualInference
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Test

/** SMK-FTS: records which full-text modules the platform SQLite provides. Never fails on absence; it records. */
@ManualInference
class SqliteFtsProbeTest {
    @Test fun probePlatformFullTextSearch() {
        val runId = EvalOutput.argument("tp1.runId")
        val db = SQLiteDatabase.create(null)
        val probes = JSONArray()
        fun probe(name: String, vararg sql: String) {
            val result = JSONObject().put("probe", name).put("sql", JSONArray(sql.toList()))
            try {
                sql.dropLast(1).forEach(db::execSQL)
                db.rawQuery(sql.last(), null).use { cursor ->
                    val rows = JSONArray()
                    while (cursor.moveToNext()) rows.put(JSONArray((0 until cursor.columnCount).map { cursor.getString(it) }))
                    result.put("ok", true).put("rows", rows)
                }
            } catch (error: Exception) {
                result.put("ok", false).put("error_class", error.javaClass.name).put("error", error.message)
            }
            probes.put(result)
        }
        try {
            probe("sqlite_version", "SELECT sqlite_version()")
            probe("compile_options", "PRAGMA compile_options")
            probe("fts5", "CREATE VIRTUAL TABLE f5 USING fts5(x, tokenize='unicode61 remove_diacritics 2')",
                "INSERT INTO f5 VALUES ('canción')", "SELECT x, bm25(f5) FROM f5 WHERE f5 MATCH 'cancion'")
            probe("fts4_unicode61_rd2", "CREATE VIRTUAL TABLE f4b USING fts4(x, tokenize=unicode61 \"remove_diacritics=2\")",
                "INSERT INTO f4b VALUES ('canción')", "SELECT x FROM f4b WHERE f4b MATCH 'cancion'")
            probe("fts4_unicode61_rd1", "CREATE VIRTUAL TABLE f4a USING fts4(x, tokenize=unicode61 \"remove_diacritics=1\")",
                "INSERT INTO f4a VALUES ('canción')", "SELECT x FROM f4a WHERE f4a MATCH 'cancion'")
            probe("fts4_matchinfo", "CREATE VIRTUAL TABLE f4m USING fts4(x, tokenize=unicode61)",
                "INSERT INTO f4m VALUES ('uno dos dos')", "SELECT hex(matchinfo(f4m, 'pcnalx')) FROM f4m WHERE f4m MATCH 'dos'")
        } finally { db.close() }
        EvalOutput.write(runId, "fts_probe.json", JSONObject().put("run_id", runId).put("probes", probes))
    }
}
