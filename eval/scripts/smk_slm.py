"""SMK-SLM-<CODE>-D8-01-<TRIAL>: load and generate with each candidate GGUF profile on the device.

Usage: python -I eval/scripts/smk_slm.py [--trial T02] [CODE ...]   (default: T01, order in configs/smk_slm.json)
Requires PRE-ART-01-T01 (verified local GGUF) and installed debug app + test APK.
Stops after a Qwen profile emits <think> (agreed adjustment 9).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402
import device_info  # noqa: E402
import device_run as d  # noqa: E402

TEST = "com.example.tp1.eval.SlmSmokeTest"
STAGING = "/data/local/tmp/tp1-smk"


def run_id(code: str, trial: str = "T01") -> str:
    return f"SMK-SLM-{code}-D8-01-{trial}"


def wait_for_temperature(reference_c: float, cfg: dict, run: Path) -> dict:
    tol, poll, limit = cfg["battery_temp_tolerance_c"], cfg["poll_seconds"], cfg["max_wait_seconds"]
    start = time.monotonic()
    while True:
        temp = device_info.battery()["temperature_c"]
        if temp is not None and abs(temp - reference_c) <= tol:
            return {"reference_c": reference_c, "reached_c": temp, "waited_s": round(time.monotonic() - start)}
        if time.monotonic() - start > limit:
            c.log_event(run, f"cooldown timeout temp={temp} reference={reference_c}")
            return {"reference_c": reference_c, "reached_c": temp, "waited_s": round(time.monotonic() - start), "timeout": True}
        time.sleep(poll)


def evaluate(raw: dict, art: dict, criteria: dict, observed: list[str]) -> dict:
    gens = raw.get("generations", [])
    measured = [g for g in gens if not g.get("warmup")]
    reasons = criteria["finish_reasons"]
    think = [m for m in criteria["qwen_forbidden_markers"] for g in gens if m in (g.get("text") or "")]
    checks = {
        "loaded": bool(raw.get("loaded")),
        "four_generations": len(gens) == 4 and all("finish_reason" in g for g in gens),
        "non_empty_text": all((g.get("text") or "").strip() for g in measured) and len(measured) == 3,
        "finish_reasons_ok": all(g.get("finish_reason") in reasons for g in measured) and len(measured) == 3,
        "no_error": "error" not in raw,
    }
    if art["code"].startswith("QWEN35"):
        checks["no_think_markers"] = not think
    return {"checks": checks, "passed": all(checks.values()), "think_markers_found": sorted(set(think)),
            "observed_markers": {m: sum(m.lower() in (g.get("text") or "").lower() for g in gens) for m in observed}}


def metrics(raw: dict) -> dict:
    out = []
    for g in raw.get("generations", []):
        if "t_finish_ns" not in g:
            continue
        t0, tf, t1 = g["t_request_ns"], g.get("t_first_text_ns"), g["t_finish_ns"]
        n = g.get("generated_tokens", 0)
        row = {"index": g["index"], "warmup": g["warmup"], "seed": g["seed"], "input_tokens": g.get("input_tokens"),
               "generated_tokens": n, "finish_reason": g.get("finish_reason"), "total_ms": (t1 - t0) / 1e6}
        if tf:
            row["ttft_ms"] = (tf - t0) / 1e6
            row["prefill_tok_s"] = g["input_tokens"] / ((tf - t0) / 1e9) if g.get("input_tokens") else None
            row["decode_tok_s"] = (n - 1) / ((t1 - tf) / 1e9) if n > 1 and t1 > tf else None
        out.append(row)
    mem = raw.get("memory", [])
    base = next((m for m in mem if m["label"] == "baseline"), {})
    peak = max((m.get("vm_hwm_kb") or 0 for m in mem), default=None)
    return {"generations": out, "t_load_ms": raw.get("t_load_ns", 0) / 1e6 if raw.get("t_load_ns") else None,
            "ram_peak_vmhwm_mb": peak / 1024 if peak else None,
            "ram_baseline_rss_mb": (base.get("vm_rss_kb") or 0) / 1024,
            "ram_peak_delta_mb": (peak - (base.get("vm_rss_kb") or 0)) / 1024 if peak else None,
            "system_avail_at_start_mb": (base.get("system_avail_mem_b") or 0) / 2**20}


def run_profile(code: str, cfg: dict, arts: dict, verified: dict, reference_c: float | None, session: dict,
                trial: str = "T01") -> dict:
    art, rid = arts[code], run_id(code, trial)
    if (c.RESULTS / rid / "summary.json").exists():
        raise SystemExit(f"{rid} already exists; use a new --trial")
    run = c.run_dir(rid)
    local = Path(verified[code]["local_path"])
    if c.sha256_file(local) != art["sha256"]:
        raise RuntimeError(f"{code}: local artifact hash mismatch")
    cooldown = wait_for_temperature(reference_c, cfg["cooldown"], run) if reference_c is not None else None
    payload = {"run_id": rid, "artifact": {**art, "url": f"https://huggingface.co/{art['repo']}/resolve/{art['revision']}/{art['file']}"},
               "sampling": cfg["sampling"], "synthetic": cfg["synthetic"], "max_new_tokens": cfg["max_new_tokens"],
               "warmup_seed": cfg["warmup_seed"], "measured_seeds": cfg["measured_seeds"]}
    c.write_json(run / "config.json", {"run_id": rid, "phase": "SMK", "device_id": "D8-01", "started": c.now_iso(),
                                       "git": c.git_state(), "session": session, "llama_cpp_revision": c.load_json(c.CONFIGS / "artifacts.json")["llama_cpp_revision"],
                                       "artifact": art, "sha256_local": art["sha256"], "test_payload": payload,
                                       "cooldown": cooldown, "runtime": {"context": 4096, "threads_max": 4, "backend": "CPU", "mmproj": None}})
    device_info.main(rid, "start")
    c.log_event(run, f"push {local.name}")
    c.adb("shell", "mkdir", "-p", STAGING)
    c.adb("push", str(local), f"{STAGING}/{art['file']}")
    c.adb("shell", "chmod", "644", f"{STAGING}/{art['file']}")
    c.adb("shell", "run-as", d.APP, "cp", f"{STAGING}/{art['file']}", f"cache/{art['file']}")
    c.adb("shell", "rm", "-f", f"{STAGING}/{art['file']}")
    out = d.instrument(TEST, {"tp1.config": d.b64(payload)})
    (run / "instrumentation.txt").write_text(out, encoding="utf-8", newline="\n")
    ok = d.instrument_ok(out)
    c.log_event(run, f"instrumentation ok={ok}")
    pulled = d.pull_run(rid, run / "raw")
    device_info.main(rid, "end")
    raw = c.load_json(run / "raw" / "smk_slm_raw.json") if "smk_slm_raw.json" in pulled else {"error": "no raw output"}
    raw["system_prompt_sha256"] = c.sha256_text(raw.get("system_prompt", ""))
    verdict = evaluate(raw, art, cfg["pass_criteria"], cfg["observed_markers"])
    if not ok:
        verdict["checks"]["instrumentation_ok"] = False
        verdict["passed"] = False
    summary = {"run_id": rid, "code": code, "system_prompt_sha256": raw["system_prompt_sha256"],
               **verdict, "metrics": metrics(raw)}
    c.write_json(run / "summary.json", summary)
    c.write_checksums(run)
    print(rid, "PASS" if summary["passed"] else "FAIL", summary["checks"])
    return summary


def main(codes: list[str], trial: str = "T01") -> int:
    session = c.session_record()
    cfg = c.load_json(c.CONFIGS / "smk_slm.json")
    arts = c.artifacts()
    verified = {a["code"]: a for a in c.load_json(c.RESULTS / "PRE-ART-01-T01" / "artifacts_verified.json")["artifacts"]}
    reference = device_info.battery()["temperature_c"]
    for i, code in enumerate(codes or cfg["order"]):
        summary = run_profile(code, cfg, arts, verified, reference if i else None, session, trial)
        if code.startswith("QWEN35") and summary.get("think_markers_found"):
            print("STOP: Qwen emitted <think>; propose the llama_jni.cpp change before continuing.")
            return 2
    return 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    trial = "T01"
    if "--trial" in argv:
        i = argv.index("--trial")
        trial = argv[i + 1]
        del argv[i:i + 2]
    if not (len(trial) == 3 and trial[0] == "T" and trial[1:].isdigit()):
        raise SystemExit(f"invalid trial {trial!r}")
    sys.exit(main(argv, trial))
