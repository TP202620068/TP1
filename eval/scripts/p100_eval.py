"""T3 on the PC (no device): relevance from expected passages, R0 (BM25) and R2 (RRF), and the metrics.

Usage:
  python -I eval/scripts/p100_eval.py relevance --trial Tnn   qrels from pasaje_esperado over the exported fragments
  python -I eval/scripts/p100_eval.py rank --trial Tnn        REC-R0-D8-01-R01 (BM25) and REC-R2-D8-01-R01 (RRF)
  python -I eval/scripts/p100_eval.py metrics --trial Tnn     Recall@5, P@5, MRR@10, nDCG@10 (+ bootstrap CI)

Team decisions (T3 plan): binary relevance with grade 2 or 0; every occurrence of a repeated passage counts; OCR
queries are judged at document level, with passage location and OCR accuracy vs ocr_referencia reported apart;
a passage that is not located is reported, never corrected, and an evaluation query left without relevant
fragments is excluded from the aggregate and listed. R0 and R2 are deterministic on the PC: only R01 is executed,
R02/R03 are recorded as not executed under D8. Outputs hold ids, offsets and counts, never corpus or query text.
"""
from __future__ import annotations

import random
import re
import sqlite3
import statistics
import sys
import unicodedata
from math import log2
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402
import exp_p100 as x  # noqa: E402

GRADE = 2
RRF_K, RRF_CANDIDATES, FINAL = 60, 20, 10
BOOTSTRAP, SEED = 10_000, 20261128
OCR_TYPE, NO_ANSWER = "OCR", "Sin respuesta"
MARKUP = set("*_#|\\`")
SENSITIVITY_EXCLUDE = ("QT23", "QT28")  # INC-0016
NOT_EXECUTED = {"R02": "no ejecutada por D8", "R03": "no ejecutada por D8"}
D8_REASON = ("D8 (adenda): la calidad de recuperación se mide en 1 corrida porque, con la misma configuración, el resultado "
             "es determinista. R0 y R2 se calculan en la PC sobre los mismos fragmentos y la misma lista R1, así que R02 y "
             "R03 repetirían exactamente R01; la latencia se mide 3 veces solo en R1, en el teléfono.")


def chunk_id(unit: str, ordinal: int) -> str:
    return f"{unit}#{ordinal:05d}"


def ws_norm(text: str, drop_markup: bool) -> tuple[str, list[int]]:
    """Whitespace runs -> one space (optionally Markdown markup removed); returns the string and, per character, the
    index of the source character it came from."""
    out, idx, space = [], [], False
    for i, ch in enumerate(text):
        if drop_markup and ch in MARKUP:
            continue
        if ch.isspace():
            if not space and out:
                out.append(" "); idx.append(i)
            space = True
            continue
        space = False
        out.append(ch); idx.append(i)
    while out and out[-1] == " ":
        out.pop(); idx.pop()
    return "".join(out), idx


def byte_offsets(text: str) -> list[int]:
    offs, b = [], 0
    for ch in text:
        offs.append(b)
        b += len(ch.encode("utf-8"))
    offs.append(b)
    return offs


def locate(passage: str, canonical: str) -> tuple[str, list[tuple[int, int]]]:
    """All occurrences of the passage as byte ranges [start, end) of the canonical Markdown."""
    offs = byte_offsets(canonical)
    for level, drop in (("espacios", False), ("espacios_y_marcado", True)):
        needle, _ = ws_norm(unicodedata.normalize("NFC", passage.strip()), drop)
        hay, idx = ws_norm(canonical, drop)
        if not needle:
            return "vacio", []
        found, start = [], hay.find(needle)
        while start >= 0:
            found.append((offs[idx[start]], offs[idx[start + len(needle) - 1] + 1]))
            start = hay.find(needle, start + 1)
        if found:
            return level, found
    return "no_localizado", []


def words(text: str) -> list[str]:
    return re.findall(r"\w+", unicodedata.normalize("NFC", text).casefold())


def wer_accuracy(ref: list[str], hyp: list[str]) -> dict:
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h))
        prev = cur
    errors = prev[-1]
    return {"ref_words": len(ref), "hyp_words": len(hyp), "edits": errors,
            "wer": errors / len(ref) if ref else None, "accuracy": max(0.0, 1 - errors / len(ref)) if ref else None}


def contains_words(needle: list[str], hay: list[str]) -> bool:
    n = len(needle)
    return n > 0 and any(hay[i:i + n] == needle for i in range(len(hay) - n + 1))


