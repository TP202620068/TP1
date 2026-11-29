"""T5 (GEN): generation with the 6 candidate SLM profiles on the T02 index (GenerationTest).

Device steps, one per approval:
  python -I eval/scripts/gen.py apks                       clean-build APK record -> configs/apk_gen_T01.json (PC)
  python -I eval/scripts/gen.py install-test               adb install -r -t of the test APK only (index and app kept)
  python -I eval/scripts/gen.py verify-apks                SHA-256 of both installed base.apk vs the record
  python -I eval/scripts/gen.py provision --profile CODE   push one GGUF, verify and keep it in noBackupFilesDir/eval-models
  python -I eval/scripts/gen.py thermal-check --label L    battery temperature and thermal status (read-only)
  python -I eval/scripts/gen.py temp-baseline              T0 of the current session (TP1_SESSION), after its rest
  python -I eval/scripts/gen.py wait-temp --profile CODE --rec R0x   >= 5 min since the last run and T0 +/- 2 C (max 30 min)
  python -I eval/scripts/gen.py run --profile CODE --rec R0x         one GEN-<CODE>-D8-01-R0x run
PC only:
  python -I eval/scripts/gen.py summary --profile CODE --rec R0x
  python -I eval/scripts/gen.py template                   Corpus/respuestas_p100.csv (query_id, respondible; rest empty)
  python -I eval/scripts/gen.py review-sheet               Corpus/revision_gen_p100.csv from R01 answers (local, not versioned)
  python -I eval/scripts/gen.py order --rec R0x            profile order of a session (rotated by 2 per repetition)
Query texts and answers reach the PC only as local files (answers.json, prompts.json are .gitignored); versioned
files hold ids, timings and SHA-256. Fixed seed 42 (INC-0023); candidates via the ModelManager seam (INC-0024).
"""
from __future__ import annotations

import csv
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import abstention as ab  # noqa: E402
import common as c  # noqa: E402
import device_info as di  # noqa: E402
import device_run as d  # noqa: E402
import exp_ens  # noqa: E402
import exp_p100 as x  # noqa: E402

TEST = "com.example.tp1.eval.GenerationTest"
SETUP = "GEN-SETUP-D8-01-T01"
STAGING = "/data/local/tmp/tp1-gen"
APK_RECORD = c.CONFIGS / "apk_gen_T01.json"
INDEX_RUN = "EXP-P100-D8-01-T02"
PROFILES = ["LFM25-REF", "QWEN35-OPT", "GEMMA3-REF", "LFM25-OPT", "QWEN35-REF", "GEMMA3-OPT"]  # R01 order
RECS = ("R01", "R02", "R03")
SEED, MAX_NEW_TOKENS = 42, 256
# INC-0026: maximum wait for T0 +/- 2 C reduced from 30 to 10 min (delivery deadline), from GEMMA3-REF R01 on.
WAIT_MAX_S = 10 * 60
WARMUP = ["QD01", "QD02", "QD03"]
SAMPLING = {"source": "app profile Lfm25_230M.kt:16-23 (the app's only sampling profile; same for the 6 candidates, as in T1)",
            "temperature": 0.1, "top_k": 50, "repetition_penalty": 1.05, "repetition_window": 64,
            "frequency_penalty": 0.0, "presence_penalty": 0.0}
ANSWERS = x.CORPUS / "respuestas_p100.csv"
REVIEW = x.CORPUS / "revision_gen_p100.csv"
ANSWER_COLUMNS = ["query_id", "respondible", "respuesta_referencia", "hechos_esperados", "terminos_clave",
                  "tratamiento_sin_respuesta", "responsable", "revisor", "estado", "observaciones"]


def run_id(profile: str, rec: str) -> str:
    return f"GEN-{profile}-D8-01-{rec}"


def order(rec: str) -> list[str]:
    shift = 2 * RECS.index(rec)
    return PROFILES[shift:] + PROFILES[:shift]


def artifact(profile: str) -> dict:
    art = c.artifacts()[profile]
    assert art.get("role") == "candidate", profile
    return art


def payload_artifact(art: dict) -> dict:
    return {"file": art["file"], "url": f"https://huggingface.co/{art['repo']}/resolve/{art['revision']}/{art['file']}",
            "bytes": art["bytes"], "sha256": art["sha256"],
            "require_single_leading_bos": art["require_single_leading_bos"]}


def evaluation_ids(qs: list[dict]) -> list[str]:
    return [q["query_id"] for q in qs if q["conjunto"] == "evaluacion"]


