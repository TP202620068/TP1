"""SMK-FTS-D8-01-T01: platform SQLite full-text probe on the device.

Usage: python -I eval/scripts/fts_probe.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402
import device_info  # noqa: E402
import device_run as d  # noqa: E402

RUN_ID = "SMK-FTS-D8-01-T01"


def main() -> int:
    session = c.session_record()
    run = c.run_dir(RUN_ID)
    c.write_json(run / "config.json", {"run_id": RUN_ID, "phase": "SMK", "device_id": "D8-01", "started": c.now_iso(),
                                       "git": c.git_state(), "session": session, "test": "com.example.tp1.eval.SqliteFtsProbeTest"})
    device_info.main(RUN_ID, "start")
    out = d.instrument("com.example.tp1.eval.SqliteFtsProbeTest", {"tp1.runId": RUN_ID})
    (run / "instrumentation.txt").write_text(out, encoding="utf-8", newline="\n")
    c.log_event(run, f"instrumentation ok={d.instrument_ok(out)}")
    pulled = d.pull_run(RUN_ID, run / "raw")
    c.log_event(run, f"pulled {pulled}")
    probes = c.load_json(run / "raw" / "fts_probe.json")["probes"]
    summary = {p["probe"]: {"ok": p["ok"], "rows": p.get("rows"), "error": p.get("error")} for p in probes}
    c.write_json(run / "summary.json", {"run_id": RUN_ID, "fts5_available": summary["fts5"]["ok"], "probes": summary})
    c.write_checksums(run)
    print({k: v["ok"] for k, v in summary.items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
