"""Read-only device snapshot via adb -> environment JSON.

Usage: python -I eval/scripts/device_info.py <run_id> [label] [--settings-dump]

Every adb call here only reads (getprop, cat, df, dumpsys, settings get/list, am get-standby-bucket).
--settings-dump also saves `settings list system|global|secure` to raw/ (review for personal data before commit).
Only AOSP setting keys are read individually; Samsung-specific keys are not guessed (see the dump instead).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as c  # noqa: E402

APP = "com.example.tp1"
PROPS = ["ro.product.model", "ro.build.version.release", "ro.build.version.sdk", "ro.build.fingerprint",
         "ro.soc.model", "ro.product.cpu.abi"]
MEMINFO = ("MemTotal", "MemAvailable", "MemFree", "SwapTotal", "SwapFree")
# AOSP Settings keys (namespace, key). Values are stored raw as strings; "null" means unset on the device.
SETTINGS = [
    ("system", "screen_brightness"), ("system", "screen_brightness_mode"), ("system", "screen_off_timeout"),
    ("global", "stay_on_while_plugged_in"), ("global", "airplane_mode_on"), ("global", "wifi_on"),
    ("global", "bluetooth_on"), ("global", "mobile_data"), ("global", "low_power"),
    ("global", "adaptive_battery_management_enabled"), ("global", "zen_mode"),
    ("secure", "location_mode"),
]
TEMP_RE = re.compile(r"Temperature\{([^}]*)\}")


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


def settings() -> dict:
    values = {}
    for ns, key in SETTINGS:
        v = c.adb("shell", "settings", "get", ns, key, check=False).strip()
        values[f"{ns}.{key}"] = None if v in ("", "null") else v
    return values


def thermal() -> dict:
    """Thermal status (0 none ... 6 shutdown) and the HAL temperatures that dumpsys thermalservice exposes."""
    out = c.adb("shell", "dumpsys", "thermalservice", check=False)
    status = re.search(r"^\s*Thermal Status: (\d+)", out, re.M)
    temps = []
    section = re.search(r"Current temperatures from HAL:\n((?:\s+.*\n?)*)", out)
    for body in TEMP_RE.findall(section.group(1) if section else ""):
        f = dict(re.findall(r"(\w+)=([^,]+)", body))
        temps.append({"name": f.get("mName", "").strip(), "type": f.get("mType"),
                      "value_c": float(f["mValue"]) if "mValue" in f else None, "status": f.get("mStatus")})
    result = {"status": int(status.group(1)) if status else None, "hal_temperatures": temps}
    if status is None:
        result["unparsed_head"] = out[:1500]
    return result


def standby_bucket() -> str | None:
    out = c.adb("shell", "am", "get-standby-bucket", APP, check=False).strip()
    return out or None


def snapshot() -> dict:
    props = {p: c.adb("shell", "getprop", p).strip() for p in PROPS}
    meminfo = {k: int(v) for k, v in re.findall(r"^(\w+):\s+(\d+) kB", c.adb("shell", "cat", "/proc/meminfo"), re.M)
               if k in MEMINFO}
    df = c.adb("shell", "df", "-k", "/data").splitlines()[-1].split()
    uptime = c.adb("shell", "cat", "/proc/uptime").split()
    st = settings()
    return {"time": c.now_iso(), "props": props, "meminfo_kb": meminfo,
            "data_storage_kb": {"total": int(df[1]), "used": int(df[2]), "available": int(df[3])},
            "uptime_s": float(uptime[0]) if uptime else None,
            "battery": battery(), "thermal": thermal(), "settings": st,
            "stay_on_while_plugged_in": st["global.stay_on_while_plugged_in"],
            "app_standby_bucket": standby_bucket()}


def dump_settings(run: Path, label: str) -> list[str]:
    raw = run / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    names = []
    for ns in ("system", "global", "secure"):
        name = f"settings_{label}_{ns}.txt"
        text = c.adb("shell", "settings", "list", ns)
        (raw / name).write_text(text.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
        names.append(f"raw/{name}")
    return names


def main(run_id: str, label: str = "start", settings_dump: bool = False) -> int:
    run = c.run_dir(run_id)
    path = run / "environment.json"
    env = c.load_json(path) if path.exists() else {"run_id": run_id, "device_id": "D8-01", "snapshots": []}
    snap = {"label": label, **snapshot()}
    if settings_dump:
        snap["settings_dump"] = dump_settings(run, label)
    env["snapshots"].append(snap)
    c.write_json(path, env)
    print(snap)
    return 0


if __name__ == "__main__":
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    unknown = flags - {"--settings-dump"}
    if unknown:
        sys.exit(f"unknown flags: {sorted(unknown)}")
    sys.exit(main(*[a for a in sys.argv[1:] if not a.startswith("--")], settings_dump="--settings-dump" in flags))