def load_export(trial: str):
    exp = c.RESULTS / x.exp_id(trial)
    raw = exp / "raw"
    frags: dict[str, list[dict]] = {}
    for f in c.load_json(raw / "fragments.json")["fragments"]:
        frags.setdefault(f["unit_id"], []).append(f)
    for fs in frags.values():
        fs.sort(key=lambda f: f["ordinal"])
    summary = c.load_json(exp / "summary.json")
    return exp, raw, frags, summary


# ---- relevance ------------------------------------------------------------------------------------------------

def cmd_relevance(trial: str) -> int:
    exp, raw, frags, summary = load_export(trial)
    status = {r["unit_id"]: r["status"] for r in summary["documents"]}
    canon = {}

    def canonical(unit: str) -> str | None:
        if unit not in canon:
            p = raw / f"canonical_{unit}.md"
            canon[unit] = p.read_text(encoding="utf-8") if p.exists() else None
        return canon[unit]

    qrels, report = {}, []
    for q in x.queries():
        qid, tipo = q["query_id"], q["tipo"]
        if q["respondible"] != "Sí":
            continue
        docs = [s.strip() for s in q["documento_esperado"].split(";") if s.strip()]
        passages = [p for p in q["pasaje_esperado"].split("|")] if q["pasaje_esperado"] else []
        entry = {"query_id": qid, "conjunto": q["conjunto"], "tipo": tipo, "documents": docs, "passages": [],
                 "document_status": {u: status.get(u) for u in docs}}
        relevant: dict[str, int] = {}
        if tipo == OCR_TYPE:
            entry["level"] = "documento"
            for u in docs:
                for f in frags.get(u, []):
                    relevant[chunk_id(u, f["ordinal"])] = GRADE
            for i, p in enumerate(passages):
                u = docs[i] if i < len(docs) else docs[0]
                text = canonical(u)
                ref_p = x.CORPUS / "ocr_referencia" / f"{u}.txt"
                info = {"index": i + 1, "unit_id": u, "chars": len(p.strip())}
                if text is None:
                    info["located_in_app_ocr"] = None
                else:
                    level, found = locate(p, text)
                    info["located_in_app_ocr"] = level if found else False
                    info["located_words_casefold"] = contains_words(words(p), words(text))
                info["ocr_accuracy_vs_reference"] = (wer_accuracy(words(ref_p.read_text(encoding="utf-8")), words(text or ""))
                                                     if ref_p.exists() else None)
                entry["passages"].append(info)
        else:
            entry["level"] = "fragmento"
            for i, p in enumerate(passages):
                u = docs[i] if i < len(docs) else None
                info = {"index": i + 1, "unit_id": u, "chars": len(p.strip())}
                text = canonical(u) if u else None
                if text is None:
                    info.update({"status": "documento_sin_texto" if u else "sin_documento", "occurrences": 0})
                else:
                    level, found = locate(p, text)
                    info.update({"status": level if found else "no_localizado", "occurrences": len(found), "ranges": found})
                    hit_ids, contained = set(), []
                    for start, end in found:
                        over = [f for f in frags.get(u, []) if f["start_byte"] < end and start < f["end_byte"]]
                        hit_ids |= {chunk_id(u, f["ordinal"]) for f in over}
                        contained.append(any(f["start_byte"] <= start and end <= f["end_byte"] for f in over))
                    info["fragments"] = sorted(hit_ids)
                    info["split"] = [not k for k in contained]
                    for cid in hit_ids:
                        relevant[cid] = GRADE
                entry["passages"].append(info)
        entry["relevant"] = len(relevant)
        qrels[qid] = {"level": entry["level"], "relevant": [{"chunk_id": k, "grade": v} for k, v in sorted(relevant.items())]}
        report.append(entry)

    evaluation = [e for e in report if e["conjunto"] == "evaluacion"]
    excluded = [e["query_id"] for e in evaluation if e["relevant"] == 0]
    out = exp / "relevance"
    c.write_json(out / "qrels.json", {"run_id": x.exp_id(trial), "grade": GRADE, "queries_sha256": x.QUERIES_SHA256,
                                      "rule": "fragment relevant if [start_byte, end_byte) overlaps a located passage; OCR: every fragment of the expected document",
                                      "qrels": qrels})
    totals = {
        "answerable_queries": len(report), "evaluation_answerable": len(evaluation),
        "excluded_from_aggregate": excluded,
        "passages_not_located": [f"{e['query_id']}#{p['index']}" for e in report if e["level"] == "fragmento"
                                 for p in e["passages"] if p.get("status") in ("no_localizado", "documento_sin_texto", "sin_documento")],
        "passages_markup_level": [f"{e['query_id']}#{p['index']}" for e in report for p in e["passages"] if p.get("status") == "espacios_y_marcado"],
        "passages_repeated": [f"{e['query_id']}#{p['index']}:{p['occurrences']}" for e in report for p in e["passages"] if p.get("occurrences", 0) > 1],
        "passages_split": [f"{e['query_id']}#{p['index']}" for e in report for p in e["passages"] if any(p.get("split", []))],
        "ocr_passage_not_in_app_ocr": [f"{e['query_id']}#{p['index']}" for e in report if e["level"] == "documento"
                                       for p in e["passages"] if not p.get("located_words_casefold")],
    }
    c.write_json(out / "relevance_report.json", {"run_id": x.exp_id(trial), "totals": totals, "queries": report})
    lines = [f"# Relevancia {x.exp_id(trial)}", "", "Sin textos de consultas ni del corpus: solo ids, estados y conteos.", ""]
    for k, v in totals.items():
        lines.append(f"- **{k}**: {v if not isinstance(v, list) else (', '.join(v) or 'ninguno')}")
    lines += ["", "| Consulta | Conjunto | Tipo | Nivel | Relevantes | Pasajes (estado, apariciones, partido) | OCR (pasaje en salida de la app, exactitud) |",
              "|---|---|---|---|---|---|---|"]
    for e in report:
        ps = "; ".join(f"{p['index']}:{p.get('status', '-')}/{p.get('occurrences', '-')}/{'sí' if any(p.get('split', [])) else 'no'}"
                       for p in e["passages"]) if e["level"] == "fragmento" else "-"
        ocr = "; ".join(f"{p['unit_id']}: {'sí' if p.get('located_words_casefold') else 'no'}, "
                        f"{(p['ocr_accuracy_vs_reference'] or {}).get('accuracy', 'n/d') if p.get('ocr_accuracy_vs_reference') else 'n/d'}"
                        for p in e["passages"]) if e["level"] == "documento" else "-"
        lines.append(f"| {e['query_id']} | {e['conjunto']} | {e['tipo']} | {e['level']} | {e['relevant']} | {ps} | {ocr} |")
    (out / "relevance_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    c.write_checksums(exp)
    print(totals)
    return 0


# ---- R0 / R2 --------------------------------------------------------------------------------------------------

def r1_ranking(rec: str = "R01") -> dict[str, list[dict]]:
    s = c.load_json(c.RESULTS / x.rec_id(rec) / "summary.json")
    out = {}
    for q in s["queries"]:
        out[q["query_id"]] = [{"rank": i + 1, "chunk_id": chunk_id(*_split(cid))} for i, cid in enumerate(q["ranking"])]
    return out


def _split(cid: str) -> tuple[str, int]:
    unit, ordinal = cid.split("#")
    return unit, int(ordinal)


def fts_query(text: str) -> str:
    tokens = list(dict.fromkeys(re.findall(r"\w+", text)))
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def cmd_rank(trial: str) -> int:
    exp, raw, frags, summary = load_export(trial)
    qs = x.queries()
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE f USING fts5(chunk_id UNINDEXED, text, tokenize='unicode61 remove_diacritics 2')")
    db.executemany("INSERT INTO f(chunk_id, text) VALUES (?, ?)",
                   [(chunk_id(u, fr["ordinal"]), fr["text"]) for u, fs in frags.items() for fr in fs])
    r0 = {}
    for q in qs:
        m = fts_query(q["texto"])
        rows = db.execute("SELECT chunk_id, bm25(f) AS s FROM f WHERE f MATCH ? ORDER BY s, chunk_id LIMIT ?", (m, x.K)).fetchall() if m else []
        r0[q["query_id"]] = [{"rank": i + 1, "chunk_id": cid, "score": -s} for i, (cid, s) in enumerate(rows)]
    local = {line.split("  ", 1)[1]: line.split("  ", 1)[0]
             for line in (exp / "local_only_sha256.txt").read_text(encoding="utf-8").splitlines()}
    common_cfg = {"phase": "T3", "device_id": "D8-01 (fragments exported from the device; computed on the PC)",
                  "index_run_id": x.exp_id(trial), "fragments_sha256": local.get("raw/fragments.json"),
                  "queries": {"file": "Corpus/consultas_p100.csv", "sha256": x.QUERIES_SHA256, "meta": x.query_meta(qs)},
                  "git": c.git_state(), "repetitions": {"R01": "ejecutada", **NOT_EXECUTED}, "repetitions_reason": D8_REASON}
    r0_dir = c.run_dir("REC-R0-D8-01-R01")
    c.write_json(r0_dir / "config.json", {"run_id": "REC-R0-D8-01-R01", "retriever": "R0 BM25", **common_cfg,
                                          "bm25": {"engine": "SQLite FTS5 (Python sqlite3)", "sqlite_version": sqlite3.sqlite_version,
                                                   "tokenize": "unicode61 remove_diacritics 2", "stopwords": None,
                                                   "query": "OR of the distinct \\w+ tokens of the query, each quoted",
                                                   "k1_b": "FTS5 bm25() defaults (k1 = 1.2, b = 0.75)", "k": x.K,
                                                   "ties": "bm25 then chunk_id"}})
    c.write_json(r0_dir / "ranking.json", {"run_id": "REC-R0-D8-01-R01", "k": x.K, "rankings": r0})
    c.write_checksums(r0_dir)

    r1 = r1_ranking("R01")
    r2 = {}
    for qid in r0:
        scores: dict[str, float] = {}
        for ranking in (r0[qid][:RRF_CANDIDATES], r1.get(qid, [])[:RRF_CANDIDATES]):
            for item in ranking:
                scores[item["chunk_id"]] = scores.get(item["chunk_id"], 0.0) + 1.0 / (RRF_K + item["rank"])
        fused = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:FINAL]
        r2[qid] = [{"rank": i + 1, "chunk_id": cid, "score": s} for i, (cid, s) in enumerate(fused)]
    r2_dir = c.run_dir("REC-R2-D8-01-R01")
    c.write_json(r2_dir / "config.json", {"run_id": "REC-R2-D8-01-R01", "retriever": "R2 RRF(R0, R1)", **common_cfg,
                                          "rrf": {"k": RRF_K, "candidates_per_retriever": RRF_CANDIDATES, "final": FINAL,
                                                  "inputs": ["REC-R0-D8-01-R01", "REC-R1-D8-01-R01"],
                                                  "ties": "score then chunk_id"}})
    c.write_json(r2_dir / "ranking.json", {"run_id": "REC-R2-D8-01-R01", "k": FINAL, "rankings": r2})
    c.write_checksums(r2_dir)
    print("R0 queries", len(r0), "| R2 queries", len(r2), "| sqlite", sqlite3.sqlite_version)
    return 0