# ---- APKs -----------------------------------------------------------------------------------------------------

def cmd_apks() -> int:
    if APK_RECORD.exists():
        raise SystemExit(f"{APK_RECORD.name} already exists")
    t02 = c.load_json(c.CONFIGS / "apk_ens_T02.json")
    out = {"recorded": c.now_iso(), "git": c.git_state(), "build": "gradlew clean assembleDebug assembleDebugAndroidTest",
           **exp_ens.toolchain()}
    for key, path in exp_ens.APKS.items():
        out[key] = {"path": path.relative_to(c.REPO).as_posix(), "bytes": path.stat().st_size, "sha256": c.sha256_file(path)}
        print(key, out[key])
    if out["git"]["sut_dirty_app_src_main"]:
        raise SystemExit("app/src/main is modified; refusing to record")
    out["app_matches_t02"] = out["app"]["sha256"] == t02["app"]["sha256"]
    print("app APK matches T02 (1449b71d...):", out["app_matches_t02"])
    c.write_json(APK_RECORD, out)
    return 0 if out["app_matches_t02"] else 1


def cmd_verify_apks() -> int:
    apks = c.load_json(APK_RECORD)
    ok = True
    for package, key in ((d.APP, "app"), (x.TEST_APP, "test")):
        got = x.installed_sha(package)
        print(f"{package}: device {got} expected {apks[key]['sha256']}", "OK" if got == apks[key]["sha256"] else "MISMATCH")
        ok &= got == apks[key]["sha256"]
    return 0 if ok else 1


def cmd_install_test() -> int:
    apks = c.load_json(APK_RECORD)
    path = c.REPO / apks["test"]["path"]
    if c.sha256_file(path) != apks["test"]["sha256"]:
        raise SystemExit("local test APK differs from the record")
    print(c.adb("install", "-r", "-t", str(path)).strip())
    return cmd_verify_apks()


# ---- provisioning ---------------------------------------------------------------------------------------------

def cmd_provision(profile: str) -> int:
    art = artifact(profile)
    local = c.CACHE / art["repo"].replace("/", "__") / art["revision"] / art["file"]
    if c.sha256_file(local) != art["sha256"]:
        raise SystemExit(f"local {art['file']} hash mismatch")
    run = c.run_dir(SETUP)
    c.adb("shell", "mkdir", "-p", STAGING)
    c.adb("push", str(local), f"{STAGING}/{art['file']}")
    c.adb("shell", "chmod", "644", f"{STAGING}/{art['file']}")
    c.adb("shell", "run-as", d.APP, "cp", f"{STAGING}/{art['file']}", f"cache/{art['file']}")
    c.adb("shell", "rm", "-f", f"{STAGING}/{art['file']}")
    c.adb("shell", "rmdir", STAGING, check=False)
    ok = x.instrument(run, f"provision_{profile}", f"{SETUP}_{profile}.json",
                           {"phase": "provision", "run_id": SETUP, "artifact": payload_artifact(art)}, test=TEST)
    x.pull(SETUP, run)
    rec = c.load_json(run / "raw" / f"provision_{art['file']}.json")
    print(profile, rec)
    left = c.adb("shell", "ls", STAGING, check=False).strip()
    print("staging dir left:", left or "none")
    return 0 if ok and rec["verified"] else 1


# ---- thermal (one T0 per session) -----------------------------------------------------------------------------

def thermal_path() -> Path:
    return c.run_dir(SETUP) / "thermal.json"


def thermal() -> dict:
    p = thermal_path()
    return c.load_json(p) if p.exists() else {"t0_by_session": {}, "events": []}


def cmd_thermal_check(label: str) -> int:
    bat, st = di.battery(), x.thermal_status()
    th = thermal()
    th["events"].append({"step": f"check_{label}", "time": c.now_iso(), "battery_c": bat["temperature_c"],
                         "battery_level_pct": bat["level_pct"], "thermal_status": st})
    c.write_json(thermal_path(), th)
    print(f"{label}: battery {bat['temperature_c']} C, level {bat['level_pct']} %, thermal status {st}")
    return 0


def cmd_temp_baseline() -> int:
    th = thermal()
    sid = c.session_record()["session_id"]
    if sid in th["t0_by_session"]:
        raise SystemExit(f"T0 already recorded for {sid}")
    bat = di.battery()
    th["t0_by_session"][sid] = {"session_id": sid, "time": c.now_iso(), "epoch": time.time(), "battery_c": bat["temperature_c"],
                                "battery_level_pct": bat["level_pct"], "thermal_status": x.thermal_status()}
    c.write_json(thermal_path(), th)
    print("T0", th["t0_by_session"][sid])
    return 0


