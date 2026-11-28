"""EXP-ENS-D8-01-<TRIAL>: export fragments, vectors and R1 top-k over the ensayo corpus (CorpusExportTest).

Each device step is a separate subcommand so it can be approved on its own:
  python -I eval/scripts/exp_ens.py apks                     record clean-build APK hashes -> configs/apk_ens.json (PC only)
  python -I eval/scripts/exp_ens.py provision-jina           push Jina, run-as cp to app cache, ModelProvisioningTest
  python -I eval/scripts/exp_ens.py stage                    push corpus, run-as cp into the test APK's files/ens/, verify hashes
  python -I eval/scripts/exp_ens.py run [--trial T01]        run CorpusExportTest, pull raw/, write config/summary/checksums
  python -I eval/scripts/exp_ens.py summary [--trial T01]    recompute summary.json from raw/ (PC only)
device_info start/end snapshots are taken with device_info.py, as in T1.
"""
from __future__ import annotations

import csv
import math
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402
import device_run as d  # noqa: E402

CORPUS = c.REPO.parent / "Corpus" / "ensayo"
MANIFEST = CORPUS / "ensayo_manifest.csv"
QUERIES = CORPUS / "ensayo_queries.csv"
TEST_APP = f"{d.APP}.test"
TEST = "com.example.tp1.eval.CorpusExportTest"
PROVISION = "com.example.tp1.inference.ModelProvisioningTest"
STAGING = "/data/local/tmp/tp1-ens"
APKS = {"app": c.REPO / "app/build/outputs/apk/debug/app-debug.apk",
        "test": c.REPO / "app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk"}


def run_id(trial: str) -> str:
    return f"EXP-ENS-D8-01-{trial}"