# ---- metrics --------------------------------------------------------------------------------------------------

def per_query_metrics(ranked: list[str], rel: dict[str, int]) -> dict:
    top5, top10 = ranked[:5], ranked[:10]
    hits5 = sum(1 for cid in top5 if rel.get(cid, 0) >= 1)
    rr = next((1 / (i + 1) for i, cid in enumerate(top10) if rel.get(cid, 0) >= 1), 0.0)
    dcg = sum(rel.get(cid, 0) / log2(i + 2) for i, cid in enumerate(top10))
    ideal = sorted(rel.values(), reverse=True)[:10]
    idcg = sum(g / log2(i + 2) for i, g in enumerate(ideal))
    relevant = sum(1 for g in rel.values() if g >= 1)
    return {"recall@5": hits5 / min(relevant, 5), "precision@5": hits5 / 5, "mrr@10": rr, "ndcg@10": dcg / idcg if idcg else 0.0,
            "relevant": relevant}


def bootstrap(values: list[float]) -> dict:
    rng = random.Random(SEED)
    n = len(values)
    means = sorted(statistics.fmean(rng.choices(values, k=n)) for _ in range(BOOTSTRAP))
    return {"low": means[int(0.025 * BOOTSTRAP)], "high": means[int(0.975 * BOOTSTRAP) - 1]}


