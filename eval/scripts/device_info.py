"""Read-only device snapshot via adb -> environment JSON.

Usage: python -I eval/scripts/device_info.py <run_id> [label]
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402

PROPS = ["ro.product.model", "ro.build.version.release", "ro.build.version.sdk", "ro.build.fingerprint",
         "ro.soc.model", "ro.product.cpu.abi"]


def battery() -> dict:
    out = c.adb("shell", "dumpsys", "battery")
    fields = {}
    for key in ("level", "temperature", "AC powered", "USB powered", "status"):
        m = re.search(rf"^\s*{re.escape(key)}: (\S+)", out, re.M)
        fields[key] = m.group(1) if m else None
    temp = fields.get("temperature")
    return {"level_pct": int(fields["level"]) if fields.get("level") else None,
            "temperature_c": int(temp) / 10 if temp else None,
            "ac_powered": fields.get("AC powered"), "usb_powered": fields.get("USB powered"), "status": fields.get("status")}


def snapshot() -> dict:
    props = {p: c.adb("shell", "getprop", p).strip() for p in PROPS}
    meminfo = {k: int(v) for k, v in re.findall(r"^(\w+):\s+(\d+) kB", c.adb("shell", "cat", "/proc/meminfo"), re.M)
               if k in ("MemTotal", "MemAvailable", "MemFree")}
    df = c.adb("shell", "df", "-k", "/data").splitlines()[-1].split()
    return {"time": c.now_iso(), "props": props, "meminfo_kb": meminfo,
            "data_storage_kb": {"total": int(df[1]), "used": int(df[2]), "available": int(df[3])},
            "battery": battery(),
            "stay_on_while_plugged_in": c.adb("shell", "settings", "get", "global", "stay_on_while_plugged_in").strip()}


def main(run_id: str, label: str = "start") -> int:
    run = c.run_dir(run_id)
    path = run / "environment.json"
    env = c.load_json(path) if path.exists() else {"run_id": run_id, "device_id": "D8-01", "snapshots": []}
    env["snapshots"].append({"label": label, **snapshot()})
    c.write_json(path, env)
    print(env["snapshots"][-1])
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