def manifest() -> list[dict]:
    with open(MANIFEST, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        path = CORPUS / r["nuevo_nombre"]
        if path.stat().st_size != int(r["tamano_bytes"]) or c.sha256_file(path) != r["sha256"]:
            raise SystemExit(f"{r['nuevo_nombre']} differs from {MANIFEST.name}; regenerate or restore it")
    return rows


def queries() -> list[dict]:
    with open(QUERIES, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def toolchain() -> dict:
    """JDK and cargo the build used: JAVA_HOME and PATH must be the ones set for the gradlew command."""
    import os
    import shutil
    import subprocess
    home = os.environ.get("JAVA_HOME")
    if not home:
        raise SystemExit("set JAVA_HOME to the JDK used for the build before recording")
    java = Path(home) / "bin" / "java.exe"
    version = subprocess.run([str(java), "-version"], capture_output=True, text=True).stderr.strip().splitlines()
    release = {}
    if (Path(home) / "release").exists():
        for line in (Path(home) / "release").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key in ("JAVA_VERSION", "IMPLEMENTOR", "JAVA_RUNTIME_VERSION"):
                release[key] = value.strip('"')
    cargo = shutil.which("cargo")
    cargo_version = subprocess.run([cargo, "--version"], capture_output=True, text=True).stdout.strip() if cargo else None
    return {"jdk": {"java_home": home, "java_version_output": version, "release": release,
                    "jlink_present": (Path(home) / "bin" / "jlink.exe").exists()},
            "cargo": {"path": cargo, "version": cargo_version},
            "environment_workarounds": ["INC-0007: JAVA_HOME set for the gradlew command",
                                        "INC-0008: %USERPROFILE%\\.cargo\\bin prepended to PATH for the gradlew command"]}


def apk_record(trial: str) -> Path:
    """T01 kept configs/apk_ens.json; later trials record their own clean build."""
    return c.CONFIGS / ("apk_ens.json" if trial == "T01" else f"apk_ens_{trial}.json")


def cmd_apks(trial: str) -> int:
    target = apk_record(trial)
    if trial != "T01" and target.exists():
        raise SystemExit(f"{target.name} already exists")
    out = {"recorded": c.now_iso(), "trial": trial, "git": c.git_state(),
           "build": "gradlew clean assembleDebug assembleDebugAndroidTest", **toolchain()}
    for key, path in APKS.items():
        out[key] = {"path": path.relative_to(c.REPO).as_posix(), "bytes": path.stat().st_size, "sha256": c.sha256_file(path)}
        print(key, out[key])
    if out["git"]["sut_dirty_app_src_main"]:
        raise SystemExit("app/src/main is modified; refusing to record")
    print("sut_tree_app_src_main", out["git"]["sut_tree_app_src_main"])
    c.write_json(target, out)
    return 0


def cmd_provision_jina() -> int:
    art = c.artifacts()["JINA5N"]
    local = c.CACHE / art["repo"].replace("/", "__") / art["revision"] / art["file"]
    if c.sha256_file(local) != art["sha256"]:
        raise SystemExit("local Jina hash mismatch")
    c.adb("shell", "mkdir", "-p", STAGING)
    c.adb("push", str(local), f"{STAGING}/{art['file']}")
    c.adb("shell", "chmod", "644", f"{STAGING}/{art['file']}")
    c.adb("shell", "run-as", d.APP, "cp", f"{STAGING}/{art['file']}", f"cache/{art['file']}")
    c.adb("shell", "rm", "-f", f"{STAGING}/{art['file']}")
    out = d.instrument(PROVISION, {"tp1.modelInput": f"/data/user/0/{d.APP}/cache/{art['file']}", "tp1.model": "JinaV5NanoRetrieval"})
    print(out)
    ok = d.instrument_ok(out)
    remote = c.adb("shell", "run-as", d.APP, "sha256sum", f"no_backup/models/{art['file']}", check=False).split()
    print("device sha256:", remote[0] if remote else None, "expected:", art["sha256"])
    return 0 if ok and remote and remote[0] == art["sha256"] else 1


def cmd_stage() -> int:
    rows = manifest()
    c.adb("shell", "mkdir", "-p", STAGING)
    c.adb("shell", "run-as", TEST_APP, "mkdir", "-p", "files/ens")
    for r in rows:
        name = r["nuevo_nombre"]
        c.adb("push", str(CORPUS / name), f"{STAGING}/{name}")
        c.adb("shell", "chmod", "644", f"{STAGING}/{name}")
        c.adb("shell", "run-as", TEST_APP, "cp", f"{STAGING}/{name}", f"files/ens/{name}")
        c.adb("shell", "rm", "-f", f"{STAGING}/{name}")
    c.adb("shell", "rmdir", STAGING, check=False)
    listing = c.adb("shell", "run-as", TEST_APP, "sh", "-c", "'cd files/ens && sha256sum *'")
    remote = {line.split()[1]: line.split()[0] for line in listing.splitlines() if line.strip()}
    bad = [r["nuevo_nombre"] for r in rows if remote.get(r["nuevo_nombre"]) != r["sha256"]]
    extra = sorted(set(remote) - {r["nuevo_nombre"] for r in rows})
    for r in rows:
        print(r["nuevo_nombre"], remote.get(r["nuevo_nombre"]), "OK" if remote.get(r["nuevo_nombre"]) == r["sha256"] else "MISMATCH")
    if extra:
        print("unexpected files on device:", extra)
    return 1 if bad or extra else 0


def cmd_run(trial: str) -> int:
    rid = run_id(trial)
    if (c.RESULTS / rid / "summary.json").exists():
        raise SystemExit(f"{rid} already exists; use a new --trial")
    session = c.session_record()
    rows, qs = manifest(), queries()
    apks = c.load_json(apk_record(trial))
    git = c.git_state()
    if git["sut_tree_app_src_main"] != apks["git"]["sut_tree_app_src_main"] or git["sut_dirty_app_src_main"]:
        raise SystemExit("app/src/main differs from the recorded clean build")
    run = c.run_dir(rid)
    payload = {"run_id": rid, "k": 50, "reps": 3, "warmup": 1,
               "units": [{"unit_id": Path(r["nuevo_nombre"]).stem, "file": r["nuevo_nombre"], "sha256": r["sha256"]} for r in rows],
               "queries": [{"query_id": q["query_id"], "texto": q["texto"]} for q in qs]}
    c.write_json(run / "config.json", {
        "run_id": rid, "phase": "T2", "device_id": "D8-01", "started": c.now_iso(), "git": git, "session": session,
        "apks": apks, "embedding_artifact": c.artifacts()["JINA5N"],
        "corpus": {"folder": "Corpus/ensayo", "manifest_sha256": c.sha256_file(MANIFEST), "queries_sha256": c.sha256_file(QUERIES),
                   "units": len(rows), "queries": len(qs)},
        "test_payload": payload,
        "runtime": {"retriever": "DocumentRetriever.retrieve (R1, cosine)", "max_input_tokens": 1024, "backend": "CPU"}})
    c.log_event(run, "instrument CorpusExportTest")
    out = d.instrument(TEST, {"tp1.config": d.b64(payload)})
    (run / "instrumentation.txt").write_text(out, encoding="utf-8", newline="\n")
    ok = d.instrument_ok(out)
    c.log_event(run, f"instrumentation ok={ok}")
    pulled = d.pull_run(rid, run / "raw")
    c.log_event(run, f"pulled {len(pulled)} files")
    summary = summarize(rid, ok)
    print(rid, "OK" if summary["passed"] else "CHECK", {k: v for k, v in summary["checks"].items()})
    return 0 if summary["passed"] else 1


def _ms(ns):
    return None if ns is None else ns / 1e6


def _pct(values, p):
    v = sorted(values)
    return v[min(len(v) - 1, max(0, math.ceil(p / 100 * len(v)) - 1))] if v else None


def summarize(rid: str, instrumentation_ok: bool | None = None) -> dict:
    run = c.RESULTS / rid
    raw = run / "raw"
    cfg = c.load_json(run / "config.json")
    if instrumentation_ok is None and (run / "instrumentation.txt").exists():
        instrumentation_ok = d.instrument_ok((run / "instrumentation.txt").read_text(encoding="utf-8"))
    docs = c.load_json(raw / "documents.json")["documents"]
    frags = c.load_json(raw / "fragments.json")["fragments"]
    vecs = {(v["unit_id"], v["ordinal"]): v["vector"] for v in c.load_json(raw / "vectors.json")["vectors"]}
    qvecs = {v["query_id"]: v["vector"] for v in c.load_json(raw / "query_vectors.json")["vectors"]}
    r1 = c.load_json(raw / "retrieval_r1.json")["records"]
    manifest_sha = {u["unit_id"]: u["sha256"] for u in cfg["test_payload"]["units"]}

    doc_rows = []
    for doc in docs:
        doc_rows.append({"unit_id": doc["unit_id"], "status": doc.get("status"), "document_id": doc.get("document_id"),
                         "chunks": doc.get("chunk_count"), "failure_code": doc.get("failure_code"),
                         "input_sha256_matches_manifest": doc.get("input_sha256") == manifest_sha[doc["unit_id"]] if doc.get("input_sha256") else None,
                         "markdown_bytes": doc.get("markdown_bytes"),
                         "extract_ms": _ms(doc["t_extract_end_ns"] - doc["t_extract_start_ns"]) if "t_extract_end_ns" in doc else None,
                         "chunking_ms": _ms(doc.get("t_chunking_ns")), "embed_total_ms": _ms(sum(doc.get("embed_ns", []))) or None,
                         "index_total_ms": _ms(doc.get("t_index_total_ns"))})
    groups: dict[str, list[str]] = {}
    for doc in docs:
        if doc.get("input_sha256"):
            groups.setdefault(doc["input_sha256"], []).append(doc["unit_id"])
    duplicates = [g for g in groups.values() if len(g) > 1]

    # Fragment integrity against the canonical Markdown and vector norms.
    canon = {}
    offset_errors, norm_errors = [], []
    for f in frags:
        u = f["unit_id"]
        if u not in canon:
            canon[u] = (raw / f"canonical_{u}.md").read_bytes()
        text = f["text"].encode("utf-8")
        if f["end_byte"] - f["start_byte"] != len(text) or canon[u][f["start_byte"]:f["end_byte"]] != text:
            offset_errors.append(f"{u}#{f['ordinal']}")
        v = vecs.get((u, f["ordinal"]))
        if v is None or abs(sum(x * x for x in v) - 1.0) > 1e-5:
            norm_errors.append(f"{u}#{f['ordinal']}")

    # Plain text must reach the index unaltered: canonical Markdown == file bytes without a leading UTF-8 BOM.
    text_identity = {}
    for doc in docs:
        if doc["file"].lower().endswith(".txt") and doc.get("status") == "indexed":
            source = (CORPUS / doc["file"]).read_bytes()
            body = source[3:] if source.startswith(b"\xef\xbb\xbf") else source
            text_identity[doc["unit_id"]] = (raw / f"canonical_{doc['unit_id']}.md").read_bytes() == body

    # Earlier trials: canonical Markdown of documents indexed there must be unchanged (local_only_sha256.txt).
    canonical_vs = {}
    first = c.RESULTS / run_id("T01") / "local_only_sha256.txt"
    if rid != run_id("T01") and first.exists():
        before = {Path(rel).name: h for h, rel in (line.split("  ", 1) for line in first.read_text(encoding="utf-8").splitlines())}
        for name, digest in before.items():
            if name.startswith("canonical_"):
                path = raw / name
                canonical_vs[name.removeprefix("canonical_").removesuffix(".md")] = path.exists() and c.sha256_file(path) == digest

    # R1: determinism, exclusions, score reproduction, latency and RAM.
    # Exclusion uses the observed indexing status, not assumptions about formats (INC-0009, INC-0010).
    indexed_units = {doc["unit_id"] for doc in docs if doc.get("status") == "indexed"}
    per_query, lat_rows = [], []
    score_errors, excluded_hits = [], []
    for qid in dict.fromkeys(r["query_id"] for r in r1):
        recs = [r for r in r1 if r["query_id"] == qid]
        measured = [r for r in recs if not r["warmup"]]
        lists = [[(x["document_id"], x["ordinal"], x["score"]) for x in r.get("results", [])] for r in recs]
        for r in measured:
            for x in r.get("results", []):
                if x.get("unit_id") not in indexed_units:
                    excluded_hits.append(f"{qid}:{x.get('unit_id') or x['document_id']}")
        first = recs[0].get("results", [])
        for x in first:
            v = vecs.get((x.get("unit_id"), x["ordinal"]))
            if v is None or qid not in qvecs or abs(sum(a * b for a, b in zip(qvecs[qid], v)) - x["score"]) > 1e-6:
                score_errors.append(f"{qid}#{x['rank']}")
        for r in measured:
            if r.get("status") != "complete":
                continue
            row = {"query_id": qid, "rep": r["rep"],
                   "acquire_ms": _ms(r["t_open_start_ns"] - r["t0_ns"]), "model_open_ms": _ms(r["t_open_end_ns"] - r["t_open_start_ns"]),
                   "embed_ms": _ms(r["t_embed_end_ns"] - r["t_embed_start_ns"]), "model_close_ms": _ms(r["t_close_end_ns"] - r["t_close_start_ns"]),
                   "search_ms": _ms(r["t_end_ns"] - r["t_close_end_ns"]), "total_ms": _ms(r["t_end_ns"] - r["t0_ns"]),
                   "vm_hwm_mb": max((m.get("vm_hwm_kb") or 0) for m in r["memory"]) / 1024,
                   "vm_rss_max_mb": max((m.get("vm_rss_kb") or 0) for m in r["memory"]) / 1024,
                   "peak_reset_error": r.get("peak_reset_error")}
            lat_rows.append(row)
        top = first[:5]
        per_query.append({"query_id": qid, "statuses": [r.get("status") for r in recs],
                          "identical_topk_across_reps": all(l == lists[0] for l in lists),
                          "results": len(first), "top5": [{"rank": x["rank"], "unit_id": x.get("unit_id"), "ordinal": x["ordinal"],
                                                            "score": x["score"]} for x in top]})

    def agg(key):
        vals = [r[key] for r in lat_rows if r[key] is not None]
        return {"n": len(vals), "median": statistics.median(vals) if vals else None, "p95": _pct(vals, 95), "max": max(vals) if vals else None}

    checks = {
        "instrumentation_ok": instrumentation_ok if instrumentation_ok is not None else "not rechecked",
        "all_indexed_hashes_match_manifest": all(r["input_sha256_matches_manifest"] is not False for r in doc_rows),
        "fragment_offsets_match_canonical": not offset_errors,
        "vectors_unit_norm": not norm_errors,
        "scores_reproduced_from_vectors": not score_errors,
        "identical_topk_across_reps": all(q["identical_topk_across_reps"] for q in per_query),
        "only_indexed_documents_in_r1": not excluded_hits,
        "all_queries_complete": all(s == "complete" for q in per_query for s in q["statuses"]),
    }
    if text_identity:
        checks["plain_text_canonical_equals_file"] = all(text_identity.values())
    if canonical_vs:
        checks["canonical_unchanged_vs_t01"] = all(canonical_vs.values())
    summary = {"run_id": rid, "checks": checks,
               "passed": all(v is True or v == "not rechecked" for v in checks.values()),
               "not_indexed_units": sorted(u["unit_id"] for u in docs if u.get("status") != "indexed"),
               "plain_text_canonical_equals_file": text_identity, "canonical_unchanged_vs_t01": canonical_vs,
               "documents": doc_rows, "duplicate_groups_by_input_sha256": duplicates, "fragments": len(frags),
               "offset_errors": offset_errors, "norm_errors": norm_errors, "score_errors": score_errors,
               "excluded_hits": excluded_hits, "queries": per_query, "latency_rows": lat_rows,
               "latency_ms": {k: agg(k) for k in ("acquire_ms", "model_open_ms", "embed_ms", "model_close_ms", "search_ms", "total_ms")},
               "ram_mb": {k: agg(k) for k in ("vm_hwm_mb", "vm_rss_max_mb")}}
    previous = run / "summary.json"
    if previous.exists():
        # Recomputing never discards an earlier summary: it is kept as summary_v<N>.json.
        n = 1
        while (kept := run / f"summary_v{n}.json").exists():
            n += 1
        previous.replace(kept)
        summary["supersedes"] = kept.name
    c.write_json(run / "summary.json", summary)
    c.write_checksums(run)
    return summary


if __name__ == "__main__":
    argv = sys.argv[1:]
    trial = "T01"
    if "--trial" in argv:
        i = argv.index("--trial")
        trial = argv[i + 1]
        del argv[i:i + 2]
    if not (len(trial) == 3 and trial[0] == "T" and trial[1:].isdigit()):
        raise SystemExit(f"invalid trial {trial!r}")
    command = argv[0] if argv else ""
    if command == "apks":
        sys.exit(cmd_apks(trial))
    if command == "provision-jina":
        sys.exit(cmd_provision_jina())
    if command == "stage":
        sys.exit(cmd_stage())
    if command == "run":
        sys.exit(cmd_run(trial))
    if command == "summary":
        s = summarize(run_id(trial))
        print(s["run_id"], s["checks"])
        sys.exit(0)
    raise SystemExit(__doc__)
