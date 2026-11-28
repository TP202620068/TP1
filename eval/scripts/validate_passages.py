"""Check that each expected passage of a queries CSV occurs literally in the exported fragments.

Usage: python -I eval/scripts/validate_passages.py EXP-ENS-D8-01-T01 [--queries Corpus/ensayo/ensayo_queries.csv]
Reads (never modifies) the queries CSV; reads raw/fragments.json and raw/canonical_<unit>.md of the run.
Writes passage_check.{json,md} in the run and refreshes checksums.txt.

Status per (query, passage), searched in every expected document of the query:
  en_fragmento      exact substring of at least one fragment text of an expected document (documents and ordinals listed)
  solo_en_markdown  not inside any single fragment, but exact substring of an expected document's canonical Markdown
  no_encontrado     not found literally; a whitespace/case-normalized search is reported as a diagnostic only
Passages are split on " | "; expected documents on ";".
"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def main(rid: str, queries_path: Path) -> int:
    run = c.RESULTS / rid
    raw = run / "raw"
    frags = c.load_json(raw / "fragments.json")["fragments"]
    by_unit: dict[str, list[dict]] = {}
    for f in frags:
        by_unit.setdefault(f["unit_id"], []).append(f)
    with open(queries_path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    checks = []
    for q in rows:
        passages = [p.strip() for p in q["pasaje_esperado"].split(" | ") if p.strip()]
        units = [u.strip() for u in q["documento_esperado"].split(";") if u.strip()]
        if not passages:
            checks.append({"query_id": q["query_id"], "passage": None, "unit_id": None, "status": "sin_pasaje",
                           "note": "no expected passage"})
            continue
        for p in passages:
            # A passage is located if any expected document holds it; every expected document is reported.
            per_unit, markdown_units, diag = {}, [], {}
            for u in units:
                chunks = by_unit.get(u, [])
                md_path = raw / f"canonical_{u}.md"
                markdown = md_path.read_text(encoding="utf-8") if md_path.exists() else None
                hits = [f["ordinal"] for f in chunks if p in f["text"]]
                if hits:
                    per_unit[u] = hits
                elif markdown is not None and p in markdown:
                    markdown_units.append(u)
                diag[u] = {"document_indexed": bool(chunks),
                           "normalized_in_fragments": [f["ordinal"] for f in chunks if norm(p) in norm(f["text"])],
                           "normalized_in_markdown": bool(markdown and norm(p) in norm(markdown))}
            status = "en_fragmento" if per_unit else "solo_en_markdown" if markdown_units else "no_encontrado"
            checks.append({"query_id": q["query_id"], "passage": p, "unit_id": ";".join(units), "status": status,
                           "found_in": per_unit, "markdown_only_in": markdown_units,
                           "ordinals": [o for hits in per_unit.values() for o in hits],
                           "diagnostic": None if status == "en_fragmento" else diag})

    problems = [x for x in checks if x["status"] not in ("en_fragmento", "sin_pasaje")]
    c.write_json(run / "passage_check.json", {"run_id": rid, "queries_file": queries_path.name,
                                              "queries_sha256": c.sha256_file(queries_path), "checks": checks,
                                              "not_in_fragment": len(problems)})
    lines = [f"# Pasajes esperados: {rid}", "", f"Consultas: `{queries_path.name}` (sha256 `{c.sha256_file(queries_path)}`)", "",
             "| query_id | documento | estado | ordinales | pasaje | diagnóstico |", "|---|---|---|---|---|---|"]
    for x in checks:
        found = "; ".join(f"{u}#{','.join(map(str, o))}" for u, o in (x.get("found_in") or {}).items())
        lines.append(f"| {x['query_id']} | {x['unit_id'] or ''} | {x['status']} | {found} | "
                     f"{(x['passage'] or '').replace('|', '/')} | {x.get('diagnostic') or ''} |")
    (run / "passage_check.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    c.write_checksums(run)
    for x in checks:
        print(x["query_id"], x["unit_id"], x["status"], x.get("found_in"), x["passage"], x.get("diagnostic") or "")
    return 1 if problems else 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    qpath = c.REPO.parent / "Corpus" / "ensayo" / "ensayo_queries.csv"
    if "--queries" in argv:
        i = argv.index("--queries")
        qpath = Path(argv[i + 1])
        del argv[i:i + 2]
    if len(argv) != 1:
        raise SystemExit(__doc__)
    sys.exit(main(argv[0], qpath))