def cmd_metrics(trial: str) -> int:
    exp, raw, frags, summary = load_export(trial)
    qrels = c.load_json(exp / "relevance" / "qrels.json")["qrels"]
    report = c.load_json(exp / "relevance" / "relevance_report.json")
    meta = {m["query_id"]: m for m in x.query_meta(x.queries())}
    evaluated = [q for q, m in meta.items() if m["conjunto"] == "evaluacion" and m["respondible"] == "Sí"]
    excluded = report["totals"]["excluded_from_aggregate"]
    used = [q for q in evaluated if q not in excluded]
    rankings = {
        "R0": {q: [i["chunk_id"] for i in r] for q, r in c.load_json(c.RESULTS / "REC-R0-D8-01-R01" / "ranking.json")["rankings"].items()},
        "R1": {q: [i["chunk_id"] for i in r] for q, r in r1_ranking("R01").items()},
        "R2": {q: [i["chunk_id"] for i in r] for q, r in c.load_json(c.RESULTS / "REC-R2-D8-01-R01" / "ranking.json")["rankings"].items()},
    }
    latency = {}
    for rec in x.RECS:
        p = c.RESULTS / x.rec_id(rec) / "summary.json"
        if p.exists():
            s = c.load_json(p)
            latency[rec] = {"total_ms": s["latency_ms"]["total_ms"], "search_ms": s["latency_ms"]["search_ms"],
                            "embed_ms": s["latency_ms"]["embed_ms"], "index_size": s["index_size"]}
    out = {}
    for name, ranking in rankings.items():
        rows = {q: per_query_metrics(ranking.get(q, []), {r["chunk_id"]: r["grade"] for r in qrels[q]["relevant"]}) for q in used}
        agg = {}
        for metric in ("recall@5", "precision@5", "mrr@10", "ndcg@10"):
            vals = [rows[q][metric] for q in used]
            agg[metric] = {"mean": statistics.fmean(vals) if vals else None, "ci95_bootstrap": bootstrap(vals) if vals else None}
        by_type = {}
        for t in sorted({meta[q]["tipo"] for q in used}):
            qs = [q for q in used if meta[q]["tipo"] == t]
            by_type[t] = {"n": len(qs), **{m: statistics.fmean(rows[q][m] for q in qs) for m in ("recall@5", "precision@5", "mrr@10", "ndcg@10")}}
        # Sensitivity (INC-0016): D0023 is not indexed (needsOcr) and is an expected document of QT23 and QT28.
        reduced = [q for q in used if q not in SENSITIVITY_EXCLUDE]
        sensitivity = {"excluded": [q for q in SENSITIVITY_EXCLUDE if q in used], "queries_evaluated": len(reduced),
                       "reason": "INC-0016: D0023 needsOcr, expected document of QT23 and QT28",
                       "aggregate": {m: statistics.fmean(rows[q][m] for q in reduced) if reduced else None
                                     for m in ("recall@5", "precision@5", "mrr@10", "ndcg@10")}}
        rid = f"REC-{name}-D8-01-R01"
        result = {"run_id": rid, "queries_evaluated": len(used), "excluded_from_aggregate": excluded,
                  "development_queries": "excluded from these metrics (used only to calibrate thresholds, T4)",
                  "no_answer_queries": "excluded (abstention, T4)", "relevance": "binary, grade 2 or 0 (team decision)",
                  "bootstrap": {"resamples": BOOTSTRAP, "seed": SEED, "unit": "query"},
                  "aggregate": agg, "by_type": by_type, "sensitivity_without_d0023_queries": sensitivity, "per_query": rows}
        if name == "R1":
            result["latency_by_rec"] = latency
            meds = [v["total_ms"]["median"] for v in latency.values() if v["total_ms"]["median"] is not None]
            p95s = [v["total_ms"]["p95"] for v in latency.values() if v["total_ms"]["p95"] is not None]
            result["latency_across_recs"] = {"recs": list(latency), "median_of_medians_ms": statistics.median(meds) if meds else None,
                                             "median_range_ms": [min(meds), max(meds)] if meds else None,
                                             "median_of_p95_ms": statistics.median(p95s) if p95s else None,
                                             "p95_range_ms": [min(p95s), max(p95s)] if p95s else None}
        else:
            result["repetitions"] = {"R01": "ejecutada", **NOT_EXECUTED}
            result["repetitions_reason"] = D8_REASON
        run = c.run_dir(rid)
        c.write_json(run / "metrics.json", result)
        c.write_checksums(run)
        out[name] = {m: round(v["mean"], 4) if v["mean"] is not None else None for m, v in agg.items()}
    print("queries evaluated:", len(used), "excluded:", excluded)
    for name, v in out.items():
        print(name, v)
    return 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--trial" not in argv:
        raise SystemExit("--trial is required (e.g. --trial T02)")
    i = argv.index("--trial"); trial = argv[i + 1]; del argv[i:i + 2]
    commands = {"relevance": cmd_relevance, "rank": cmd_rank, "metrics": cmd_metrics}
    if len(argv) != 1 or argv[0] not in commands:
        raise SystemExit(__doc__)
    sys.exit(commands[argv[0]](trial))
