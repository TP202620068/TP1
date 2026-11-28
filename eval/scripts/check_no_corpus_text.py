"""Check that no versioned file of a run carries corpus text from its local-only exports.

Usage: python -I eval/scripts/check_no_corpus_text.py EXP-ENS-D8-01-T01 [--queries Corpus/ensayo/ensayo_queries.csv] [--k 24]

Builds every k-character window of the fragment texts and canonical Markdown (local-only files) and scans the
string values of each versioned file (checksums.txt) for any of them. Windows inside the queries file's text or
expected passages are allowed. Prints each hit; exit code 1 if any.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402


def strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield k
            yield from strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from strings(v)


def main(rid: str, queries: Path, k: int) -> int:
    run = c.RESULTS / rid
    raw = run / "raw"
    corpus = [f["text"] for f in c.load_json(raw / "fragments.json")["fragments"]]
    corpus += [p.read_text(encoding="utf-8") for p in sorted(raw.glob("canonical_*.md"))]
    windows = {t[i:i + k] for t in corpus for i in range(len(t) - k + 1)}
    windows = {w for w in windows if w.strip() and len(set(w)) > 3}  # skip blank/runs like '------'
    with open(queries, encoding="utf-8", newline="") as f:
        allowed = [v for row in csv.DictReader(f) for v in row.values() if v]
    versioned = [line.split("  ", 1)[1] for line in (run / "checksums.txt").read_text(encoding="utf-8").splitlines()]
    hits = []
    for rel in versioned:
        path = run / rel
        text = path.read_text(encoding="utf-8", errors="replace")
        values = list(strings(json.loads(text))) if path.suffix == ".json" else [text]
        for s in values:
            for i in range(len(s) - k + 1):
                w = s[i:i + k]
                # strip(): table cells add padding around an allowed passage (passage_check.md)
                if w in windows and not any(w.strip() in a for a in allowed):
                    hits.append((rel, w))
                    break
    print(f"{len(versioned)} versioned files scanned; {len(windows)} corpus windows of {k} chars; hits: {len(hits)}")
    for rel, w in hits:
        print("HIT", rel, repr(w))
    return 1 if hits else 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    qpath, k = c.REPO.parent / "Corpus" / "ensayo" / "ensayo_queries.csv", 24
    if "--queries" in argv:
        i = argv.index("--queries"); qpath = Path(argv[i + 1]); del argv[i:i + 2]
    if "--k" in argv:
        i = argv.index("--k"); k = int(argv[i + 1]); del argv[i:i + 2]
    if len(argv) != 1:
        raise SystemExit(__doc__)
    sys.exit(main(argv[0], qpath, k))