def cmd_wait_temp(profile: str, rec: str) -> int:
    th = thermal()
    sid = c.session_record()["session_id"]
    t0 = th["t0_by_session"].get(sid)
    if t0 is None:
        raise SystemExit(f"no T0 for {sid}")
    last_end = max((e["end_epoch"] for e in th["events"] if e.get("step", "").startswith("gen_")), default=None)
    start, samples = time.time(), []
    while True:
        now, t = time.time(), x.battery_c()
        samples.append({"t_s": round(now - start), "battery_c": t})
        rested = last_end is None or now - last_end >= x.REST_MIN_S
        within = abs(t - t0["battery_c"]) <= x.T_TOLERANCE_C
        print(f"{c.now_iso()} battery {t} C (T0 {t0['battery_c']}); rested={rested} within={within}", flush=True)
        if rested and within:
            result = "reached"
            break
        if now - start >= WAIT_MAX_S:
            result = "timeout"
            break
        time.sleep(x.POLL_S)
    th["events"].append({"step": f"wait_{profile}_{rec}", "session_id": sid, "result": result, "t0_c": t0["battery_c"],
                         "final_c": t, "waited_s": round(time.time() - start), "samples": samples, "end": c.now_iso()})
    c.write_json(thermal_path(), th)
    if result == "timeout":
        print(f"T0 +/- 2 C not reached in {WAIT_MAX_S // 60} min: the run goes ahead (INC-0026); the temperature is recorded.")
    return 0


# ---- one GEN run ----------------------------------------------------------------------------------------------

def cmd_run(profile: str, rec: str) -> int:
    if profile not in PROFILES or rec not in RECS:
        raise SystemExit("unknown --profile or --rec")
    rid = run_id(profile, rec)
    run = c.RESULTS / rid
    if (run / "summary.json").exists():
        raise SystemExit(f"{rid} already exists")
    apks = c.load_json(APK_RECORD)
    git = x.check_sut(apks)
    qs = x.queries()
    art = artifact(profile)
    th = thermal()
    sid = c.session_record()["session_id"]
    wait = next((e for e in reversed(th["events"]) if e.get("step") == f"wait_{profile}_{rec}" and e.get("session_id") == sid), None)
    run = c.run_dir(rid)
    c.write_json(run / "config.json", {
        "run_id": rid, "phase": "T5", "profile": profile, "repetition": rec, "device_id": "D8-01", "started": c.now_iso(),
        "git": git, "session": c.session_record(), "apks": apks, "gguf": {k: art[k] for k in ("code", "model", "file", "bytes", "sha256", "quant")},
        "embedding_artifact": c.artifacts()["JINA5N"], "index_run_id": INDEX_RUN,
        "retrieval": "R1, DocumentRetriever k = RAG_CHUNKS (10), selectRagMatches (A2, tau 0.55), unchanged app rule",
        "generation": {"system_prompt": "com.example.tp1.chat.CHAT_SYSTEM_PROMPT", "sampling": SAMPLING, "seed": SEED,
                       "seed_note": "fixed seed instead of the app's -1 (random), INC-0023", "max_new_tokens": MAX_NEW_TOKENS,
                       "context_tokens": 4096, "deadline_ms": 120000, "threads": "availableProcessors().coerceIn(1, 4)",
                       "per_query": "retrieval -> open SLM -> prepareChatRequest -> generate -> close (as ChatViewModel)"},
        "queries": {"file": "Corpus/consultas_p100.csv", "sha256": x.QUERIES_SHA256, "measured": evaluation_ids(qs),
                    "warmup": WARMUP, "meta": x.query_meta(qs)},
        "thermal": {"t0": th["t0_by_session"].get(sid), "wait": wait, "start_battery_c": x.battery_c(),
                    "start_thermal_status": x.thermal_status()},
        "session_order": order(rec)})
    payload = {"phase": "generate", "rec_run_id": rid, "index_run_id": INDEX_RUN, "seed": SEED, "max_new_tokens": MAX_NEW_TOKENS,
               "artifact": payload_artifact(art), "sampling": SAMPLING, "warmup_query_ids": WARMUP,
               "measured_query_ids": evaluation_ids(qs), "queries": [{"query_id": q["query_id"], "texto": q["texto"]} for q in qs]}
    ok = x.instrument(run, "generate", f"{rid}.json", payload, test=TEST)
    th = thermal()
    th["events"].append({"step": f"gen_{profile}_{rec}", "session_id": sid, "end": c.now_iso(), "end_epoch": time.time(),
                         "end_battery_c": x.battery_c(), "end_thermal_status": x.thermal_status()})
    c.write_json(thermal_path(), th)
    x.pull(rid, run)
    s = summarize(profile, rec)
    print(rid, "OK" if s["passed"] else "CHECK", s["checks"])
    return 0 if ok and s["passed"] else 1


