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
# Samsung keys observed in the SMK-SETUP-D8-01-T01 settings dump (not guessed). Stored raw: their meaning is
# not confirmed (e.g. refresh_rate_mode, restricted_device_performance), so they are never interpreted here.
SAMSUNG_OBSERVED = [
    ("global", "protect_battery"), ("global", "battery_protection_default_value"), ("global", "ram_expand_size"),
    ("global", "restricted_device_performance"), ("global", "sem_enhanced_cpu_responsiveness"),
    ("global", "sem_power_mode_refresh_rate"), ("global", "ota_disable_automatic_update"),
    ("global", "galaxy_system_update_use_wifi_only"), ("global", "auto_omc_update"),
    ("system", "adaptive_fast_charging"), ("system", "super_fast_charging"), ("system", "wireless_fast_charging"),
    ("secure", "refresh_rate_mode"), ("secure", "screen_extra_brightness"),
]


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


def _first(pattern: str, text: str) -> str | None:
    m = re.search(pattern, text, re.M)
    return m.group(1) if m else None


def display() -> dict:
    """Effective screen state from dumpsys display/power (fields observed on D8-01, Android 17).

    display_brightness is the float the display is actually driven at (0..1, includes dimming);
    power_request_policy is BRIGHT, DIM, DOZE or OFF; dimming starts screen_dim_duration_ms before the timeout.
    """
    dd = c.adb("shell", "dumpsys", "display", check=False)
    dp = c.adb("shell", "dumpsys", "power", check=False)
    num = lambda s: float(s) if s is not None else None  # noqa: E731
    out = {
        "display_state": _first(r"^\s*Display State=(\w+)", dd),
        "display_brightness": num(_first(r"^\s*Display Brightness=([-\d.]+)", dd)),
        "power_request_policy": _first(r"^\s*mPowerRequest=policy=(\w+)", dd),
        "brightness_reason": _first(r"^\s*mBrightnessReason=(.+?)\s*$", dd),
        "use_auto_brightness": _first(r"^\s*mUseAutoBrightness=(\w+)", dd),
        "wakefulness": _first(r"^\s*mWakefulness=(\w+)", dp),
        "stay_on": _first(r"^\s*mStayOn=(\w+)", dp),
        "screen_off_timeout_setting_ms": num(_first(r"^\s*mScreenOffTimeoutSetting=(\d+)", dp)),
        "screen_dim_duration_ms": num(_first(r"^Screen dim duration: (\d+) ms", dp)),
    }
    return out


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
            "battery": battery(), "thermal": thermal(), "display": display(), "settings": st,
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


def observed_from_dump(run: Path, label: str) -> dict:
    """Allowlisted keys from the local dump plus the dump files' SHA-256. The dump itself is not versioned
    (eval/.gitignore): it holds personal data (device and account names, android_id, Bluetooth MAC)."""
    values, files = {}, {}
    for ns in ("system", "global", "secure"):
        rel = f"raw/settings_{label}_{ns}.txt"
        path = run / rel
        files[rel] = c.sha256_file(path)
        pairs = dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)
        for kns, key in SAMSUNG_OBSERVED:
            if kns == ns:
                values[f"{ns}.{key}"] = pairs.get(key)
    return {"note": "raw values; meaning not confirmed; null = key absent", "values": values,
            "dump_sha256": files}


def main(run_id: str, label: str = "start", settings_dump: bool = False, extract_only: bool = False) -> int:
    run = c.run_dir(run_id)
    path = run / "environment.json"
    env = c.load_json(path) if path.exists() else {"run_id": run_id, "device_id": "D8-01", "snapshots": []}
    if extract_only:  # no adb: add the extract to an existing snapshot taken with --settings-dump
        snap = next(s for s in env["snapshots"] if s["label"] == label and "settings_dump" in s)
        snap["samsung_settings_observed"] = observed_from_dump(run, label)
    else:
        snap = {"label": label, **snapshot()}
        if settings_dump:
            snap["settings_dump"] = dump_settings(run, label)
            snap["samsung_settings_observed"] = observed_from_dump(run, label)
        env["snapshots"].append(snap)
    c.write_json(path, env)
    print(snap)
    return 0


if __name__ == "__main__":
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    unknown = flags - {"--settings-dump", "--extract-from-dump"}
    if unknown:
        sys.exit(f"unknown flags: {sorted(unknown)}")
    sys.exit(main(*[a for a in sys.argv[1:] if not a.startswith("--")], settings_dump="--settings-dump" in flags,
                  extract_only="--extract-from-dump" in flags))
