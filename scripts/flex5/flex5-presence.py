#!/usr/bin/env python3
"""Controls Sway eDP-1 DPMS power, backlight, Wayland wake repaint, and Sway hang recovery."""
from __future__ import annotations

import glob
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

CONFIG_PATH = Path("/etc/flex5-presence.conf")
STATE_PATH = Path(f"/run/user/{os.getuid()}/flex5-presence-state.json")
BACKLIGHT_DIR = Path("/sys/class/backlight/intel_backlight")


def log(msg: str) -> None:
    print(f"[flex5-presence] {msg}", file=sys.stderr, flush=True)


def load_config() -> dict[str, str]:
    cfg: dict[str, str] = {}
    if not CONFIG_PATH.exists():
        return cfg
    for raw in CONFIG_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        cfg[k.strip()] = v.strip()
    return cfg


def parse_hhmm(value: str) -> int:
    h, m = value.split(":")
    return int(h) * 60 + int(m)


def in_time_window(now_min: int, start_min: int, end_min: int) -> bool:
    if start_min <= end_min:
        return start_min <= now_min < end_min
    return now_min >= start_min or now_min < end_min


def is_host_present(ip: str) -> bool:
    if not ip:
        return False
    try:
        # 3 ICMP probes (0.3s apart, 1s timeout): reliable even if 1st packet wakes Wi-Fi sleep,
        # without false positives from stale ARP DELAY/PROBE transitions.
        ping = subprocess.run(
            ["ping", "-c", "3", "-i", "0.3", "-W", "1", "-q", ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
            check=False,
        )
        return ping.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def find_live_sway() -> tuple[str | None, int | None]:
    uid = os.getuid()
    live_sock: str | None = None
    live_pid: int | None = None

    for sock_str in sorted(glob.glob(f"/run/user/{uid}/sway-ipc.{uid}.*.sock")):
        sock_path = Path(sock_str)
        parts = sock_path.stem.split(".")
        try:
            pid = int(parts[-1])
        except ValueError:
            continue
        comm_path = Path(f"/proc/{pid}/comm")
        if comm_path.exists():
            try:
                if comm_path.read_text(encoding="utf-8").strip() == "sway":
                    live_sock = sock_str
                    live_pid = pid
                    continue
            except OSError:
                pass
        # Remove leftover socket from an older crashed/restarted Sway instance
        try:
            sock_path.unlink(missing_ok=True)
        except OSError:
            pass

    return live_sock, live_pid


def query_sway_output_power(sock: str, output: str) -> tuple[bool, bool | None]:
    """Returns (ipc_healthy, output_power_on)."""
    try:
        res = subprocess.run(
            ["swaymsg", "-s", sock, "-t", "get_outputs", "-r"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode != 0:
            return False, None
        outputs = json.loads(res.stdout)
        for item in outputs:
            if item.get("name") == output:
                # Sway 1.8+ exposes "power" (bool), older exposes "dpms" (bool)
                pwr = item.get("power")
                if pwr is None:
                    pwr = item.get("dpms")
                return True, bool(pwr) if pwr is not None else None
        return True, None
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return False, None


def recover_hung_sway(pid: int) -> None:
    log(f"Sway PID {pid} IPC unresponsive for 2 checks; terminating session so getty@tty1 restarts kiosk")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    time.sleep(2.0)
    if Path(f"/proc/{pid}").exists():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def set_screen_power(sock: str, output: str, power_on: bool) -> bool:
    state_str = "on" if power_on else "off"
    try:
        res = subprocess.run(
            ["swaymsg", "-s", sock, "output", output, "power", state_str],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
            check=False,
        )
        if res.returncode != 0:
            return False
    except subprocess.TimeoutExpired:
        return False

    if power_on:
        # Force Wayland xdg_toplevel.configure + frame callback wakeup in Chromium Ozone/Wayland
        time.sleep(0.3)
        try:
            subprocess.run(
                [
                    "swaymsg",
                    "-s",
                    sock,
                    "fullscreen disable; fullscreen enable; seat - cursor move 1 1; seat - cursor move -1 -1",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pass
    return True


def set_brightness(pct: int) -> None:
    try:
        max_b = int((BACKLIGHT_DIR / "max_brightness").read_text().strip())
        target = max(1, int(max_b * max(5, min(100, pct)) / 100))
        (BACKLIGHT_DIR / "brightness").write_text(str(target))
    except OSError:
        pass


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"last_seen": 0.0, "power": None, "brightness": None, "sway_hangs": 0}


def save_state(state: dict) -> None:
    tmp_path = STATE_PATH.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(state), encoding="utf-8")
    tmp_path.replace(STATE_PATH)


def main() -> None:
    cfg = load_config()
    sock, sway_pid = find_live_sway()
    if not sock or not sway_pid:
        return

    state = load_state()
    ipc_ok, actual_power = query_sway_output_power(sock, cfg.get("OUTPUT_NAME", "eDP-1"))
    if not ipc_ok:
        hangs = int(state.get("sway_hangs", 0)) + 1
        state["sway_hangs"] = hangs
        save_state(state)
        if hangs >= 2:
            state["sway_hangs"] = 0
            save_state(state)
            recover_hung_sway(sway_pid)
        return

    state["sway_hangs"] = 0

    now = time.time()
    dt = datetime.now()
    now_min = dt.hour * 60 + dt.minute

    night_start = parse_hhmm(cfg.get("NIGHT_START", "23:30"))
    night_end = parse_hhmm(cfg.get("NIGHT_END", "07:30"))
    evening_start = parse_hhmm(cfg.get("EVENING_START", "20:00"))
    grace = int(cfg.get("ABSENCE_GRACE_SEC", "900"))
    output = cfg.get("OUTPUT_NAME", "eDP-1")

    is_night = in_time_window(now_min, night_start, night_end)
    seen = False
    if is_night:
        desired_power = False
    else:
        seen = is_host_present(cfg.get("PHONE_IP", "")) or is_host_present(cfg.get("PC_IP", ""))
        if seen:
            state["last_seen"] = now
        desired_power = (now - float(state.get("last_seen", 0.0))) < grace

    current_power = actual_power if actual_power is not None else state.get("power")
    if current_power != desired_power:
        if desired_power:
            is_evening = in_time_window(now_min, evening_start, night_start)
            target_pct = int(cfg.get("EVENING_BRIGHTNESS_PCT", "25")) if is_evening else int(cfg.get("DAY_BRIGHTNESS_PCT", "60"))
            set_brightness(target_pct)
            state["brightness"] = target_pct

        if set_screen_power(sock, output, desired_power):
            state["power"] = desired_power
            idle_sec = int(now - float(state.get("last_seen", 0.0)))
            log(f"Display {'ON (wake+repaint)' if desired_power else 'OFF'} | seen={seen} is_night={is_night} idle={idle_sec}s")
    elif desired_power:
        is_evening = in_time_window(now_min, evening_start, night_start)
        target_pct = int(cfg.get("EVENING_BRIGHTNESS_PCT", "25")) if is_evening else int(cfg.get("DAY_BRIGHTNESS_PCT", "60"))
        if state.get("brightness") != target_pct:
            set_brightness(target_pct)
            state["brightness"] = target_pct

    save_state(state)


if __name__ == "__main__":
    main()