def _ms(a, b):
    return None if a is None or b is None else (b - a) / 1e6


def _agg(vals):
    v = [x_ for x_ in vals if x_ is not None]
    return {"n": len(v), "median": statistics.median(v) if v else None, "p95": exp_ens._pct(v, 95) if v else None,
            "max": max(v) if v else None}


def summarize(profile: str, rec: str) -> dict:
    rid = run_id(profile, rec)
    run = c.RESULTS / rid
    raw = run / "raw"
    cfg = c.load_json(run / "config.json")
    gen = c.load_json(raw / "generation.json")
    recs = [r for r in gen["records"] if not r["warmup"]]
    # Expected selection: the app rule on the T3 R1 export (deterministic across REC runs).
    r1 = {r["query_id"]: r["results"] for r in c.load_json(c.RESULTS / "REC-R1-D8-01-R01" / "raw" / "retrieval_r1.json")["records"]
          if not r["warmup"]}
    rows, mismatched, errors = [], [], []
    for r in recs:
        qid = r["query_id"]
        expected = [(m["document_id"], m["ordinal"]) for m in ab.select(r1[qid], ab.APP_TAU, True)]
        got = [(m["document_id"], m["ordinal"]) for m in r.get("selected", [])]
        if got != expected:
            mismatched.append(qid)
        if r.get("error"):
            errors.append(qid)
        gen_tokens = r.get("generated_tokens")
        decode_s = _ms(r.get("t_first_text_ns"), r.get("t_finish_ns"))
        rows.append({
            "query_id": qid, "abstention": r.get("abstention"), "selected": len(r.get("selected", [])),
            "included": r.get("included_count"), "finish_reason": r.get("finish_reason"),
            "input_tokens": r.get("input_tokens"), "generated_tokens": gen_tokens,
            "retrieval_ms": _ms(r.get("t0_ns"), r.get("t_retrieval_end_ns")),
            "load_ms": _ms(r.get("t_retrieval_end_ns"), r.get("t_load_end_ns")),
            "prepare_ms": _ms(r.get("t_load_end_ns"), r.get("t_prepare_end_ns")),
            "ttft_ms": _ms(r.get("t_request_ns"), r.get("t_first_text_ns")),
            "decode_ms": decode_s,
            "decode_tok_s": (gen_tokens - 1) / (decode_s / 1000) if gen_tokens and gen_tokens > 1 and decode_s else None,
            "close_ms": (r["t_close_ns"] / 1e6) if r.get("t_close_ns") is not None else None,
            "total_ms": _ms(r.get("t0_ns"), r.get("t_end_ns")),
            "vm_hwm_mb": (r.get("memory") or {}).get("vm_hwm_kb", 0) / 1024 if r.get("memory") else None,
            "battery_before_c": (r.get("thermal_before") or {}).get("battery_c"),
            "thermal_status_after": (r.get("thermal_after") or {}).get("thermal_status"),
            "answer_sha256": r.get("answer_sha256"), "prompt_sha256": r.get("prompt_sha256")})
    identical = None
    if rec != "R01" and (c.RESULTS / run_id(profile, "R01") / "summary.json").exists():
        first = {q["query_id"]: q["answer_sha256"] for q in c.load_json(c.RESULTS / run_id(profile, "R01") / "summary.json")["queries"]}
        identical = {q["query_id"]: first.get(q["query_id"]) == q["answer_sha256"] for q in rows}
    logs = sorted(run.glob("instrumentation_generate_*.txt"), key=lambda p: int(p.stem.rsplit("_", 1)[1]))
    setup = c.RESULTS / SETUP / "raw" / f"provision_{cfg['gguf']['file']}.json"
    checks = {
        "instrumentation_ok": bool(logs) and d.instrument_ok(logs[-1].read_text(encoding="utf-8")),
        "all_queries_measured": [r["query_id"] for r in recs] == cfg["queries"]["measured"],
        "no_errors": not errors,
        "selected_equal_to_REC_R01": not mismatched,
        "gguf_sha256_verified": setup.exists() and c.load_json(setup)["verified"] and gen["run"]["gguf_sha256"] == cfg["gguf"]["sha256"],
    }
    keys = ("retrieval_ms", "load_ms", "prepare_ms", "ttft_ms", "decode_ms", "decode_tok_s", "close_ms", "total_ms", "vm_hwm_mb")
    generated = [q for q in rows if q["abstention"] is None and q["finish_reason"]]
    summary = {"run_id": rid, "checks": checks, "passed": all(checks.values()),
               "answers_identical_to_R01": identical,
               "answers_identical_share": (sum(identical.values()) / len(identical)) if identical else None,
               "abstention": {k: sum(1 for q in rows if q["abstention"] == k) for k in ("threshold", "context_budget")},
               "generated": len(generated),
               "finish_reasons": {k: sum(1 for q in generated if q["finish_reason"] == k) for k in ("EOG", "LENGTH", "DEADLINE", "CANCELLED")},
               "partial_inclusion": [q["query_id"] for q in rows if q["included"] is not None and q["selected"] and q["included"] < q["selected"]],
               "selection_mismatches": mismatched, "errors": errors,
               "latency": {k: _agg([q[k] for q in rows if q["abstention"] is None or k == "retrieval_ms"]) for k in keys},
               "tokens": {"input": _agg([q["input_tokens"] for q in generated]), "output": _agg([q["generated_tokens"] for q in generated])},
               "thermal": {"start": gen["run"].get("thermal_start"), "end": gen["run"].get("thermal_end")},
               "queries": rows}
    kept = x.keep_previous(run)
    if kept:
        summary["supersedes"] = kept
    c.write_json(run / "summary.json", summary)
    c.write_checksums(run)
    return summary


