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
    # Same fragments and same queries for R0, R1 and R2.
    fragment_ids = {chunk_id(u, f["ordinal"]) for u, fs in frags.items() for f in fs}
    consistency = {
        "fragments_in_export": len(fragment_ids),
        "queries_evaluated": used,
        "all_methods_rank_every_evaluated_query": {n: all(q in r for q in used) for n, r in rankings.items()},
        "ranked_ids_within_exported_fragments": {n: all(cid in fragment_ids for q in used for cid in r.get(q, [])) for n, r in rankings.items()},
        "qrels_within_exported_fragments": all(rel["chunk_id"] in fragment_ids for q in used for rel in qrels[q]["relevant"]),
        "r1_index_size_per_rec": {rec: v["index_size"]["active_chunks"] for rec, v in latency.items()},
    }
    consistency["passed"] = (all(consistency["all_methods_rank_every_evaluated_query"].values())
                             and all(consistency["ranked_ids_within_exported_fragments"].values())
                             and consistency["qrels_within_exported_fragments"]
                             and all(n == len(fragment_ids) for n in consistency["r1_index_size_per_rec"].values()))
    out, comparison = {}, {}
    for name, ranking in rankings.items():
        rows = {q: per_query_metrics(ranking.get(q, []), {r["chunk_id"]: r["grade"] for r in qrels[q]["relevant"]}) for q in used}
        agg = {}
        for metric in ("recall@5", "precision@5", "mrr@10", "ndcg@10"):
            vals = [rows[q][metric] for q in used]
            agg[metric] = {"mean": statistics.fmean(vals) if vals else None, "ci95_bootstrap": bootstrap(vals) if vals else None}
        by_type = {}
        for t in sorted({meta[q]["tipo"] for q in used}):
            qs = [q for q in used if meta[q]["tipo"] == t]
            by_type[t] = {"n": len(qs), **{m: {"mean": statistics.fmean(rows[q][m] for q in qs),
                                                "ci95_bootstrap": bootstrap([rows[q][m] for q in qs])}
                                            for m in ("recall@5", "precision@5", "mrr@10", "ndcg@10")}}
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
        comparison[name] = {"aggregate": agg, "by_type": by_type, "sensitivity_without_d0023_queries": sensitivity}

    # Separate OCR accuracy report (information only; OCR queries are judged at document level).
    ocr = [{"query_id": e["query_id"], "conjunto": e["conjunto"], "unit_id": p["unit_id"],
            "passage_in_app_ocr": p.get("located_words_casefold"),
            **{k: (p.get("ocr_accuracy_vs_reference") or {}).get(k) for k in ("accuracy", "wer", "ref_words", "hyp_words", "edits")}}
           for e in report["queries"] if e["level"] == "documento" for p in e["passages"]]
    ev_acc = [o["accuracy"] for o in ocr if o["conjunto"] == "evaluacion" and o["accuracy"] is not None]
    r1 = c.load_json(c.RESULTS / "REC-R1-D8-01-R01" / "metrics.json")
    c.write_json(exp / "metrics_comparison.json", {
        "run_id": x.exp_id(trial), "methods": ["R0", "R1", "R2"], "consistency": consistency,
        "bootstrap": {"resamples": BOOTSTRAP, "seed": SEED, "unit": "query"}, "relevance": "binary, grade 2 or 0",
        "comparison": comparison,
        "latency_r1_vs_index": {"fragments_in_index": len(fragment_ids), "by_rec": latency,
                                "across_recs": r1.get("latency_across_recs"), "threshold_p95_ms": 1000},
        "ocr_accuracy": {"note": "word accuracy of the app OCR output vs ocr_referencia; information only",
                         "evaluation_mean_accuracy": statistics.fmean(ev_acc) if ev_acc else None,
                         "evaluation_below_0_90": sum(1 for a in ev_acc if a < 0.9), "rows": ocr}})
    c.write_checksums(exp)
    print("consistency passed:", consistency["passed"], "| fragments", len(fragment_ids), "| queries", len(used))
    print("queries evaluated:", len(used), "excluded:", excluded)
    for name, v in out.items():
        print(name, v)
    return 0 if consistency["passed"] else 1


