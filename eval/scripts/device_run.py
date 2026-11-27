"""adb helpers to run one instrumented eval test in a fresh process and pull its raw output."""
from __future__ import annotations

import base64
import io
import json
import tarfile
from pathlib import Path

import common as c

APP = "com.example.tp1"
RUNNER = f"{APP}.test/androidx.test.runner.AndroidJUnitRunner"


def instrument(test: str, args: dict[str, str]) -> str:
    """Each call starts a new instrumentation process (am instrument force-stops the target first)."""
    c.adb("shell", "am", "force-stop", APP)
    cmd = ["shell", "am", "instrument", "-w", "-r", "-e", "class", test]
    for k, v in args.items():
        cmd += ["-e", k, v]
    return c.adb(*cmd, RUNNER, check=False)


def b64(obj) -> str:
    return base64.b64encode(json.dumps(obj, ensure_ascii=False).encode("utf-8")).decode("ascii")


def pull_run(run_id: str, dest: Path) -> list[str]:
    """Copy files/eval/<run_id>/ out of the debuggable app's private storage."""
    data = c.adb("exec-out", "run-as", APP, "tar", "cf", "-", "-C", f"files/eval/{run_id}", ".", binary=True)
    dest.mkdir(parents=True, exist_ok=True)
    names = []
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for m in tar.getmembers():
            if m.isfile() and not m.name.endswith(".part"):
                name = Path(m.name).name
                (dest / name).write_bytes(tar.extractfile(m).read())
                names.append(name)
    return names


def instrument_ok(output: str) -> bool:
    return "INSTRUMENTATION_CODE: -1" in output and "FAILURES!!!" not in output and "INSTRUMENTATION_FAILED" not in output
