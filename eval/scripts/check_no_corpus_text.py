"""Check that no versioned file of a run carries corpus text from its local-only exports.

Usage: python -I eval/scripts/check_no_corpus_text.py EXP-ENS-D8-01-T01 [--queries Corpus/ensayo/ensayo_queries.csv] [--k 24]
       python -I eval/scripts/check_no_corpus_text.py --p100 [--corpus DIR] [--k 24] [--with-queries] FILE|RUN_DIR...

Builds every k-character window of the fragment texts and canonical Markdown (local-only files) and scans the
string values of each versioned file (checksums.txt) for any of them. Windows inside the queries file's text or
expected passages are allowed. Prints each hit; exit code 1 if any.

--p100 scans the given versioned files instead, against the text of the P100 corpus (default ../Corpus): TXT
files, DOCX body text, the PDF text layer (needs pypdf, see requirements.txt) and ocr_referencia/*.txt. Images
have no text and are not read. A window is skipped only if, after strip(), it lies inside a phrase of
P100_ALLOWED (README, "Excepciones de check_no_corpus_text") or if it has fewer than MIN_ALNUM (3) alphanumeric
characters (punctuation and indentation, INC-0020); every other hit is reported. Both counts are printed apart.
A RUN_DIR argument stands for the versioned files listed in its checksums.txt; if it has raw/fragments.json, the
fragment texts and canonical Markdown exported by the app are added to the corpus texts. --with-queries also adds
the texts and expected passages of Corpus/consultas_p100.csv (T3: query texts are not versioned either); no
exception list applies to them. Strings shorter than k cannot be detected and are only counted.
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


# --p100: a k-character window with fewer alphanumeric characters than this is not checked (INC-0020).
MIN_ALNUM = 3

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


def expand(args: list[Path]) -> tuple[list[Path], list[tuple[str, str]]]:
    """Files to scan, plus app-exported corpus texts of the run directories given."""
    files, extra = [], []
    for a in args:
        if a.is_dir():
            files += [a / line.split("  ", 1)[1] for line in (a / "checksums.txt").read_text(encoding="utf-8").splitlines()]
            raw = a / "raw"
            if (raw / "fragments.json").exists():
                extra += [(f"{a.name}:{f['unit_id']}#{f['ordinal']}", f["text"])
                          for f in c.load_json(raw / "fragments.json")["fragments"]]
                extra += [(f"{a.name}:{p.name}", p.read_text(encoding="utf-8")) for p in sorted(raw.glob("canonical_*.md"))]
        else:
            files.append(a)
    return files, extra


def query_texts(path: Path) -> list[tuple[str, str]]:
    out = []
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            out.append((f"consulta:{row['query_id']}", row["texto"]))
            out += [(f"pasaje:{row['query_id']}#{i + 1}", p.strip())
                    for i, p in enumerate(row["pasaje_esperado"].split("|")) if p.strip()]
    return out


def main_p100(files: list[Path], corpus: Path, k: int, with_queries: bool = False) -> int:
    files, extra = expand(files)
    protected = query_texts(corpus / "consultas_p100.csv") if with_queries else []
    short = sum(1 for _, t in protected if len(t) < k)
    windows: dict[str, set[str]] = {}
    allowed, low_alnum = set(), set()
    for f in files:
        s = f.read_text(encoding="utf-8")
        for i in range(len(s) - k + 1):
            w = s[i:i + k]
            if not w.strip() or len(set(w)) <= 3:
                continue
            if sum(ch.isalnum() for ch in w) < MIN_ALNUM:  # INC-0020: punctuation/indentation, not corpus text
                low_alnum.add(w)
                continue
            if any(w.strip() in a for a in P100_ALLOWED):
                allowed.add(w)
                continue
            windows.setdefault(w, set()).add(str(f))
    texts = p100_texts(corpus) + extra
    hits: dict[tuple[str, str], set[str]] = {}
    for unit, t in texts:
        for i in range(len(t) - k + 1):
            w = t[i:i + k]
            if w in windows:
                for f in windows[w]:
                    hits.setdefault((f, unit), set()).add(w)
    # Query texts and passages: no exception list.
    if protected:
        raw_windows: dict[str, set[str]] = {}
        for f in files:
            s = f.read_text(encoding="utf-8")
            for i in range(len(s) - k + 1):
                raw_windows.setdefault(s[i:i + k], set()).add(str(f))
        for unit, t in protected:
            for i in range(len(t) - k + 1):
                if sum(ch.isalnum() for ch in t[i:i + k]) < MIN_ALNUM:
                    low_alnum.add(t[i:i + k])
                    continue
                for f in raw_windows.get(t[i:i + k], ()):
                    hits.setdefault((f, unit), set()).add(t[i:i + k])
        texts = texts + protected
        print(f"query texts and passages added: {len(protected)} ({short} shorter than {k} chars, not detectable)")
    print(f"{len(files)} versioned files, {len(windows)} windows of {k} chars ({len(allowed)} skipped by "
          f"P100_ALLOWED; {len(low_alnum)} skipped with fewer than {MIN_ALNUM} alphanumeric characters); "
          f"{len(texts)} corpus texts ({sum(len(t) for _, t in texts)} chars); hits: {len(hits)}")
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
    with_queries = "--with-queries" in argv
    if with_queries:
        argv.remove("--with-queries")
    if argv[:1] == ["--p100"]:
        if len(argv) < 2:
            raise SystemExit(__doc__)
        sys.exit(main_p100([Path(a) for a in argv[1:]], corpus, k, with_queries))
    if len(argv) != 1:
        raise SystemExit(__doc__)
    sys.exit(main(argv[0], qpath, k))