# ---- reference answers and manual review (local, outside the repo) --------------------------------------------

def cmd_template() -> int:
    if ANSWERS.exists():
        raise SystemExit(f"{ANSWERS} already exists; not overwritten")
    qs = [q for q in x.queries() if q["conjunto"] == "evaluacion"]
    with open(ANSWERS, "x", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ANSWER_COLUMNS, lineterminator="\n")
        w.writeheader()
        for q in qs:
            w.writerow({"query_id": q["query_id"], "respondible": q["respondible"]})
    print(f"wrote {ANSWERS} ({len(qs)} rows: query_id and respondible only); sha256 {c.sha256_file(ANSWERS)}")
    return 0


REVIEW_ORDER = ["LFM25-REF", "QWEN35-OPT", "QWEN35-REF", "LFM25-OPT", "GEMMA3-REF", "GEMMA3-OPT"]
DOUBLE_PROFILES, DOUBLE_PER_PROFILE = ("LFM25-REF", "QWEN35-OPT"), 10
REVIEW_COLUMNS = ["perfil", "query_id", "respondible", "consulta", "respuesta", "fragmentos_incluidos", "doble",
                  "afirmaciones", "afirmaciones_respaldadas", "abstencion", "evaluador", "observaciones"]
# The team removed the second-annotator columns (_2): single annotation, fully reviewed (INC-0029). "doble" stays only
# as the sampling mark of the original sheet; no agreement is computed.
FIDELITY_REQUIRED = ["perfil", "query_id", "afirmaciones", "afirmaciones_respaldadas", "abstencion", "evaluador"]


