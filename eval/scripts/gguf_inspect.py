"""Read GGUF header metadata of local artifacts (from PRE-ART-01) without loading tensors.

Usage: python -I eval/scripts/gguf_inspect.py
Writes results/PRE-ART-01-T01/gguf_metadata.json and refreshes checksums.txt.
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402

SCALAR = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
FILE_TYPES = {7: "Q8_0", 15: "Q4_K_M", 2: "Q4_0", 25: "IQ4_NL", 1: "F16", 0: "F32"}


class Reader:
    def __init__(self, f):
        self.f = f

    def scalar(self, t):
        fmt = SCALAR[t]
        return struct.unpack(fmt, self.f.read(struct.calcsize(fmt)))[0]

    def string(self):
        n = self.scalar(10)
        return self.f.read(n).decode("utf-8", "replace")

    def value(self, t):
        if t == 8:
            return self.string()
        if t == 9:
            et, n = self.scalar(4), self.scalar(10)
            if et == 8:
                for _ in range(n):
                    self.f.seek(self.scalar(10), 1)
            else:
                self.f.seek(struct.calcsize(SCALAR[et]) * n, 1)
            return {"array_len": n}
        return self.scalar(t)


def inspect(path: Path) -> dict:
    with open(path, "rb") as f:
        if f.read(4) != b"GGUF":
            raise ValueError("not GGUF")
        r = Reader(f)
        version, n_tensors, n_kv = r.scalar(4), r.scalar(10), r.scalar(10)
        kv = {}
        for _ in range(n_kv):
            k = r.string()
            kv[k] = r.value(r.scalar(4))
    tmpl = kv.get("tokenizer.chat_template", "")
    arch = kv.get("general.architecture")
    keep = {k: v for k, v in kv.items() if not isinstance(v, str) or len(v) < 200}
    keep = {k: v for k, v in keep.items() if k.startswith(("general.", "quantize.", "tokenizer.ggml.add", f"{arch}."))}
    return {
        "gguf_version": version, "n_tensors": n_tensors, "architecture": arch,
        "file_type": kv.get("general.file_type"), "file_type_name": FILE_TYPES.get(kv.get("general.file_type")),
        "imatrix": any(k.startswith("quantize.imatrix") for k in kv),
        "chat_template_sha256": c.sha256_text(tmpl) if tmpl else None,
        "chat_template_markers": {m: (m in tmpl) for m in ("<|im_start|>", "<start_of_turn>", "<think>", "enable_thinking")},
        "metadata": keep,
    }


def main() -> int:
    run = c.RESULTS / "PRE-ART-01-T01"
    verified = c.load_json(run / "artifacts_verified.json")["artifacts"]
    out = []
    for a in verified:
        p = Path(a["local_path"])
        out.append({"code": a["code"], "file": a["file"], **(inspect(p) if p.exists() else {"error": "missing"})})
    c.write_json(run / "gguf_metadata.json", {"generated": c.now_iso(), "artifacts": out})
    c.log_event(run, "gguf_inspect done")
    c.write_checksums(run)
    for a in out:
        print(a["code"], a.get("architecture"), a.get("file_type_name"), "imatrix" if a.get("imatrix") else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
