"""Regenerate a corpus folder manifest after approved file replacements.

Usage: python -I eval/scripts/corpus_manifest.py [--folder DIR] [--changed ENS05=anonimizado ...] [--note ENS11="XLSX admitido" ...]

Recomputes size and SHA-256 of every file listed in <folder>/<name>_manifest.csv. Files not named in --changed
must keep their recorded size and hash; otherwise nothing is written. The previous manifest is kept as
<name>_manifest_v<N>.csv (never overwritten); --changed rows get the given note, --note only replaces the note.
"""
from __future__ import annotations

import csv
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402

FIELDS = ["nuevo_nombre", "nombre_original", "formato", "tamano_bytes", "sha256", "nota"]


def main(folder: Path, changed: dict[str, str], notes: dict[str, str] | None = None) -> int:
    notes = notes or {}
    manifest = folder / f"{folder.name}_manifest.csv"
    with open(manifest, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows or list(rows[0].keys()) != FIELDS:
        raise SystemExit(f"unexpected manifest columns in {manifest}")
    units = {Path(r["nuevo_nombre"]).stem: r for r in rows}
    unknown = (set(changed) | set(notes)) - set(units)
    if unknown:
        raise SystemExit(f"--changed names not in manifest: {sorted(unknown)}")
    listed = {r["nuevo_nombre"] for r in rows}
    extra = sorted(p.name for p in folder.iterdir() if p.is_file() and p.stem.startswith("ENS") and p.name not in listed)
    if extra:
        raise SystemExit(f"files not in manifest: {extra}")

    report, problems, new_rows = [], [], []
    for r in rows:
        unit, path = Path(r["nuevo_nombre"]).stem, folder / r["nuevo_nombre"]
        size, digest = path.stat().st_size, c.sha256_file(path)
        same = size == int(r["tamano_bytes"]) and digest == r["sha256"]
        if unit in changed:
            if same:
                problems.append(f"{unit}: declared changed but size and hash are unchanged")
            status = "changed"
            note = changed[unit]
        else:
            if not same:
                problems.append(f"{unit}: size/hash differ from manifest")
            status = "unchanged" if same else "DIFFERENT"
            note = notes.get(unit, r["nota"])
            if unit in notes:
                status += "+note"
        report.append((r["nuevo_nombre"], status, r["tamano_bytes"], size, r["sha256"], digest))
        new_rows.append({**r, "tamano_bytes": str(size), "sha256": digest, "nota": note})

    for name, status, old_size, size, old_hash, digest in report:
        print(f"{name:12} {status:10} {old_size:>8} -> {size:>8}  {old_hash[:16]}… -> {digest[:16]}…")
    if problems:
        print("ABORT, nothing written:", "; ".join(problems))
        return 1

    n = 1
    while (backup := folder / f"{folder.name}_manifest_v{n}.csv").exists():
        n += 1
    shutil.copy2(manifest, backup)
    if c.sha256_file(backup) != c.sha256_file(manifest):
        raise SystemExit("backup copy mismatch; manifest left untouched")
    staged = folder / f"{folder.name}_manifest.csv.part"
    with open(staged, "x", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
        w.writeheader()
        w.writerows(new_rows)
    staged.replace(manifest)
    print(f"previous manifest kept as {backup.name}; {manifest.name} sha256 {c.sha256_file(manifest)}")
    return 0


if __name__ == "__main__":
    argv, changed, notes = sys.argv[1:], {}, {}
    folder = c.REPO.parent / "Corpus" / "ensayo"
    while argv:
        flag = argv.pop(0)
        if flag == "--folder":
            folder = Path(argv.pop(0))
        elif flag in ("--changed", "--note"):
            unit, _, note = argv.pop(0).partition("=")
            if not note:
                raise SystemExit(f"{flag} needs UNIT=note")
            (changed if flag == "--changed" else notes)[unit] = note
        else:
            raise SystemExit(f"unknown argument {flag!r}")
    if not changed and not notes:
        raise SystemExit("nothing declared as changed")
    sys.exit(main(folder, changed, notes))