def cmd_review_sheet() -> int:
    """Local fidelity sheet (outside the repo): R01 answers with text only, in REVIEW_ORDER; ~20 double-review rows."""
    import random
    if REVIEW.exists():
        raise SystemExit(f"{REVIEW} already exists; not overwritten")
    qs = {q["query_id"]: q for q in x.queries()}
    frag = {(f["unit_id"], f["ordinal"]): f["text"]
            for f in c.load_json(c.RESULTS / INDEX_RUN / "raw" / "fragments.json")["fragments"]}
    rng = random.Random(20261128)
    counts = {}
    with open(REVIEW, "x", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=REVIEW_COLUMNS, lineterminator="\n")
        w.writeheader()
        for profile in REVIEW_ORDER:
            run = c.RESULTS / run_id(profile, "R01")
            answers = {a["query_id"]: a["answer"] for a in c.load_json(run / "raw" / "answers.json")["answers"]}
            recs = [r for r in c.load_json(run / "raw" / "generation.json")["records"] if not r["warmup"]]
            rows = [r for r in recs if r.get("abstention") is None and answers.get(r["query_id"], "")]
            double = set(rng.sample([r["query_id"] for r in rows], min(DOUBLE_PER_PROFILE, len(rows)))) if profile in DOUBLE_PROFILES else set()
            for r in rows:
                q = qs[r["query_id"]]
                passages = "\n\n".join(f"[{m['unit_id']}#{m['ordinal']}]\n{frag[(m['unit_id'], m['ordinal'])]}" for m in r.get("included", []))
                w.writerow({"perfil": profile, "query_id": q["query_id"], "respondible": q["respondible"], "consulta": q["texto"],
                            "respuesta": answers[q["query_id"]], "fragmentos_incluidos": passages,
                            "doble": "sí" if q["query_id"] in double else "no"})
            counts[profile] = {"filas": len(rows), "dobles": len(double),
                               "sin_respuesta": sum(1 for r in rows if qs[r["query_id"]]["respondible"] != "Sí")}
    print(f"wrote {REVIEW} (local, not versioned; UTF-8 with BOM for spreadsheet tools)")
    for p, v in counts.items():
        print(p, v)
    return 0


def cmd_citations() -> int:
    """Automatic citation accuracy: per generated answerable query, share of included documents that are expected
    documents (T3 qrels, document level). Same included fragments in every profile, so the value must be identical."""
    import p100_eval as pe
    qrels = c.load_json(c.RESULTS / INDEX_RUN / "relevance" / "qrels.json")["qrels"]
    meta = {m["query_id"]: m for m in x.query_meta(x.queries())}
    answerable = [q for q, m in meta.items() if m["conjunto"] == "evaluacion" and m["respondible"] == "Sí"]
    out, values = {}, {}
    for profile in PROFILES:
        recs = {r["query_id"]: r for r in c.load_json(c.RESULTS / run_id(profile, "R01") / "raw" / "generation.json")["records"] if not r["warmup"]}
        per_query = {}
        for q in answerable:
            r = recs[q]
            if r.get("abstention") is not None or not r.get("included"):
                continue
            expected = {cid.split("#")[0] for cid in (x_["chunk_id"] for x_ in qrels[q]["relevant"])}
            cited = {m["unit_id"] for m in r["included"]}
            per_query[q] = {"cited_documents": len(cited), "expected_cited": len(cited & expected),
                            "accuracy": len(cited & expected) / len(cited)}
        vals = [v["accuracy"] for v in per_query.values()]
        out[profile] = {"n": len(vals), "mean": statistics.fmean(vals), "ci95_bootstrap": pe.bootstrap(vals), "per_query": per_query}
        values[profile] = per_query
    first = next(iter(values.values()))
    identical = all(v == first for v in values.values())
    comp = c.run_dir(F1_RUN)
    c.write_json(comp / "citations.json", {
        "run_id": F1_RUN, "definition": "per generated answerable query: included documents that are expected documents "
        "(T3 qrels, document level) / included documents; mean over those queries",
        "note": "the app's cited documents are the documents of the included fragments (PreparedChatRequest.documents); "
                "the model emits no citations of its own", "identical_across_profiles": identical,
        "bootstrap": {"resamples": pe.BOOTSTRAP, "seed": pe.SEED, "unit": "query"}, "profiles": out})
    c.write_checksums(comp)
    for p, v in out.items():
        print(p, round(v["mean"], 4), v["ci95_bootstrap"], "n", v["n"])
    print("identical across profiles:", identical)
    return 0 if identical else 1


def _int(v):
    v = (v or "").strip()
    return int(v) if v.isdigit() else None


def _yes(v):
    return (v or "").strip().lower() in ("sí", "si", "s", "yes", "y", "1")


