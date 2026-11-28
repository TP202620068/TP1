"""Check that no versioned file of a run carries corpus text from its local-only exports.

Usage: python -I eval/scripts/check_no_corpus_text.py EXP-ENS-D8-01-T01 [--queries Corpus/ensayo/ensayo_queries.csv] [--k 24]
       python -I eval/scripts/check_no_corpus_text.py --p100 [--corpus DIR] [--k 24] FILE...

Builds every k-character window of the fragment texts and canonical Markdown (local-only files) and scans the
string values of each versioned file (checksums.txt) for any of them. Windows inside the queries file's text or
expected passages are allowed. Prints each hit; exit code 1 if any.

--p100 scans the given versioned files instead, against the text of the P100 corpus (default ../Corpus): TXT
files, DOCX body text, the PDF text layer (needs pypdf, see requirements.txt) and ocr_referencia/*.txt. Images
have no text and are not read. A window is skipped only if, after strip(), it lies inside a phrase of
P100_ALLOWED (README, "Excepciones de check_no_corpus_text"); every other hit is reported.
"""
from __future__ import annotations

import csv
import html
import json
import re
import sys
import zipfile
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


# Phrases accepted as false positives for --p100 (documented in eval/README.md). Keep this list explicit and short.
P100_ALLOWED = [
    "de la sede electrónica del",  # BOE licence text in the licencia column; also printed in BOE documents
]


def p100_texts(corpus: Path) -> list[tuple[str, str]]:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise SystemExit("pypdf is required for --p100 (pip install -r eval/requirements.txt)")
    import logging
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    texts = []
    for p in sorted((corpus / "P100").rglob("*")):
        ext = p.suffix.lower()
        if ext == ".txt":
            texts.append((p.stem, p.read_text(encoding="utf-8")))
        elif ext == ".docx":
            with zipfile.ZipFile(p) as z:
                xml = z.read("word/document.xml").decode("utf-8")
            body = re.sub(r"<[^>]+>", "", re.sub(r"</w:p>|<w:br/>|<w:tab/>", "\n", xml))
            texts.append((p.stem, html.unescape(body)))  # XML entities: &amp; -> &, etc.
        elif ext == ".pdf":
            texts.append((p.stem, "\n".join(pg.extract_text() or "" for pg in PdfReader(str(p)).pages)))
    texts += [(f"ocr_referencia/{p.name}", p.read_text(encoding="utf-8"))
              for p in sorted((corpus / "ocr_referencia").glob("*.txt"))]
    return texts


def main_p100(files: list[Path], corpus: Path, k: int) -> int:
    windows: dict[str, set[str]] = {}
    allowed = set()
    for f in files:
        s = f.read_text(encoding="utf-8")
        for i in range(len(s) - k + 1):
            w = s[i:i + k]
            if not w.strip() or len(set(w)) <= 3:
                continue
            if any(w.strip() in a for a in P100_ALLOWED):
                allowed.add(w)
                continue
            windows.setdefault(w, set()).add(str(f))
    texts = p100_texts(corpus)
    hits: dict[tuple[str, str], set[str]] = {}
    for unit, t in texts:
        for i in range(len(t) - k + 1):
            w = t[i:i + k]
            if w in windows:
                for f in windows[w]:
                    hits.setdefault((f, unit), set()).add(w)
    print(f"{len(files)} versioned files, {len(windows)} windows of {k} chars ({len(allowed)} skipped by "
          f"P100_ALLOWED); {len(texts)} corpus texts ({sum(len(t) for _, t in texts)} chars); hits: {len(hits)}")
    for (f, unit), ws in sorted(hits.items()):
        print("HIT", f, unit, len(ws), "windows, e.g.", repr(sorted(ws)[0]))
    return 1 if hits else 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    qpath, k = c.REPO.parent / "Corpus" / "ensayo" / "ensayo_queries.csv", 24
    corpus = c.REPO.parent / "Corpus"
    if "--queries" in argv:
        i = argv.index("--queries"); qpath = Path(argv[i + 1]); del argv[i:i + 2]
    if "--k" in argv:
        i = argv.index("--k"); k = int(argv[i + 1]); del argv[i:i + 2]
    if "--corpus" in argv:
        i = argv.index("--corpus"); corpus = Path(argv[i + 1]); del argv[i:i + 2]
    if argv[:1] == ["--p100"]:
        if len(argv) < 2:
            raise SystemExit(__doc__)
        sys.exit(main_p100([Path(a) for a in argv[1:]], corpus, k))
    if len(argv) != 1:
        raise SystemExit(__doc__)
    sys.exit(main(argv[0], qpath, k))
