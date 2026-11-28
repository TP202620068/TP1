"""T3 on the P100 corpus: EXP-P100-D8-01-<TRIAL> (index + export) and REC-R1-D8-01-R0x (R1 query runs).

Each device step is its own subcommand so it can be approved on its own (CorpusPhaseTest phases):
  python -I eval/scripts/exp_p100.py apks --trial Tnn          record clean-build APKs -> configs/apk_p100_<trial>.json (PC)
  python -I eval/scripts/exp_p100.py install --trial Tnn       uninstall both packages, install the recorded APKs, verify
  python -I eval/scripts/exp_p100.py verify-apks --trial Tnn   SHA-256 of the installed base.apk files vs the record
  python -I eval/scripts/exp_p100.py provision-jina              as in T2 (exp_ens.py)
  python -I eval/scripts/exp_p100.py stage                       push the 100 files flat into the test APK's files/ens/
  python -I eval/scripts/exp_p100.py preflight --trial Tnn     no-effect checks: provider listing + SHA-256, Jina, clean app, IndexStore
  python -I eval/scripts/exp_p100.py temp-baseline --trial Tnn battery temperature T0 of the current session (after its rest)
  python -I eval/scripts/exp_p100.py index --trial Tnn --batch L01         index one batch (repeat the same batch to resume)
  python -I eval/scripts/exp_p100.py status --trial Tnn --label after_l01    SELECT-only listing of the index database
  python -I eval/scripts/exp_p100.py export --trial Tnn          fragments.json / vectors.json, then summary
  python -I eval/scripts/exp_p100.py wait-temp --trial Tnn --rec R01       >= 5 min since the last REC and T0 +/- 2 C (max 30 min)
  python -I eval/scripts/exp_p100.py query --trial Tnn --rec R01       one REC-R1-D8-01-R0x run in a fresh process
  python -I eval/scripts/exp_p100.py summary --trial Tnn         recompute the EXP summary from raw/ (PC)
  python -I eval/scripts/exp_p100.py summary-rec --trial Tnn --rec R01recompute a REC summary from raw/ (PC)
PC-only relevance, R0/R2 and metrics are in p100_eval.py. Query texts reach the device only: versioned files keep
query ids, type, set and the SHA-256 of Corpus/consultas_p100.csv.
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402
import device_info as di  # noqa: E402
import device_run as d  # noqa: E402
import exp_ens  # noqa: E402

CORPUS = c.REPO.parent / "Corpus"
P100 = CORPUS / "P100"
MANIFEST = CORPUS / "manifest.csv"
QUERIES = CORPUS / "consultas_p100.csv"
QUERIES_SHA256 = "7c4a842174f54f8fd7d400ea6436158d12ee5a5789650c1a00eadf6d478a75f5"
BACKUPS = c.REPO.parent / "Respaldos"
TEST_APP = f"{d.APP}.test"
TEST = "com.example.tp1.eval.CorpusPhaseTest"
STAGING = "/data/local/tmp/tp1-p100"
DEVICE_CONFIG = "files/eval/config"
K = 50
WARMUP = ["QD01", "QD02", "QD03"]  # development queries: never part of the final metrics
RECS = ("R01", "R02", "R03")
T_TOLERANCE_C, T_WAIT_MAX_S, REST_MIN_S, POLL_S = 2.0, 30 * 60, 5 * 60, 60


def _ids(a: int, b: int) -> list[str]:
    return [f"D{n:04d}" for n in range(a, b + 1)]


# Batches of ~20-25 min estimated from T02 rates (~1.3 ms of embedding per byte of text); D0099 alone.
BATCHES = {"L01": _ids(1, 66), "L02": _ids(67, 77), "L03": _ids(78, 93), "L04": _ids(94, 98) + ["D0100"], "L05": ["D0099"]}


def exp_id(trial: str) -> str:
    return f"EXP-P100-D8-01-{trial}"


def rec_id(rec: str) -> str:
    return f"REC-R1-D8-01-{rec}"


def manifest() -> list[dict]:
    with open(MANIFEST, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    if [r["doc_id"] for r in rows] != [f"D{n:04d}" for n in range(1, 101)]:
        raise SystemExit("manifest.csv is not D0001-D0100")
    units = []
    for r in rows:
        path = P100 / r["nombre_final"]
        if c.sha256_file(path) != r["sha256"]:
            raise SystemExit(f"{r['nombre_final']} differs from manifest.csv")
        units.append({"unit_id": r["doc_id"], "file": path.name, "sha256": r["sha256"], "grupo": r["grupo"],
                      "formato": r["formato"], "path": path})
    assert sorted(BATCHES) == list(BATCHES) and sorted(u for b in BATCHES.values() for u in b) == [u["unit_id"] for u in units]
    return units


def payload_units(units: list[dict]) -> list[dict]:
    return [{"unit_id": u["unit_id"], "file": u["file"], "sha256": u["sha256"]} for u in units]


def queries() -> list[dict]:
    if c.sha256_file(QUERIES) != QUERIES_SHA256:
        raise SystemExit("consultas_p100.csv differs from the approved version")
    with open(QUERIES, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def query_meta(qs: list[dict]) -> list[dict]:
    """What versioned files may hold about a query: no text, no expected passage."""
    return [{"query_id": q["query_id"], "conjunto": q["conjunto"], "tipo": q["tipo"], "respondible": q["respondible"]} for q in qs]


def apk_record(trial: str) -> Path:
    return c.CONFIGS / f"apk_p100_{trial}.json"


def check_sut(apks: dict) -> dict:
    git = c.git_state()
    if git["sut_tree_app_src_main"] != apks["git"]["sut_tree_app_src_main"] or git["sut_dirty_app_src_main"]:
        raise SystemExit("app/src/main differs from the recorded clean build")
    return git


# ---- PC: APK record -------------------------------------------------------------------------------------------

def cmd_apks(trial: str) -> int:
    target = apk_record(trial)
    if target.exists():
        raise SystemExit(f"{target.name} already exists")
    t02 = c.load_json(c.CONFIGS / "apk_ens_T02.json")
    out = {"recorded": c.now_iso(), "trial": trial, "git": c.git_state(),
           "build": "gradlew clean assembleDebug assembleDebugAndroidTest", **exp_ens.toolchain()}
    for key, path in exp_ens.APKS.items():
        out[key] = {"path": path.relative_to(c.REPO).as_posix(), "bytes": path.stat().st_size, "sha256": c.sha256_file(path)}
        print(key, out[key])
    if out["git"]["sut_dirty_app_src_main"]:
        raise SystemExit("app/src/main is modified; refusing to record")
    out["app_matches_t02"] = out["app"]["sha256"] == t02["app"]["sha256"]
    out["sut_tree_matches_t02"] = out["git"]["sut_tree_app_src_main"] == t02["git"]["sut_tree_app_src_main"]
    print("sut_tree_app_src_main", out["git"]["sut_tree_app_src_main"], "matches T02:", out["sut_tree_matches_t02"])
    print("app APK matches T02 (1449b71d...):", out["app_matches_t02"])
    c.write_json(target, out)
    return 0 if out["app_matches_t02"] and out["sut_tree_matches_t02"] else 1


# ---- device: install and verification -------------------------------------------------------------------------

def installed_sha(package: str) -> str | None:
    paths = [l.removeprefix("package:").strip() for l in c.adb("shell", "pm", "path", package, check=False).splitlines()]
    base = [p for p in paths if p.endswith("/base.apk")]
    if len(base) != 1:
        return None
    out = c.adb("shell", "sha256sum", base[0], check=False).split()
    return out[0] if out else None


def cmd_verify_apks(trial: str) -> int:
    apks = c.load_json(apk_record(trial))
    ok = True
    for package, key in ((d.APP, "app"), (TEST_APP, "test")):
        got = installed_sha(package)
        print(f"{package}: device {got} expected {apks[key]['sha256']}", "OK" if got == apks[key]["sha256"] else "MISMATCH")
        ok &= got == apks[key]["sha256"]
    return 0 if ok else 1


def cmd_install(trial: str) -> int:
    apks = c.load_json(apk_record(trial))
    for key in ("app", "test"):
        if c.sha256_file(c.REPO / apks[key]["path"]) != apks[key]["sha256"]:
            raise SystemExit(f"local {key} APK differs from {apk_record(trial).name}")
    print(c.adb("uninstall", TEST_APP, check=False).strip(), c.adb("uninstall", d.APP, check=False).strip())
    print(c.adb("install", "-t", str(c.REPO / apks["app"]["path"])).strip())
    print(c.adb("install", "-t", str(c.REPO / apks["test"]["path"])).strip())
    return cmd_verify_apks(trial)


# ---- device: corpus staging -----------------------------------------------------------------------------------

def cmd_stage() -> int:
    units = manifest()
    c.adb("shell", "mkdir", "-p", STAGING)
    c.adb("shell", "run-as", TEST_APP, "mkdir", "-p", "files/ens")
    for u in units:
        c.adb("push", str(u["path"]), f"{STAGING}/{u['file']}")
        c.adb("shell", "chmod", "644", f"{STAGING}/{u['file']}")
        c.adb("shell", "run-as", TEST_APP, "cp", f"{STAGING}/{u['file']}", f"files/ens/{u['file']}")
        c.adb("shell", "rm", "-f", f"{STAGING}/{u['file']}")
    c.adb("shell", "rmdir", STAGING, check=False)
    listing = c.adb("shell", "run-as", TEST_APP, "sh", "-c", "'cd files/ens && sha256sum *'")
    remote = {line.split()[1]: line.split()[0] for line in listing.splitlines() if line.strip()}
    bad = [u["file"] for u in units if remote.get(u["file"]) != u["sha256"]]
    extra = sorted(set(remote) - {u["file"] for u in units})
    print(f"{len(units) - len(bad)}/{len(units)} files with the manifest SHA-256 on the device; mismatches: {bad}; unexpected: {extra}")
    left = c.adb("shell", "ls", STAGING, check=False).strip()
    print("staging dir left:", left or "none")
    return 1 if bad or extra else 0


# ---- device: payloads, instrumentation and pulls ----------------------------------------------------------------

def push_config(name: str, payload: dict) -> str:
    """The payload (with query texts for the query phase) goes to the device only; the local temp file is deleted."""
    fd, tmp = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        c.adb("shell", "mkdir", "-p", STAGING)
        c.adb("push", tmp, f"{STAGING}/{name}")
        c.adb("shell", "chmod", "644", f"{STAGING}/{name}")
        c.adb("shell", "run-as", d.APP, "mkdir", "-p", DEVICE_CONFIG)
        c.adb("shell", "run-as", d.APP, "cp", f"{STAGING}/{name}", f"{DEVICE_CONFIG}/{name}")
        c.adb("shell", "rm", "-f", f"{STAGING}/{name}")
        c.adb("shell", "rmdir", STAGING, check=False)
    finally:
        os.remove(tmp)
    return f"/data/user/0/{d.APP}/{DEVICE_CONFIG}/{name}"


def drop_config(name: str) -> None:
    c.adb("shell", "run-as", d.APP, "rm", "-f", f"{DEVICE_CONFIG}/{name}", check=False)


def instrument(run: Path, label: str, name: str, payload: dict, test: str = TEST) -> bool:
    path = push_config(name, payload)
    c.log_event(run, f"instrument {test.rsplit('.', 1)[-1]} {label}")
    try:
        out = d.instrument(test, {"tp1.configFile": path})
    finally:
        drop_config(name)
    n = 1
    while (log := run / f"instrumentation_{label}_{n}.txt").exists():
        n += 1
    log.write_text(out, encoding="utf-8", newline="\n")
    ok = d.instrument_ok(out)
    c.log_event(run, f"{label} instrumentation ok={ok} ({log.name})")
    print(out.strip()[-600:])
    return ok


def backup(run: Path) -> Path:
    """Copy raw/ to Respaldos/ before anything else; a changed file keeps every earlier copy (never overwritten)."""
    dest = BACKUPS / f"respaldo_raw_{run.name}_{time.strftime('%Y-%m-%d')}"
    dest.mkdir(parents=True, exist_ok=True)
    copied = 0
    for p in sorted((run / "raw").glob("*")):
        if not p.is_file():
            continue
        digest = c.sha256_file(p)
        target = dest / p.name
        if target.exists() and c.sha256_file(target) == digest:
            continue
        if target.exists():
            target = dest / f"{p.stem}__{time.strftime('%H%M%S')}{p.suffix}"
        shutil.copy2(p, target)
        if c.sha256_file(target) != digest:
            raise SystemExit(f"backup copy of {p.name} differs")
        copied += 1
    c.log_event(run, f"backup {copied} new file(s) to {dest}")
    print(f"backup: {copied} new file(s) in {dest}, hashes verified")
    return dest


def pull(run_id: str, run: Path) -> list[str]:
    names = d.pull_run(run_id, run / "raw")
    c.log_event(run, f"pulled {len(names)} files")
    backup(run)
    return names


def battery_c() -> float:
    return di.battery()["temperature_c"]


def thermal_status() -> int | None:
    """dumpsys thermalservice status (0 none ... 6 shutdown); read-only."""
    return di.thermal()["status"]


def cmd_thermal_check(trial: str, label: str) -> int:
    """Read-only battery temperature and thermal status before a batch, recorded in thermal.json."""
    import re
    if not re.fullmatch(r"[a-z0-9_]+", label or ""):
        raise SystemExit("--label must match [a-z0-9_]+ (e.g. pre_l02)")
    bat, st = di.battery(), thermal_status()
    th = thermal(trial)
    th["events"].append({"step": f"check_{label}", "time": c.now_iso(), "battery_c": bat["temperature_c"],
                         "battery_level_pct": bat["level_pct"], "thermal_status": st})
    c.write_json(thermal_path(trial), th)
    print(f"{label}: battery {bat['temperature_c']} C, level {bat['level_pct']} %, thermal status {st}")
    return 0


# ---- EXP: index / status / export -----------------------------------------------------------------------------

def thermal_path(trial: str) -> Path:
    return c.run_dir(exp_id(trial)) / "thermal.json"


def thermal(trial: str) -> dict:
    """T0 is kept per session (t0_by_session): session 1 records it before indexing; session 2 records its own
    T0 after its rest, and only that one is the reference for the +/- 2 C rule of R01-R03."""
    p = thermal_path(trial)
    return c.load_json(p) if p.exists() else {"t0_by_session": {}, "events": []}


def current_session() -> str:
    return c.session_record()["session_id"]


def session_t0(th: dict) -> tuple[str, dict | None]:
    sid = current_session()
    return sid, th["t0_by_session"].get(sid)


def cmd_temp_baseline(trial: str) -> int:
    th = thermal(trial)
    sid, t0 = session_t0(th)
    if t0 is not None:
        raise SystemExit(f"T0 already recorded for {sid}: {t0}")
    bat = di.battery()
    th["t0_by_session"][sid] = {"session_id": sid, "date": time.strftime("%Y-%m-%d"), "time": c.now_iso(),
                                "epoch": time.time(), "battery_c": bat["temperature_c"], "battery_level_pct": bat["level_pct"],
                                "usb_powered": bat["usb_powered"], "note": "after the 15-minute rest"}
    c.write_json(thermal_path(trial), th)
    print("T0", th["t0_by_session"][sid])
    return 0


def exp_config(trial: str, units: list[dict]) -> dict:
    run = c.run_dir(exp_id(trial))
    cfg_path = run / "config.json"
    if cfg_path.exists():
        cfg = c.load_json(cfg_path)
        check_sut(cfg["apks"])
        return cfg
    apks = c.load_json(apk_record(trial))
    cfg = {"run_id": exp_id(trial), "phase": "T3", "device_id": "D8-01", "started": c.now_iso(),
           "git": check_sut(apks), "session": c.session_record(), "apks": apks,
           "embedding_artifact": c.artifacts()["JINA5N"],
           "corpus": {"folder": "Corpus/P100", "manifest_sha256": c.sha256_file(MANIFEST), "units": len(units),
                      "units_by_group": {g: sum(u["grupo"] == g for u in units) for g in ("A1", "A2", "B")}},
           "batches": BATCHES, "test": TEST, "units": payload_units(units),
           "runtime": {"retriever": "DocumentRetriever.retrieve (R1, cosine)", "chunking": "markdown-token-v2 (D2)",
                       "max_input_tokens": 1024, "backend": "CPU"}}
    c.write_json(cfg_path, cfg)
    return cfg


def cmd_preflight(trial: str) -> int:
    """No grant, no saved source, no index database: provider listing and SHA-256, Jina, clean app, empty IndexStore."""
    units = manifest()
    run = c.run_dir(exp_id(trial))
    ok = instrument(run, "preflight", f"{exp_id(trial)}_preflight.json",
                    {"phase": "preflight", "index_run_id": exp_id(trial), "units": payload_units(units)})
    pull(exp_id(trial), run)
    reports = sorted((run / "raw").glob("preflight_*.json"), key=lambda p: int(p.stem.rsplit("_", 1)[1]))
    if not reports:
        print("no preflight report pulled")
        return 1
    rep = c.load_json(reports[-1])
    for k, v in rep["checks"].items():
        print(f"  {k}: {v}")
    print("  details:", rep["details"])
    print(f"preflight passed={rep['passed']} ({reports[-1].name})")
    return 0 if ok and rep["passed"] else 1


def cmd_index(trial: str, batch: str) -> int:
    if batch not in BATCHES:
        raise SystemExit(f"unknown batch {batch}; one of {list(BATCHES)}")
    units = manifest()
    exp_config(trial, units)
    run = c.run_dir(exp_id(trial))
    before, status_before, t_start = battery_c(), thermal_status(), c.now_iso()
    payload = {"phase": "index", "index_run_id": exp_id(trial), "batch": batch, "batch_units": BATCHES[batch],
               "units": payload_units(units)}
    ok = instrument(run, f"index_{batch}", f"{exp_id(trial)}_{batch}.json", payload)
    after, status_after = battery_c(), thermal_status()
    th = thermal(trial)
    th["events"].append({"step": f"index_{batch}", "start": t_start, "start_battery_c": before, "start_thermal_status": status_before,
                         "end_battery_c": after, "end_thermal_status": status_after, "end": c.now_iso()})
    c.write_json(thermal_path(trial), th)
    pull(exp_id(trial), run)
    attempts = sorted((run / "raw").glob(f"documents_{batch}_a*.json"), key=lambda p: int(p.stem.rsplit("_a", 1)[1]))
    last = c.load_json(attempts[-1]) if attempts else {"documents": [], "complete": False}
    for doc in last["documents"]:
        print(f"  {doc['unit_id']} {doc.get('status')} chunks={doc.get('chunk_count')} unchanged={doc.get('unchanged')} "
              f"{(doc.get('t_index_total_ns') or 0) / 1e9:.1f}s {doc.get('failure_code') or ''}")
    done = {doc["unit_id"] for doc in last["documents"]}
    missing = [u for u in BATCHES[batch] if u not in done]
    print(f"{batch}: attempt complete={last.get('complete')} recorded {len(done)}/{len(BATCHES[batch])}; not recorded: {missing}; "
          f"battery {before} -> {after} C")
    return 0 if ok and last.get("complete") and not missing else 1


def cmd_status(trial: str, label: str) -> int:
    import re
    if not re.fullmatch(r"[a-z0-9_]+", label):
        raise SystemExit("--label must match [a-z0-9_]+ (e.g. after_l01, session2)")
    run = c.run_dir(exp_id(trial))
    ok = instrument(run, f"status_{label}", f"{exp_id(trial)}_status.json",
                    {"phase": "status", "index_run_id": exp_id(trial), "label": label})
    pull(exp_id(trial), run)
    st = c.load_json(run / "raw" / f"status_{label}.json")
    store, state = st["store"], st.get("state") or {}
    active = [x for x in store.get("documents", []) if x["active_generation"] and not x["invalidated"]]
    print(f"database_exists={store['database_exists']} documents={len(store.get('documents', []))} active={len(active)} "
          f"active_chunks={store.get('active_chunks')} chunk_rows={store.get('all_chunk_rows')}")
    by_unit = {u: s for u, s in (state.get("units") or {}).items()}
    print("state units:", {k: sum(1 for s in by_unit.values() if s["status"] == k) for k in ("indexed", "failed", "busy")})
    names = {x["display_name"] for x in active}
    for b, ids in BATCHES.items():
        print(f"  {b}: active {sum(1 for u in ids if any(n.startswith(u + '.') for n in names))}/{len(ids)}")
    return 0 if ok else 1


def cmd_export(trial: str) -> int:
    units = manifest()
    run = c.run_dir(exp_id(trial))
    ok = instrument(run, "export", f"{exp_id(trial)}_export.json",
                    {"phase": "export", "index_run_id": exp_id(trial), "units": payload_units(units)})
    pull(exp_id(trial), run)
    s = summarize_exp(trial)
    print(exp_id(trial), "OK" if s["passed"] else "CHECK", s["checks"])
    return 0 if ok and s["passed"] else 1


# ---- EXP summary ----------------------------------------------------------------------------------------------

def _ms(ns):
    return None if ns is None else ns / 1e6


_pct = exp_ens._pct


def keep_previous(run: Path, name: str = "summary.json") -> str | None:
    previous = run / name
    if not previous.exists():
        return None
    n = 1
    while (kept := run / f"{Path(name).stem}_v{n}.json").exists():
        n += 1
    previous.replace(kept)
    return kept.name


def merged_documents(raw: Path) -> tuple[dict, list[str]]:
    """One record per unit: the attempt that really indexed it (unchanged=false), otherwise the latest attempt."""
    records: dict[str, list[dict]] = {}
    for p in sorted(raw.glob("documents_L*_a*.json"), key=lambda p: int(p.stem.rsplit("_a", 1)[1])):
        for doc in c.load_json(p)["documents"]:
            records.setdefault(doc["unit_id"], []).append(doc)
    chosen, resumed = {}, []
    for unit, recs in records.items():
        real = [r for r in recs if r.get("status") == "indexed" and r.get("unchanged") is False]
        chosen[unit] = real[-1] if real else recs[-1]
        if len(recs) > 1:
            resumed.append(unit)
    return chosen, sorted(resumed)


def summarize_exp(trial: str) -> dict:
    run = c.RESULTS / exp_id(trial)
    raw = run / "raw"
    cfg = c.load_json(run / "config.json")
    manifest_sha = {u["unit_id"]: u["sha256"] for u in cfg["units"]}
    files = {u["unit_id"]: u["file"] for u in cfg["units"]}
    docs, resumed = merged_documents(raw)
    state = c.load_json(raw / "state.json")
    export = c.load_json(raw / "export.json")
    frags = c.load_json(raw / "fragments.json")["fragments"]
    vecs = {(v["unit_id"], v["ordinal"]): v["vector"] for v in c.load_json(raw / "vectors.json")["vectors"]}

    # Last instrumentation of every batch and of the export must have passed.
    def last_ok(prefix: str) -> bool | None:
        logs = sorted(run.glob(f"instrumentation_{prefix}_*.txt"), key=lambda p: int(p.stem.rsplit("_", 1)[1]))
        return d.instrument_ok(logs[-1].read_text(encoding="utf-8")) if logs else None
    inst = {f"index_{b}": last_ok(f"index_{b}") for b in BATCHES} | {"export": last_ok("export")}

    doc_rows = []
    for unit in manifest_sha:
        doc = docs.get(unit, {})
        doc_rows.append({"unit_id": unit, "batch": doc.get("batch"), "attempt": doc.get("attempt"), "status": doc.get("status"),
                         "document_id": doc.get("document_id"), "chunks": doc.get("chunk_count"),
                         "failure_code": doc.get("failure_code"),
                         "input_sha256_matches_manifest": doc.get("input_sha256") == manifest_sha[unit] if doc.get("input_sha256") else None,
                         "markdown_bytes": doc.get("markdown_bytes"),
                         "extract_ms": _ms(doc["t_extract_end_ns"] - doc["t_extract_start_ns"]) if "t_extract_end_ns" in doc else None,
                         "chunking_ms": _ms(doc.get("t_chunking_ns")), "embed_total_ms": _ms(sum(doc.get("embed_ns", []))) or None,
                         "index_total_ms": _ms(doc.get("t_index_total_ns"))})
    indexed = {r["unit_id"] for r in doc_rows if r["status"] == "indexed"}

    canon, offset_errors, norm_errors, core_missing = {}, [], [], []
    for f in frags:
        u = f["unit_id"]
        if u not in canon:
            canon[u] = (raw / f"canonical_{u}.md").read_bytes()
        text = f["text"].encode("utf-8")
        if f["end_byte"] - f["start_byte"] != len(text) or canon[u][f["start_byte"]:f["end_byte"]] != text:
            offset_errors.append(f"{u}#{f['ordinal']}")
        if f.get("core_start_byte") is None:
            core_missing.append(f"{u}#{f['ordinal']}")
        v = vecs.get((u, f["ordinal"]))
        if v is None or abs(sum(x * x for x in v) - 1.0) > 1e-5:
            norm_errors.append(f"{u}#{f['ordinal']}")

    # Plain text must reach the index unaltered: canonical Markdown == file bytes without a leading UTF-8 BOM.
    paths = {u["unit_id"]: u["path"] for u in manifest()}
    text_identity = {}
    for unit in sorted(indexed):
        if files[unit].endswith(".txt"):
            source = paths[unit].read_bytes()
            body = source[3:] if source.startswith(b"\xef\xbb\xbf") else source
            text_identity[unit] = (raw / f"canonical_{unit}.md").read_bytes() == body

    # The index holds exactly the indexed P100 documents of this run's source: nothing left from the ensayo.
    store = export["store"]
    active = [x for x in store.get("documents", []) if x["active_generation"] and not x["invalidated"]]
    by_id = {x["document_id"]: x for x in active}
    foreign = [x["document_id"] for x in store.get("documents", []) if x["source_uri"] != state["source_uri"]]
    store_issues = []
    if foreign:
        store_issues.append(f"documents from another source: {foreign}")
    if {docs[u]["document_id"] for u in indexed} != set(by_id):
        store_issues.append("active documents differ from the indexed units")
    for u in indexed:
        x = by_id.get(docs[u]["document_id"])
        if x and (x["display_name"] != files[u] or x["input_sha256"] != manifest_sha[u]):
            store_issues.append(f"{u}: store identity differs from manifest")
    expected_chunks = sum(docs[u]["chunk_count"] for u in indexed)
    counts = {"fragments_exported": len(frags), "active_chunks_in_store": store.get("active_chunks"),
              "sum_chunk_count_indexed": expected_chunks}

    checks = {
        "instrumentation_ok": all(v is True for v in inst.values()),
        "all_units_recorded": all(u in docs for u in manifest_sha),
        "all_indexed_hashes_match_manifest": all(r["input_sha256_matches_manifest"] is not False for r in doc_rows),
        "fragment_offsets_match_canonical": not offset_errors,
        "core_offsets_present": not core_missing and not export.get("missing_core"),
        "vectors_unit_norm": not norm_errors,
        "store_matches_manifest": not store_issues,
        "fragment_counts_consistent": len(frags) == expected_chunks == store.get("active_chunks"),
    }
    if text_identity:
        checks["plain_text_canonical_equals_file"] = all(text_identity.values())
    summary = {"run_id": exp_id(trial), "checks": checks, "passed": all(v is True for v in checks.values()),
               "instrumentation": inst, "not_indexed_units": sorted(set(manifest_sha) - indexed),
               "resumed_units": resumed, "counts": counts, "store_issues": store_issues,
               "plain_text_canonical_equals_file": text_identity, "documents": doc_rows,
               "offset_errors": offset_errors, "norm_errors": norm_errors, "core_missing": core_missing[:50]}
    kept = keep_previous(run)
    if kept:
        summary["supersedes"] = kept
    c.write_json(run / "summary.json", summary)
    c.write_checksums(run)
    return summary


# ---- REC: R1 query runs ---------------------------------------------------------------------------------------

def cmd_wait_temp(trial: str, rec: str) -> int:
    """Waits (read-only polling) for >= 5 min since the last REC and battery within T0 +/- 2 C, at most 30 min."""
    th = thermal(trial)
    sid, t0_rec = session_t0(th)
    if t0_rec is None:
        raise SystemExit(f"no T0 for {sid}; after the session's rest run temp-baseline first")
    t0 = t0_rec["battery_c"]
    last_end = max((e["end_epoch"] for e in th["events"] if e.get("step", "").startswith("query_")), default=None)
    start = time.time()
    samples = []
    while True:
        now = time.time()
        t = battery_c()
        samples.append({"t_s": round(now - start), "battery_c": t})
        rested = last_end is None or now - last_end >= REST_MIN_S
        within = abs(t - t0) <= T_TOLERANCE_C
        print(f"{c.now_iso()} battery {t} C (T0 {t0}); rested={rested} within={within}", flush=True)
        if rested and within:
            result = "reached"
            break
        if now - start >= T_WAIT_MAX_S:
            result = "timeout"
            break
        time.sleep(POLL_S)
    th["events"].append({"step": f"wait_{rec}", "session_id": sid, "result": result, "t0_c": t0, "final_c": t,
                         "waited_s": round(time.time() - start),
                         "samples": samples, "end": c.now_iso()})
    c.write_json(thermal_path(trial), th)
    if result == "timeout":
        print("T0 +/- 2 C not reached in 30 min: per the approved rule the run goes ahead; record the real temperature "
              "and open an incidencia.")
    return 0


def cmd_query(trial: str, rec: str) -> int:
    if rec not in RECS:
        raise SystemExit(f"rec must be one of {RECS}")
    rid = rec_id(rec)
    run = c.RESULTS / rid
    if (run / "summary.json").exists():
        raise SystemExit(f"{rid} already exists")
    exp = c.RESULTS / exp_id(trial)
    if not (exp / "summary.json").exists() or not c.load_json(exp / "summary.json")["passed"]:
        raise SystemExit(f"{exp_id(trial)} export summary missing or not passed")
    qs = queries()
    exp_cfg = c.load_json(exp / "config.json")
    git = check_sut(exp_cfg["apks"])
    th = thermal(trial)
    sid, t0_rec = session_t0(th)
    if t0_rec is None:
        raise SystemExit(f"no T0 for {sid}: the R01-R03 reference is the T0 of the query session")
    wait = next((e for e in reversed(th["events"]) if e.get("step") == f"wait_{rec}" and e.get("session_id") == sid), None)
    run = c.run_dir(rid)
    c.write_json(run / "config.json", {
        "run_id": rid, "phase": "T3", "retriever": "R1", "repetition": rec, "device_id": "D8-01", "started": c.now_iso(),
        "git": git, "session": c.session_record(), "apks": exp_cfg["apks"], "embedding_artifact": c.artifacts()["JINA5N"],
        "index_run_id": exp_id(trial), "k": K, "warmup_query_ids": WARMUP,
        "queries": {"file": "Corpus/consultas_p100.csv", "sha256": QUERIES_SHA256, "count": len(qs), "meta": query_meta(qs),
                    "note": "query texts are sent to the device only; they are not versioned"},
        "thermal": {"t0": t0_rec, "wait": wait, "start_battery_c": battery_c(), "start_thermal_status": thermal_status()},
        "runtime": exp_cfg["runtime"]})
    payload = {"phase": "query", "index_run_id": exp_id(trial), "rec_run_id": rid, "k": K, "warmup_query_ids": WARMUP,
               "queries": [{"query_id": q["query_id"], "texto": q["texto"]} for q in qs]}
    ok = instrument(run, "query", f"{rid}.json", payload)
    th["events"].append({"step": f"query_{rec}", "session_id": sid, "end": c.now_iso(), "end_epoch": time.time(),
                         "end_battery_c": battery_c(), "end_thermal_status": thermal_status()})
    c.write_json(thermal_path(trial), th)
    pull(rid, run)
    s = summarize_rec(trial, rec)
    print(rid, "OK" if s["passed"] else "CHECK", s["checks"], "fragments in index:", s["index_size"])
    return 0 if ok and s["passed"] else 1


def summarize_rec(trial: str, rec: str) -> dict:
    rid = rec_id(rec)
    run = c.RESULTS / rid
    raw = run / "raw"
    exp = c.RESULTS / exp_id(trial)
    exp_summary = c.load_json(exp / "summary.json")
    cfg = c.load_json(run / "config.json")
    data = c.load_json(raw / "retrieval_r1.json")
    recs = data["records"]
    measured = [r for r in recs if not r["warmup"]]
    vecs = {(v["unit_id"], v["ordinal"]): v["vector"] for v in c.load_json(exp / "raw" / "vectors.json")["vectors"]}
    qvecs = {v["query_id"]: v["vector"] for v in c.load_json(raw / "query_vectors.json")["vectors"]}
    indexed = {r["unit_id"] for r in exp_summary["documents"] if r["status"] == "indexed"}
    expected_ids = [q["query_id"] for q in cfg["queries"]["meta"]]

    score_errors, excluded_hits, lat_rows, per_query = [], [], [], []
    for r in measured:
        qid = r["query_id"]
        res = r.get("results", [])
        for x in res:
            if x.get("unit_id") not in indexed:
                excluded_hits.append(f"{qid}:{x.get('unit_id') or x['document_id']}")
            v = vecs.get((x.get("unit_id"), x["ordinal"]))
            if v is None or qid not in qvecs or abs(sum(a * b for a, b in zip(qvecs[qid], v)) - x["score"]) > 1e-6:
                score_errors.append(f"{qid}#{x['rank']}")
        per_query.append({"query_id": qid, "status": r.get("status"), "results": len(res),
                          "ranking": [f"{x.get('unit_id')}#{x['ordinal']}" for x in res],
                          "top5": [{"rank": x["rank"], "unit_id": x.get("unit_id"), "ordinal": x["ordinal"], "score": x["score"]}
                                   for x in res[:5]]})
        if r.get("status") == "complete":
            lat_rows.append({"query_id": qid,
                             "acquire_ms": _ms(r["t_open_start_ns"] - r["t0_ns"]), "model_open_ms": _ms(r["t_open_end_ns"] - r["t_open_start_ns"]),
                             "embed_ms": _ms(r["t_embed_end_ns"] - r["t_embed_start_ns"]), "model_close_ms": _ms(r["t_close_end_ns"] - r["t_close_start_ns"]),
                             "search_ms": _ms(r["t_end_ns"] - r["t_close_end_ns"]), "total_ms": _ms(r["t_end_ns"] - r["t0_ns"]),
                             "vm_hwm_mb": max((m.get("vm_hwm_kb") or 0) for m in r["memory"]) / 1024,
                             "vm_rss_max_mb": max((m.get("vm_rss_kb") or 0) for m in r["memory"]) / 1024,
                             "peak_reset_error": r.get("peak_reset_error")})

    def agg(key):
        vals = [x[key] for x in lat_rows if x[key] is not None]
        return {"n": len(vals), "median": statistics.median(vals) if vals else None, "p95": _pct(vals, 95), "max": max(vals) if vals else None}

    # R1 is deterministic for a fixed index: every REC must return the same rankings as R01.
    same_as_r01 = None
    if rec != "R01" and (c.RESULTS / rec_id("R01") / "summary.json").exists():
        first = {q["query_id"]: q["ranking"] for q in c.load_json(c.RESULTS / rec_id("R01") / "summary.json")["queries"]}
        same_as_r01 = all(first.get(q["query_id"]) == q["ranking"] for q in per_query)
    store = data.get("index_store", {})
    index_size = {"active_chunks": store.get("active_chunks"),
                  "active_documents": sum(1 for x in store.get("documents", []) if x["active_generation"] and not x["invalidated"]),
                  "fragments_exported": exp_summary["counts"]["fragments_exported"]}
    logs = sorted(run.glob("instrumentation_query_*.txt"), key=lambda p: int(p.stem.rsplit("_", 1)[1]))
    checks = {
        "instrumentation_ok": bool(logs) and d.instrument_ok(logs[-1].read_text(encoding="utf-8")),
        "all_queries_measured_once": [r["query_id"] for r in measured] == expected_ids,
        "warmup_queries_as_configured": [r["query_id"] for r in recs if r["warmup"]] == cfg["warmup_query_ids"],
        "all_queries_complete": all(q["status"] == "complete" and q["results"] == cfg["k"] for q in per_query),
        "scores_reproduced_from_vectors": not score_errors,
        "only_indexed_documents_in_r1": not excluded_hits,
        "index_size_matches_export": index_size["active_chunks"] == index_size["fragments_exported"],
    }
    if same_as_r01 is not None:
        checks["identical_topk_across_rec_runs"] = same_as_r01
    summary = {"run_id": rid, "checks": checks, "passed": all(v is True for v in checks.values()),
               "index_size": index_size, "thermal": cfg.get("thermal"), "queries": per_query,
               "score_errors": score_errors, "excluded_hits": excluded_hits, "latency_rows": lat_rows,
               "latency_ms": {k: agg(k) for k in ("acquire_ms", "model_open_ms", "embed_ms", "model_close_ms", "search_ms", "total_ms")},
               "ram_mb": {k: agg(k) for k in ("vm_hwm_mb", "vm_rss_max_mb")}}
    kept = keep_previous(run)
    if kept:
        summary["supersedes"] = kept
    c.write_json(run / "summary.json", summary)
    c.write_checksums(run)
    return summary


if __name__ == "__main__":
    argv = sys.argv[1:]

    def opt(name: str, default: str | None = None) -> str | None:
        if name in argv:
            i = argv.index(name)
            value = argv[i + 1]
            del argv[i:i + 2]
            return value
        return default

    # --trial is required: T01 is a failed attempt (INC-0015) and must not receive new data by default.
    trial = opt("--trial")
    batch, label, rec = opt("--batch"), opt("--label"), opt("--rec")
    if trial is None and argv[:1] != ["provision-jina"] and argv[:1] != ["stage"]:
        raise SystemExit("--trial is required (e.g. --trial T02)")
    if trial is not None and not (len(trial) == 3 and trial[0] == "T" and trial[1:].isdigit()):
        raise SystemExit(f"invalid trial {trial!r}")
    command = argv[0] if argv else ""
    commands = {
        "apks": lambda: cmd_apks(trial),
        "install": lambda: cmd_install(trial),
        "verify-apks": lambda: cmd_verify_apks(trial),
        "provision-jina": exp_ens.cmd_provision_jina,
        "stage": cmd_stage,
        "temp-baseline": lambda: cmd_temp_baseline(trial),
        "preflight": lambda: cmd_preflight(trial),
        "thermal-check": lambda: cmd_thermal_check(trial, label or ""),
        "index": lambda: cmd_index(trial, batch or ""),
        "status": lambda: cmd_status(trial, label or ""),
        "export": lambda: cmd_export(trial),
        "wait-temp": lambda: cmd_wait_temp(trial, rec or ""),
        "query": lambda: cmd_query(trial, rec or ""),
        "summary": lambda: (print(summarize_exp(trial)["checks"]), 0)[1],
        "summary-rec": lambda: (print(summarize_rec(trial, rec or "")["checks"]), 0)[1],
    }
    if command not in commands or len(argv) != 1:
        raise SystemExit(__doc__)
    sys.exit(commands[command]())