def cmd_fidelity() -> int:
    """From the filled review sheet: fidelity per profile (supported / claims, answers without claims excluded),
    manual abstention on unanswerable queries and rows without evaluator. Single annotation: no _2 columns, no agreement."""
    with open(REVIEW, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [k for k in FIDELITY_REQUIRED if k not in (reader.fieldnames or [])]
        if missing:
            raise SystemExit(f"{REVIEW}: missing columns {missing}")
        rows = list(reader)
    bad = [i for i, r in enumerate(rows) if _int(r["afirmaciones"]) is None or _int(r["afirmaciones_respaldadas"]) is None
           or _int(r["afirmaciones_respaldadas"]) > _int(r["afirmaciones"])
           or (r["abstencion"] or "").strip().lower() not in ("sí", "si", "no")]
    if bad:
        raise SystemExit(f"{REVIEW}: incomplete or inconsistent rows {bad[:20]}")
    without_evaluator = sum(1 for r in rows if not (r["evaluador"] or "").strip())
    meta = {m["query_id"]: m for m in x.query_meta(x.queries())}
    unanswerable = [q for q, m in meta.items() if m["conjunto"] == "evaluacion" and m["respondible"] != "Sí"]
    result = {}
    for profile in REVIEW_ORDER:
        mine = [r for r in rows if r["perfil"] == profile]
        scored = [r for r in mine if (_int(r["afirmaciones"]) or 0) > 0 and _int(r["afirmaciones_respaldadas"]) is not None]
        macro = [_int(r["afirmaciones_respaldadas"]) / _int(r["afirmaciones"]) for r in scored]
        total = sum(_int(r["afirmaciones"]) for r in scored)
        summary = c.load_json(c.RESULTS / run_id(profile, "R01") / "summary.json")["queries"]
        gen = {q["query_id"]: q for q in summary}
        sheet = {r["query_id"]: r for r in mine}
        # Unanswerable: only a threshold abstention or a manual "sí" counts as a correct abstention. An empty answer
        # (generated, no text, so not in the sheet) is reported apart as "vacía" and is not a correct abstention.
        detail = {}
        for q in unanswerable:
            if gen[q]["abstention"] == "threshold":
                detail[q] = "umbral"
            elif q not in sheet:
                detail[q] = "vacía"
            else:
                detail[q] = "abstención manual" if _yes(sheet[q]["abstencion"]) else "responde"
        correct = sum(1 for v in detail.values() if v in ("umbral", "abstención manual"))
        result[profile] = {"answers_in_sheet": len(mine), "answers_with_claims": len(scored),
                           "fidelity_macro": statistics.fmean(macro) if macro else None,
                           "fidelity_micro": sum(_int(r["afirmaciones_respaldadas"]) for r in scored) / total if total else None,
                           "unanswerable_correct_abstention": correct / len(unanswerable),
                           "unanswerable_counts": {k: sum(1 for v in detail.values() if v == k)
                                                   for k in ("umbral", "abstención manual", "vacía", "responde")},
                           "unanswerable_detail": detail}
    run = c.run_dir(F1_RUN)
    c.write_json(run / "fidelity.json", {"run_id": F1_RUN, "sheet": "Corpus/revision_gen_p100.csv (local, not versioned)",
                                         "sheet_sha256": c.sha256_file(REVIEW), "rows": len(rows),
                                         "rows_without_evaluator": without_evaluator,
                                         "annotation": "single annotation, fully reviewed by the team; no double annotation "
                                                       "and no agreement measure (INC-0029)",
                                         "profiles": result})
    c.write_checksums(run)
    for p, v in result.items():
        print(p, {k: v[k] for k in ("answers_in_sheet", "answers_with_claims", "fidelity_macro", "fidelity_micro",
                                    "unanswerable_correct_abstention", "unanswerable_counts")})
    print("rows:", len(rows), "rows without evaluator:", without_evaluator)
    return 0 if without_evaluator == 0 else 1


F1_RUN = "GEN-F1-D8-01-R01"


def f1_tokens(text: str) -> list[str]:
    """Provisional normalization (team decision, pending Propuesta 3.7.1): NFC, casefold, \\w+ tokens."""
    import re
    import unicodedata
    return re.findall(r"\w+", unicodedata.normalize("NFC", text).casefold())


def token_f1(prediction: str, reference: str) -> float:
    from collections import Counter
    p, r = f1_tokens(prediction), f1_tokens(reference)
    if not p or not r:
        return 0.0
    common = sum((Counter(p) & Counter(r)).values())
    if common == 0:
        return 0.0
    precision, recall = common / len(p), common / len(r)
    return 2 * precision * recall / (precision + recall)


def cmd_f1() -> int:
    """F1 per profile on R01 over the 40 answerable evaluation queries; empty answers and threshold abstentions score 0."""
    import p100_eval as pe
    with open(ANSWERS, encoding="utf-8-sig", newline="") as f:
        refs = {r["query_id"]: r for r in csv.DictReader(f)}
    meta = {m["query_id"]: m for m in x.query_meta(x.queries())}
    answerable = [q for q, m in meta.items() if m["conjunto"] == "evaluacion" and m["respondible"] == "Sí"]
    unanswerable = [q for q, m in meta.items() if m["conjunto"] == "evaluacion" and m["respondible"] != "Sí"]
    missing = [q for q in answerable if refs.get(q, {}).get("estado") != "aprobada" or not refs[q]["respuesta_referencia"].strip()]
    if missing:
        raise SystemExit(f"reference answers not approved for: {missing}")
    results, per_query = {}, {}
    for profile in PROFILES:
        run = c.RESULTS / run_id(profile, "R01")
        answers = {a["query_id"]: a["answer"] for a in c.load_json(run / "raw" / "answers.json")["answers"]}
        rows = {q["query_id"]: q for q in c.load_json(run / "summary.json")["queries"]}
        scores = {q: (0.0 if rows[q]["abstention"] else token_f1(answers.get(q, ""), refs[q]["respuesta_referencia"])) for q in answerable}
        generated = [q for q in answerable if rows[q]["abstention"] is None]
        by_type = {}
        for t in sorted({meta[q]["tipo"] for q in answerable}):
            qs = [q for q in answerable if meta[q]["tipo"] == t]
            by_type[t] = {"n": len(qs), "mean": statistics.fmean(scores[q] for q in qs),
                          "ci95_bootstrap": pe.bootstrap([scores[q] for q in qs])}
        results[profile] = {
            "f1_mean": statistics.fmean(scores.values()), "ci95_bootstrap": pe.bootstrap(list(scores.values())), "n": len(scores),
            "f1_generated_only": {"n": len(generated), "mean": statistics.fmean(scores[q] for q in generated) if generated else None},
            "threshold_abstentions_answerable": sum(1 for q in answerable if rows[q]["abstention"] == "threshold"),
            "empty_answers_answerable": sum(1 for q in generated if not answers.get(q, "")),
            "by_type": by_type,
            "unanswerable_with_generated_text": sum(1 for q in unanswerable if rows[q]["abstention"] is None and answers.get(q, "")),
            "unanswerable_total": len(unanswerable)}
        per_query[profile] = scores
    run = c.run_dir(F1_RUN)
    c.write_json(run / "config.json", {
        "run_id": F1_RUN, "phase": "T5", "source_runs": [run_id(p, "R01") for p in PROFILES],
        "references": {"file": "Corpus/respuestas_p100.csv (local, not versioned)", "sha256": c.sha256_file(ANSWERS),
                       "approved_answerable": len(answerable)},
        "normalization": "NFC, casefold, \\w+ tokens; no accent stripping, no stopwords (provisional, pending Propuesta 3.7.1)",
        "rules": "token-overlap F1; empty answer = 0; threshold abstention on an answerable query = 0; mean over the 40 answerable evaluation queries",
        "bootstrap": {"resamples": pe.BOOTSTRAP, "seed": pe.SEED, "unit": "query"}, "git": c.git_state()})
    c.write_json(run / "f1.json", {"run_id": F1_RUN, "profiles": results, "per_query": per_query})
    c.write_checksums(run)
    for p, r in results.items():
        print(p, round(r["f1_mean"], 4), r["ci95_bootstrap"], "generated-only", r["f1_generated_only"], "unans-with-text", r["unanswerable_with_generated_text"])
    return 0


if __name__ == "__main__":
    argv = sys.argv[1:]

    def opt(name):
        if name in argv:
            i = argv.index(name); v = argv[i + 1]; del argv[i:i + 2]; return v
        return None

    profile, rec, label = opt("--profile"), opt("--rec"), opt("--label")
    cmds = {
        "apks": cmd_apks, "install-test": cmd_install_test, "verify-apks": cmd_verify_apks,
        "provision": lambda: cmd_provision(profile), "thermal-check": lambda: cmd_thermal_check(label or ""),
        "temp-baseline": cmd_temp_baseline, "wait-temp": lambda: cmd_wait_temp(profile, rec),
        "run": lambda: cmd_run(profile, rec),
        "summary": lambda: (print(summarize(profile, rec)["checks"]), 0)[1],
        "template": cmd_template, "review-sheet": cmd_review_sheet, "f1": cmd_f1,
        "citations": cmd_citations, "fidelity": cmd_fidelity,
        "order": lambda: (print(order(rec)), 0)[1],
    }
    if len(argv) != 1 or argv[0] not in cmds:
        raise SystemExit(__doc__)
    sys.exit(cmds[argv[0]]())
