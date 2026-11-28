package com.example.tp1.indexing

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * T4 (D9): the Python replica in eval/scripts/abstention.py must select exactly what selectRagMatches selects.
 * The fixture holds, per case, the exported R1 scores (document_id, ordinal, score; no text) of the 70 P100
 * queries plus synthetic elbow cases, and the selection Python computed at RAG_MIN_SCORE.
 */
class RetrievalPolicyParityTest {
    private data class Case(val id: String, val matches: MutableList<RetrievalMatch>, val expected: MutableList<Pair<Long, Int>>)

    private fun cases(): List<Case> {
        val stream = checkNotNull(javaClass.classLoader?.getResourceAsStream("abstention_parity.tsv")) { "fixture missing" }
        val cases = mutableListOf<Case>()
        stream.bufferedReader(Charsets.UTF_8).useLines { lines ->
            for (line in lines) {
                if (line.isBlank() || line.startsWith("#")) continue
                val f = line.split('\t')
                when (f[0]) {
                    "Q" -> cases += Case(f[1], mutableListOf(), mutableListOf())
                    "M" -> cases.last().matches += RetrievalMatch("", f[3].toDouble(), f[1].toLong(), "g", f[2].toInt(), "", "", "")
                    "E" -> cases.last().expected += f[1].toLong() to f[2].toInt()
                    else -> error("Unknown fixture line $line")
                }
            }
        }
        return cases
    }

    @Test fun pythonReplicaSelectsTheSameMatchesAsTheApp() {
        val cases = cases()
        assertTrue("expected the 70 R1 queries plus synthetic cases", cases.size >= 75)
        for (case in cases) {
            val selected = selectRagMatches(case.matches).map { it.documentId to it.ordinal }
            assertEquals("case ${case.id}", case.expected, selected)
        }
    }
}