def paired_bootstrap(a: list[float], b: list[float]) -> dict:
    """Mean of a-b and 95 % CI resampling queries (same indices for both methods), fixed seed."""
    rng = random.Random(SEED)
    n = len(a)
    diffs = [x_ - y_ for x_, y_ in zip(a, b)]
    means = sorted(statistics.fmean(diffs[i] for i in rng.choices(range(n), k=n)) for _ in range(BOOTSTRAP))
    return {"mean": statistics.fmean(diffs), "ci95_bootstrap": {"low": means[int(0.025 * BOOTSTRAP)], "high": means[int(0.975 * BOOTSTRAP) - 1]},
            "n": n}


def cmd_analysis(trial: str) -> int:
    """First relevant rank per method (exact-match and OCR queries), R0 top-5 failure causes, paired bootstrap."""
    exp, raw, frags, summary = load_export(trial)
    comp_path = exp / "metrics_comparison.json"
    comp = c.load_json(comp_path)
    qrels = c.load_json(exp / "relevance" / "qrels.json")["qrels"]
    report = {e["query_id"]: e for e in c.load_json(exp / "relevance" / "relevance_report.json")["queries"]}
    qs = {q["query_id"]: q for q in x.queries()}
    meta = {m["query_id"]: m for m in x.query_meta(list(qs.values()))}
    manifest = {u["unit_id"]: u for u in x.manifest()}
    rankings = {
        "R0": {q: [i["chunk_id"] for i in r] for q, r in c.load_json(c.RESULTS / "REC-R0-D8-01-R01" / "ranking.json")["rankings"].items()},
        "R1": {q: [i["chunk_id"] for i in r] for q, r in r1_ranking("R01").items()},
        "R2": {q: [i["chunk_id"] for i in r] for q, r in c.load_json(c.RESULTS / "REC-R2-D8-01-R01" / "ranking.json")["rankings"].items()},
    }
    depth = {"R0": x.K, "R1": x.K, "R2": FINAL}
    canon = {u: (raw / f"canonical_{u}.md").read_text(encoding="utf-8") for u in frags if (raw / f"canonical_{u}.md").exists()}
    norm = {u: ws_norm(t, True)[0].casefold() for u, t in canon.items()}

    rows = []
    for t in ("Coincidencia exacta", "OCR"):
        for qid in sorted(q for q, m in meta.items() if m["tipo"] == t and m["conjunto"] == "evaluacion"):
            rel = {r["chunk_id"] for r in qrels[qid]["relevant"]}
            row = {"query_id": qid, "tipo": t, "relevant": len(rel), "documents": report[qid]["documents"]}
            for name, r in rankings.items():
                pos = next((i + 1 for i, cid in enumerate(r.get(qid, [])) if cid in rel), None)
                row[f"first_relevant_{name}"] = pos if pos is not None else f"fuera del top-{depth[name]}"
            r0_pos = row["first_relevant_R0"]
            if not isinstance(r0_pos, int) or r0_pos > 5:
                docs = report[qid]["documents"]
                top5 = rankings["R0"].get(qid, [])[:5]
                passages = [p.strip() for p in qs[qid]["pasaje_esperado"].split("|") if p.strip()]
                elsewhere = sorted({u for p in passages for u, t_ in norm.items()
                                    if u not in docs and ws_norm(p, True)[0].casefold() in t_})
                same_doc_top5 = sum(1 for cid in top5 if cid.split("#")[0] in docs)
                if t == "OCR":
                    cause = "OCR: la salida de la app difiere de la referencia" if not all(
                        p.get("located_words_casefold") for p in report[qid]["passages"]) else "OCR: pasaje presente en la salida de la app"
                elif elsewhere:
                    cause = "texto repetido en otros documentos"
                elif same_doc_top5:
                    cause = "texto repetido dentro del mismo documento (otros fragmentos del documento esperado en el top-5)"
                else:
                    cause = "otro: el top-5 de R0 son fragmentos de otros documentos sin el pasaje"
                row["r0_top5_failure"] = {"cause": cause, "passage_in_other_documents": elsewhere,
                                          "top5_from_expected_document": same_doc_top5,
                                          "expected_document_format": [manifest[u]["formato"] for u in docs],
                                          "expected_document_group": [manifest[u]["grupo"] for u in docs]}
            rows.append(row)
    qt15_16 = {q: {"tipo": meta[q]["tipo"], **{f"first_relevant_{n}": next((i + 1 for i, cid in enumerate(r.get(q, []))
                                                                              if cid in {x_["chunk_id"] for x_ in qrels[q]["relevant"]}), f"fuera del top-{depth[n]}")
                                               for n, r in rankings.items()}} for q in ("QT15", "QT16")}

    per_query = {n: c.load_json(c.RESULTS / f"REC-{n}-D8-01-R01" / "metrics.json")["per_query"] for n in ("R0", "R1", "R2")}
    used = comp["consistency"]["queries_evaluated"]
    reduced = [q for q in used if q not in SENSITIVITY_EXCLUDE]
    pairs = (("R1", "R0"), ("R1", "R2"), ("R2", "R0"))
    paired = {}
    for label, qset in (("global", used), ("sin_QT23_QT28", reduced)):
        paired[label] = {f"{a}-{b}": {m: paired_bootstrap([per_query[a][q][m] for q in qset], [per_query[b][q][m] for q in qset])
                                       for m in ("recall@5", "mrr@10", "ndcg@10")} for a, b in pairs}
    comp["first_relevant_rank"] = {"note": "posición del primer fragmento relevante; R0/R1 hasta top-50, R2 hasta top-10",
                                   "rows": rows, "qt15_qt16": qt15_16,
                                   "qt15_qt16_note": "QT15 y QT16 son de paráfrasis, no de coincidencia exacta ni OCR"}
    comp["paired_bootstrap"] = {"resamples": BOOTSTRAP, "seed": SEED, "unit": "query (mismos índices para ambos métodos)",
                                "results": paired}
    c.write_json(comp_path, comp)
    c.write_checksums(exp)
    for r in rows:
        print(r["query_id"], r["tipo"], r["relevant"], r["first_relevant_R0"], r["first_relevant_R1"], r["first_relevant_R2"],
              (r.get("r0_top5_failure") or {}).get("cause", ""), (r.get("r0_top5_failure") or {}).get("passage_in_other_documents", ""))
    print("QT15/QT16", qt15_16)
    for label, d in paired.items():
        for pair, ms in d.items():
            print(label, pair, {m: f"{v['mean']:+.3f} [{v['ci95_bootstrap']['low']:+.3f}, {v['ci95_bootstrap']['high']:+.3f}]" for m, v in ms.items()})
    return 0


