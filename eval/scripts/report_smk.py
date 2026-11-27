"""Aggregate SMK-SLM summaries into results/SMK-SLM-REPORT/{smk_slm.csv,smk_slm.md} (median and range of 3 measured runs).

Usage: python -I eval/scripts/report_smk.py
"""
from __future__ import annotations

import csv
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402

FIELDS = ["ttft_ms", "decode_tok_s", "prefill_tok_s", "total_ms", "generated_tokens"]


def agg(values):
    values = [v for v in values if v is not None]
    if not values:
        return None, None, None
    return statistics.median(values), min(values), max(values)


def main() -> int:
    rows = []
    for run in sorted(c.RESULTS.glob("SMK-SLM-*-D8-01-T*")):
        s = c.load_json(run / "summary.json")
        a = c.load_json(run / "config.json")["artifact"]
        gens = [g for g in s["metrics"]["generations"] if not g["warmup"]]
        row = {"run_id": s["run_id"], "code": s["code"], "repo": a["repo"], "revision": a["revision"], "file": a["file"],
               "bytes": a["bytes"], "sha256": a["sha256"], "passed": s["passed"],
               "load_ms": s["metrics"]["t_load_ms"], "ram_peak_vmhwm_mb": s["metrics"]["ram_peak_vmhwm_mb"],
               "ram_peak_delta_mb": s["metrics"]["ram_peak_delta_mb"], "think_markers": ";".join(s["think_markers_found"])}
        for f in FIELDS:
            med, lo, hi = agg([g.get(f) for g in gens])
            row[f"{f}_median"], row[f"{f}_min"], row[f"{f}_max"] = med, lo, hi
        rows.append(row)
    out = c.run_dir("SMK-SLM-REPORT")
    if rows:
        with open(out / "smk_slm.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        fmt = lambda v: "" if v is None else (f"{v:.1f}" if isinstance(v, float) else str(v))
        cols = ["code", "passed", "load_ms", "ttft_ms_median", "decode_tok_s_median", "ram_peak_vmhwm_mb", "think_markers"]
        md = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
        md += ["| " + " | ".join(fmt(r[k]) for k in cols) + " |" for r in rows]
        (out / "smk_slm.md").write_text("\n".join(md) + "\n", encoding="utf-8", newline="\n")
        print("\n".join(md))
    c.write_checksums(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
