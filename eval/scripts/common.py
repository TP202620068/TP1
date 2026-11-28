"""Shared helpers for eval scripts. Standard library only."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import subprocess
from pathlib import Path

EVAL = Path(__file__).resolve().parents[1]
REPO = EVAL.parent
CONFIGS = EVAL / "configs"
RESULTS = EVAL / "results"
CACHE = Path(os.environ.get("TP1_EVAL_CACHE", EVAL / ".cache"))
ADB_ENV = {**os.environ, "MSYS_NO_PATHCONV": "1"}


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True, text=True).stdout.strip()


def git_state() -> dict:
    """SUT identity: HEAD plus the tree hash of app/src/main, which eval-only commits do not change."""
    return {
        "head_commit": git("rev-parse", "HEAD"),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "sut_tree_app_src_main": git("rev-parse", "HEAD:app/src/main"),
        "sut_dirty_app_src_main": bool(git("status", "--porcelain", "--", "app/src/main")),
        "dirty_paths": git("status", "--porcelain").splitlines(),
    }


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_json(path: Path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=False)
        f.write("\n")


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def artifacts() -> dict[str, dict]:
    return {a["code"]: a for a in load_json(CONFIGS / "artifacts.json")["artifacts"]}


def run_dir(run_id: str) -> Path:
    d = RESULTS / run_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_event(run: Path, message: str) -> None:
    with open(run / "events.log", "a", encoding="utf-8", newline="\n") as f:
        f.write(f"{now_iso()} {message}\n")


def corpus_text(p: Path) -> bool:
    """Local-only exports holding corpus text (see eval/.gitignore); hashes go to local_only_sha256.txt.
    core_<unit>.json (T3: chunk offsets and text hashes per document) stays local with them, and so do the T5
    answers.json and prompts.json (generated text and formatted prompts with corpus passages)."""
    return p.parent.name == "raw" and (p.name in ("fragments.json", "vectors.json", "answers.json", "prompts.json")
                                       or (p.name.startswith("canonical_") and p.suffix == ".md")
                                       or (p.name.startswith("core_") and p.suffix == ".json"))


def unversioned(p: Path) -> bool:
    """Local-only files (see eval/.gitignore): full settings dumps (hashes in environment.json) and corpus text."""
    return (p.parent.name == "raw" and p.name.startswith("settings_") and p.suffix == ".txt") or corpus_text(p)


def write_checksums(run: Path) -> None:
    """checksums.txt lists versioned files only; local corpus-text exports are hashed in local_only_sha256.txt."""
    lines, local = [], []
    for p in sorted(run.rglob("*")):
        if not p.is_file() or p.name in ("checksums.txt", "local_only_sha256.txt"):
            continue
        entry = f"{sha256_file(p)}  {p.relative_to(run).as_posix()}"
        if corpus_text(p):
            local.append(entry)
        elif not unversioned(p):
            lines.append(entry)
    (run / "checksums.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    if local:
        (run / "local_only_sha256.txt").write_text("\n".join(local) + "\n", encoding="utf-8", newline="\n")


def verify_checksums(run: Path) -> list[str]:
    bad = []
    for line in (run / "checksums.txt").read_text(encoding="utf-8").splitlines():
        digest, rel = line.split("  ", 1)
        if sha256_file(run / rel) != digest:
            bad.append(rel)
    return bad


SESSIONS = CONFIGS / "sessions"


def _empty_fields(node, prefix: str = "") -> list[str]:
    if isinstance(node, dict):
        return [p for k, v in node.items() if not k.startswith("_") for p in _empty_fields(v, f"{prefix}{k}.")]
    return [prefix.rstrip(".")] if node is None else []


def session_record(device_id: str = "D8-01") -> dict:
    """Manual session sheet (configs/sessions/SES-<device>-<date>.json), copied with its hash into config.json.

    The session is TP1_SESSION if set, otherwise today's local date. A missing sheet stops the run.
    """
    sid = os.environ.get("TP1_SESSION") or f"SES-{device_id}-{_dt.date.today().isoformat()}"
    path = SESSIONS / f"{sid}.json"
    if not path.exists():
        raise SystemExit(f"Missing session sheet {path.relative_to(REPO).as_posix()}: copy the template and fill it in.")
    content = load_json(path)
    empty = _empty_fields(content)
    if empty:
        print(f"WARNING {sid}: empty fields {empty}")
    return {"session_id": sid, "file": path.relative_to(REPO).as_posix(), "sha256": sha256_file(path),
            "empty_fields": empty, "content": content}


def adb(*args: str, check: bool = True, binary: bool = False):
    r = subprocess.run(["adb", *args], env=ADB_ENV, capture_output=True, text=not binary)
    if check and r.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed: {r.stderr}")
    return r.stdout