def cmd_sensitivity(trial: str) -> int:
    """Post hoc sensitivities (after seeing the results): OCR passages found in text documents, and document-level Recall@5."""
    exp, raw, frags, summary = load_export(trial)
    comp_path = exp / "metrics_comparison.json"
    comp = c.load_json(comp_path)
    qrels = c.load_json(exp / "relevance" / "qrels.json")["qrels"]
    report = {e["query_id"]: e for e in c.load_json(exp / "relevance" / "relevance_report.json")["queries"]}
    qs = {q["query_id"]: q for q in x.queries()}
    manifest = {u["unit_id"]: u for u in x.manifest()}
    used = comp["consistency"]["queries_evaluated"]
    rankings = {
        "R0": {q: [i["chunk_id"] for i in r] for q, r in c.load_json(c.RESULTS / "REC-R0-D8-01-R01" / "ranking.json")["rankings"].items()},
        "R1": {q: [i["chunk_id"] for i in r] for q, r in r1_ranking("R01").items()},
        "R2": {q: [i["chunk_id"] for i in r] for q, r in c.load_json(c.RESULTS / "REC-R2-D8-01-R01" / "ranking.json")["rankings"].items()},
    }
    text_units = [u for u in frags if manifest[u]["formato"] in ("pdf", "docx", "txt") and (raw / f"canonical_{u}.md").exists()]
    canon = {u: (raw / f"canonical_{u}.md").read_text(encoding="utf-8") for u in text_units}

    # 1. OCR passages that also appear verbatim (same rules as the main qrels) in fragments of text documents.
    ocr_rows, extended = [], {q: {r["chunk_id"]: r["grade"] for r in qrels[q]["relevant"]} for q in qrels}
    for qid, e in sorted(report.items()):
        if e["level"] != "documento":
            continue
        passages = [p for p in qs[qid]["pasaje_esperado"].split("|") if p.strip()]
        hits = {}
        for p in passages:
            for u in text_units:
                level, found = locate(p, canon[u])
                for start, end in found:
                    for f in frags[u]:
                        if f["start_byte"] < end and start < f["end_byte"]:
                            hits.setdefault(u, set()).add(chunk_id(u, f["ordinal"]))
        for cids in hits.values():
            for cid in cids:
                extended[qid][cid] = GRADE
        ocr_rows.append({"query_id": qid, "conjunto": e["conjunto"], "expected_image": e["documents"],
                         "text_documents_with_passage": sorted(hits), "added_fragments": sorted(cid for v in hits.values() for cid in v)})

    def aggregate(qset, rel_of):
        out = {}
        for name, r in rankings.items():
            rows = {q: per_query_metrics(r.get(q, []), rel_of(q)) for q in qset}
            out[name] = {m: statistics.fmean(rows[q][m] for q in qset) for m in ("recall@5", "precision@5", "mrr@10", "ndcg@10")}
        return out
    main = aggregate(used, lambda q: {r["chunk_id"]: r["grade"] for r in qrels[q]["relevant"]})
    ext = aggregate(used, lambda q: extended[q])
    comp["sensitivity_ocr_passage_in_text_documents"] = {
        "post_hoc": True,
        "note": "post hoc, hecha tras ver los resultados; los qrels principales no cambian. Cuenta además como relevantes los "
                "fragmentos de documentos de texto donde el pasaje de una consulta OCR aparece textualmente (mismas reglas de "
                "localización que los qrels principales)",
        "ocr_queries": ocr_rows, "queries_evaluated": len(used),
        "aggregate_main": main, "aggregate_extended": ext,
        "difference_extended_minus_main": {n: {m: ext[n][m] - main[n][m] for m in main[n]} for n in main}}

    # 2. Document-level Recall@5: is any fragment of each expected (indexed) document in the top-5?
    doc_rows, doc_agg = {}, {}
    for name, r in rankings.items():
        vals = []
        for q in used:
            docs = [u for u in report[q]["documents"] if report[q]["document_status"].get(u) == "indexed"]
            top5_docs = {cid.split("#")[0] for cid in r.get(q, [])[:5]}
            v = sum(1 for u in docs if u in top5_docs) / min(len(docs), 5) if docs else None
            doc_rows.setdefault(q, {})[name] = v
            if v is not None:
                vals.append(v)
        doc_agg[name] = {"mean": statistics.fmean(vals), "ci95_bootstrap": bootstrap(vals), "n": len(vals)}
    comp["sensitivity_document_level_recall5"] = {
        "post_hoc": True,
        "definition": "por consulta: documentos esperados indexados con algún fragmento en el top-5 / min(documentos esperados indexados, 5); "
                      "D0023 (no indexado, INC-0016) no cuenta en el denominador",
        "aggregate": doc_agg, "per_query": doc_rows}
    c.write_json(comp_path, comp)
    c.write_checksums(exp)
    for r in ocr_rows:
        print(r["query_id"], r["conjunto"], r["expected_image"], "text docs:", r["text_documents_with_passage"], "fragments:", r["added_fragments"])
    for n in main:
        print(n, "main", {m: round(v, 3) for m, v in main[n].items()}, "| extended", {m: round(v, 3) for m, v in ext[n].items()},
              "| diff", {m: round(ext[n][m] - main[n][m], 3) for m in main[n]})
    for n, v in doc_agg.items():
        print(n, "doc-level Recall@5", round(v["mean"], 3), [round(v["ci95_bootstrap"]["low"], 3), round(v["ci95_bootstrap"]["high"], 3)])
    return 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--trial" not in argv:
        raise SystemExit("--trial is required (e.g. --trial T02)")
    i = argv.index("--trial"); trial = argv[i + 1]; del argv[i:i + 2]
    commands = {"relevance": cmd_relevance, "rank": cmd_rank, "metrics": cmd_metrics, "analysis": cmd_analysis,
                "sensitivity": cmd_sensitivity}
    if len(argv) != 1 or argv[0] not in commands:
        raise SystemExit(__doc__)
    sys.exit(commands[argv[0]](trial))
