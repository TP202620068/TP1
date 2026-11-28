"""PRE-ART-01: download pinned GGUF revisions, verify bytes/SHA-256, keep license files.

Usage: python -I eval/scripts/fetch_artifacts.py [--run PRE-ART-01-Tnn] [CODE ...]   (default: T01, the 6 SLM candidates)
Writes results/<run>/{config.json,artifacts_verified.json,licenses/*,events.log,checksums.txt}; refuses an existing run.
"""
from __future__ import annotations

import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402

UA = {"User-Agent": "tp1-eval/1.0"}
LICENSE_NAMES = ("LICENSE", "LICENSE.md", "LICENSE.txt", "README.md")


def get(url: str, dest: Path) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r, open(tmp, "wb") as f:
        while block := r.read(1 << 20):
            f.write(block)
    tmp.replace(dest)


def main(codes: list[str], run_id: str = "PRE-ART-01-T01") -> int:
    arts = c.artifacts()
    codes = codes or [k for k, a in arts.items() if a["role"] == "candidate"]
    if (c.RESULTS / run_id / "artifacts_verified.json").exists():
        raise SystemExit(f"{run_id} already exists; use --run with a new trial")
    run = c.run_dir(run_id)
    c.write_json(run / "config.json", {"run_id": run_id, "started": c.now_iso(), "git": c.git_state(),
                                       "codes": codes, "cache_dir": str(c.CACHE)})
    out, failed = [], 0
    for code in codes:
        a = arts[code]
        dest = c.CACHE / a["repo"].replace("/", "__") / a["revision"] / a["file"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://huggingface.co/{a['repo']}/resolve/{a['revision']}/{a['file']}"
        if not dest.exists() or dest.stat().st_size != a["bytes"]:
            c.log_event(run, f"download {code} {url}")
            get(url, dest)
        size, digest = dest.stat().st_size, c.sha256_file(dest)
        ok = size == a["bytes"] and digest == a["sha256"]
        failed += not ok
        c.log_event(run, f"verify {code} bytes={size} sha256={digest} ok={ok}")
        lic = []
        for name in LICENSE_NAMES:
            target = run / "licenses" / code / name
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                get(f"https://huggingface.co/{a['repo']}/resolve/{a['revision']}/{name}", target)
                lic.append(name)
            except urllib.error.HTTPError:
                pass
        out.append({"code": code, "repo": a["repo"], "revision": a["revision"], "file": a["file"], "url": url,
                    "local_path": str(dest), "bytes_expected": a["bytes"], "bytes_actual": size,
                    "sha256_expected": a["sha256"], "sha256_actual": digest, "verified": ok, "license_files": lic})
    c.write_json(run / "artifacts_verified.json", {"finished": c.now_iso(), "artifacts": out})
    c.write_checksums(run)
    print(f"{len(out) - failed}/{len(out)} verified -> {run}")
    return 1 if failed else 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    run_id = "PRE-ART-01-T01"
    if "--run" in argv:
        i = argv.index("--run")
        run_id = argv[i + 1]
        del argv[i:i + 2]
    if not run_id.startswith("PRE-ART-01-T") or not run_id[12:].isdigit():
        raise SystemExit(f"invalid run id {run_id!r}")
    sys.exit(main(argv, run_id))
