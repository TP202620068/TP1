"""Write the versioned copy of the P100 corpus manifest (without nombre_original).

Usage: python -I eval/scripts/p100_manifest.py [--corpus DIR]

Reads <corpus>/manifest.csv (local, not versioned; default ../Corpus) and checks that it has the 12 agreed
columns and exactly the rows D0001-D0100, that every file named in nombre_final exists under <corpus>/P100 with
the recorded SHA-256, that its real format (byte signature) matches the formato column and its extension, that
P100 holds no other files, and that every referencia_ocr exists. If any check fails, nothing is written.
Otherwise writes eval/corpus/p100_manifest.csv (all columns except nombre_original) and
eval/corpus/p100_manifest.sha256 (hash of the versioned copy and of the local manifest).
"""
from __future__ import annotations

import csv
import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402

LOCAL_FIELDS = ["doc_id", "grupo", "formato", "nombre_original", "nombre_final", "sha256", "origen", "fuente",
                "licencia", "referencia_ocr", "anonimizado", "notas"]
DROPPED = "nombre_original"
OUT = c.EVAL / "corpus" / "p100_manifest.csv"
OUT_SHA = c.EVAL / "corpus" / "p100_manifest.sha256"


def real_format(path: Path) -> str:
    head = path.read_bytes()[:8]
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG"):
        return "png"
    if head.startswith(b"PK\x03\x04"):
        with zipfile.ZipFile(path) as z:
            return "docx" if "word/document.xml" in z.namelist() else "zip"
    try:
        path.read_bytes().decode("utf-8")
        return "txt"
    except UnicodeDecodeError:
        return "unknown"


def main(corpus: Path) -> int:
    manifest, p100 = corpus / "manifest.csv", corpus / "P100"
    with open(manifest, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows or list(rows[0].keys()) != LOCAL_FIELDS:
        raise SystemExit(f"unexpected columns in {manifest}")
    problems = []
    ids = [r["doc_id"] for r in rows]
    if ids != [f"D{n:04d}" for n in range(1, 101)]:
        problems.append("rows are not exactly D0001-D0100 in order")
    listed = set()
    for r in rows:
        path = p100 / r["nombre_final"]
        listed.add(path.resolve())
        if path.stem != r["doc_id"] or not path.is_file():
            problems.append(f"{r['doc_id']}: missing or misnamed file {r['nombre_final']}")
            continue
        if c.sha256_file(path) != r["sha256"]:
            problems.append(f"{r['doc_id']}: SHA-256 differs from manifest")
        fmt = real_format(path)
        if fmt != r["formato"] or path.suffix != "." + fmt:
            problems.append(f"{r['doc_id']}: format {fmt} vs column {r['formato']} / extension {path.suffix}")
        if r["referencia_ocr"] and not (corpus / r["referencia_ocr"]).is_file():
            problems.append(f"{r['doc_id']}: referencia_ocr not found")
    extra = sorted(str(p.relative_to(p100)) for p in p100.rglob("*") if p.is_file() and p.resolve() not in listed)
    if extra:
        problems.append(f"files in P100 not in manifest: {extra}")
    if problems:
        print("ABORT, nothing written:")
        for p in problems:
            print("  ", p)
        return 1

    fields = [k for k in LOCAL_FIELDS if k != DROPPED]
    buf = io.StringIO(newline="")
    w = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n", extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(buf.getvalue().encode("utf-8"))
    OUT_SHA.write_bytes((f"{c.sha256_file(OUT)}  eval/corpus/{OUT.name}\n"
                         f"{c.sha256_file(manifest)}  Corpus/manifest.csv (local, no versionado)\n").encode("utf-8"))
    print(f"{len(rows)} rows checked against {p100}; wrote {OUT.relative_to(c.REPO)} ({len(fields)} columns, "
          f"without {DROPPED}) and {OUT_SHA.relative_to(c.REPO)}")
    print(OUT_SHA.read_text(encoding="utf-8"), end="")
    return 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    corpus = c.REPO.parent / "Corpus"
    if argv[:1] == ["--corpus"] and len(argv) == 2:
        corpus = Path(argv[1])
    elif argv:
        raise SystemExit(__doc__)
    sys.exit(main(corpus))
