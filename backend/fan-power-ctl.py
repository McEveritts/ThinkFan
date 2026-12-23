#!/usr/bin/python3 -I
"""Hardware backend CLI for ThinkFan (Fan Speed & CPU Power Limit Control).

Unprivileged usage:
    fan-power-ctl status

Privileged usage (via root / pkexec / systemd):
    fan-power-ctl set-fan preset <quiet|auto|max>
    fan-power-ctl set-fan manual <0-100>
    fan-power-ctl set-fan auto
    fan-power-ctl ping-watchdog
    fan-power-ctl set-power preset <saver|balanced|boost>
    fan-power-ctl set-power manual <watts>
    fan-power-ctl enable-thinkpad-fan
    fan-power-ctl sample-power [--interval 2]   (systemd only; blocked under pkexec)
    fan-power-ctl follow-power-profile [--interval 2]   (systemd only; blocked under pkexec)
"""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

WATCHDOG_SECONDS = 30
THERMAL_OVERRIDE_TEMP_C = 95.0
THERMAL_OVERRIDE_LOW_FAN_TEMP_C = 90.0
FAN_OFF_MAX_TEMP_C = 65.0
THERMAL_WINDOW_SIZE = 3
THERMAL_WINDOW_HITS = 2
THINKPAD_MAX_LEVEL = 7
THINKPAD_QUIET_LEVEL = 2
THINKPAD_LEVELS = (*(str(n) for n in range(THINKPAD_MAX_LEVEL + 1)), "full-speed")
# Steady fan speed in RPM at each of THINKPAD_LEVELS, by DMI product_version. The steps are uneven,
# some levels share a speed, and full-speed runs the fan well past level 7.
THINKPAD_FAN_RPM = {
    "ThinkPad X1 Carbon Gen 8": (0, 3020, 3020, 3870, 4640, 4640, 5270, 5270, 7300),
}
# Models not measured yet: evenly spaced levels, with level 7 at 75% of full speed.
THINKPAD_FAN_RPM_ESTIMATE = (0, 750, 1500, 2250, 3000, 3750, 4500, 5250, 7000)
# How Quiet and Auto follow temperature on ThinkPads. Slowest first: (level, step up to it at this °C,
# step back down from it below this °C), compared with the average of the last FAN_CURVE_SAMPLES
# readings so short spikes don't move the fan. Left alone, the EC's own Auto never exceeds level 7.
FAN_CURVES = {
    "quiet": ((str(THINKPAD_QUIET_LEVEL), 0, 0), ("3", 82, 75), ("5", 90, 82)),
    "auto": (("auto", 0, 0), ("full-speed", 85, 78)),
}
FAN_CURVE_SAMPLES = 10
HWMON_QUIET_PWM_PCT = 30
HWMON_MIN_WARM_PCT = 15

# At this sustained limit (PL1) and below, the burst limit (PL2) is the same: no bursting at low power.
NO_BURST_MAX_W = 10

FAN_PRESETS = ("quiet", "auto", "max")
POWER_PRESETS = ("saver", "balanced", "boost")

STATE_REL_PATH = Path("run/fan-power-ctl/state.json")
RUN_BASELINE_REL_PATH = Path("run/fan-power-ctl/baseline.json")
VAR_BASELINE_REL_PATH = Path("var/lib/fan-power-ctl/baseline.json")
LIVE_POWER_REL_PATH = Path("run/fan-power-ctl/live_power.json")
LOCK_REL_PATH = Path("run/fan-power-ctl/lock")
MODPROBE_REL_PATH = Path("etc/modprobe.d/thinkpad-fan-control.conf")
THROTTLED_CONF_REL_PATH = Path("etc/throttled.conf")
THROTTLED_BACKUP_REL_PATH = Path("etc/throttled.conf.fan-power-ctl.bak")
LIVE_POWER_MAX_AGE_S = 15.0

# Presets switch profiles through power-profiles-daemon, which sets the CPU energy preference (EPP)
# together with the firmware platform_profile. Writing platform_profile alone leaves EPP behind,
# and the daemon later restores its own saved profile over it.
PPD_PROFILE_FOR_PLATFORM = {"low-power": "power-saver", "balanced": "balanced", "performance": "performance"}
PRESET_FOR_PLATFORM = {"low-power": "saver", "balanced": "balanced", "performance": "boost"}
PPD_BUS_TARGETS = (
    ("org.freedesktop.UPower.PowerProfiles", "/org/freedesktop/UPower/PowerProfiles", "org.freedesktop.UPower.PowerProfiles"),
    ("net.hadess.PowerProfiles", "/net/hadess/PowerProfiles", "net.hadess.PowerProfiles"),
)


class ControlError(Exception):
    """Raised when a requested hardware action cannot be completed."""


def is_privileged_context() -> bool:
    return (
        os.geteuid() == 0
        or os.getuid() == 0
        or os.geteuid() != os.getuid()
        or "PKEXEC_UID" in os.environ
        or "SUDO_UID" in os.environ
    )


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def read_int(path: Path) -> int | None:
    raw = read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def write_text(path: Path, value: str) -> None:
    try:
        path.write_text(value, encoding="utf-8")
    except PermissionError as exc:
        raise ControlError(f"Permission denied writing {path}. Run via pkexec or sudo.") from exc
    except OSError as exc:
        raise ControlError(f"Failed writing {value.strip()!r} to {path}: {exc.strerror or exc}") from exc


def write_json_atomic(path: Path, payload: dict[str, Any], *, mode: int = 0o644) -> None:
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def load_json(path: Path) -> dict[str, Any]:
    raw = read_text(path)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def burst_limit_w(pl1_w: int, pl2_w: int) -> int:
    return pl1_w if pl1_w <= NO_BURST_MAX_W else pl2_w


def pct_to_pwm(pct: int) -> int:
    clamped = max(0, min(100, pct))
    return round((clamped / 100.0) * 255)


def pwm_to_pct(pwm: int) -> int:
    clamped = max(0, min(255, pwm))
    return round((clamped / 255.0) * 100)


def _boottime_offset_s() -> float:
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()
    return 0.0


def _find_modprobe() -> str:
    for candidate in ("/usr/sbin/modprobe", "/sbin/modprobe", "/usr/bin/modprobe"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise ControlError("modprobe binary was not found on this system.")


def _find_busctl() -> str | None:
    for candidate in ("/usr/bin/busctl", "/bin/busctl"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


class HardwareController:
    def __init__(self, root: Path = Path("/")) -> None:
        self.root = root
        self.state_path = root / STATE_REL_PATH
        self.var_baseline_path = root / VAR_BASELINE_REL_PATH
        self.run_baseline_path = root / RUN_BASELINE_REL_PATH
        self.live_power_path = root / LIVE_POWER_REL_PATH
        self.lock_path = root / LOCK_REL_PATH
        self.throttled_conf_path = root / THROTTLED_CONF_REL_PATH
        self.throttled_backup_path = root / THROTTLED_BACKUP_REL_PATH
        self._fan_curve_temps: deque[float] = deque(maxlen=FAN_CURVE_SAMPLES)

    @contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_boot_id(self) -> str | None:
        return read_text(self.root / "proc/sys/kernel/random/boot_id")

    def _active_power_section(self) -> str:
        ps_base = self.root / "sys/class/power_supply"
        if ps_base.exists():
            saw_mains = False
            for ps_dir in sorted(p for p in ps_base.iterdir() if p.is_dir()):
                ps_type = (read_text(ps_dir / "type") or "").lower()
                if ps_type == "mains":
                    saw_mains = True
                    if read_int(ps_dir / "online") == 1:
                        return "AC"
            if saw_mains:
                return "BATTERY"
            for ac_dir in sorted(ps_base.glob("AC*")):
                val = read_int(ac_dir / "online")
                if val is not None:
                    return "AC" if val == 1 else "BATTERY"
        return "AC"

    def _parse_throttled_flags(self) -> tuple[bool, bool]:
        raw = read_text(self.throttled_conf_path)
        if not raw:
            return False, False
        enabled = True
        autoreload = False
        section = ""
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")):
                continue
            sec_m = re.match(r"^\[([^\]]+)\]\s*(?:[#;].*)?$", stripped)
            if sec_m:
                section = sec_m.group(1).strip().upper()
                continue
            if section == "GENERAL":
                m_en = re.match(r"^Enabled\s*[:=]\s*([^\s#;]+)", stripped, re.IGNORECASE)
                if m_en:
                    enabled = m_en.group(1).lower() not in ("false", "0", "no", "off")
                m_ar = re.match(r"^Autoreload\s*[:=]\s*([^\s#;]+)", stripped, re.IGNORECASE)
                if m_ar:
                    autoreload = m_ar.group(1).lower() in ("true", "1", "yes", "on")
        return enabled, autoreload

    def _throttled_enabled(self) -> bool:
        enabled, _ = self._parse_throttled_flags()
        return enabled

    def _create_throttled_backup_once(self, original: str, mode: int) -> None:
        try:
            fd = os.open(
                self.throttled_backup_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                mode,
            )
        except FileExistsError:
            return
        except OSError:
            return
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(original)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            pass

    def _sync_throttled_conf(self, pl1_w: int, pl2_w: int) -> tuple[str | None, str | None]:
        enabled, autoreload = self._parse_throttled_flags()
        if not self.throttled_conf_path.exists() or not enabled:
            return None, None
        try:
            st = os.stat(self.throttled_conf_path)
            orig_mode = stat.S_IMODE(st.st_mode)
            original = self.throttled_conf_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ControlError(f"Failed reading {self.throttled_conf_path}: {exc.strerror or exc}") from exc

        target_section = self._active_power_section()
        lines = original.splitlines(keepends=True)
        out: list[str] = []
        current_section = ""
        saw_target = False
        replaced_pl1 = False
        replaced_pl2 = False

        def flush_missing() -> None:
            nonlocal replaced_pl1, replaced_pl2
            if not saw_target:
                return
            if not replaced_pl1 or not replaced_pl2:
                if out and not out[-1].endswith("\n"):
                    out[-1] = out[-1] + "\n"
                if not replaced_pl1:
                    out.append(f"PL1_Tdp_W: {int(pl1_w)}\n")
                    replaced_pl1 = True
                if not replaced_pl2:
                    out.append(f"PL2_Tdp_W: {int(pl2_w)}\n")
                    replaced_pl2 = True

        for line in lines:
            stripped = line.strip()
            sec_m = re.match(r"^\[([^\]]+)\]\s*(?:[#;].*)?$", stripped)
            if sec_m:
                if current_section == target_section:
                    flush_missing()
                current_section = sec_m.group(1).strip().upper()
                if current_section == target_section:
                    saw_target = True
                out.append(line)
                continue

            if current_section == target_section and not stripped.startswith(("#", ";")):
                m_pl1 = re.match(r"^(\s*PL1_Tdp_W\s*[:=]\s*)([^\s#;]+)(.*)$", line, re.IGNORECASE)
                if m_pl1:
                    eol = "\n" if line.endswith("\n") else ""
                    suffix = m_pl1.group(3).rstrip("\r\n")
                    out.append(f"{m_pl1.group(1)}{int(pl1_w)}{suffix}{eol}")
                    replaced_pl1 = True
                    continue
                m_pl2 = re.match(r"^(\s*PL2_Tdp_W\s*[:=]\s*)([^\s#;]+)(.*)$", line, re.IGNORECASE)
                if m_pl2:
                    eol = "\n" if line.endswith("\n") else ""
                    suffix = m_pl2.group(3).rstrip("\r\n")
                    out.append(f"{m_pl2.group(1)}{int(pl2_w)}{suffix}{eol}")
                    replaced_pl2 = True
                    continue

            out.append(line)

        if current_section == target_section:
            flush_missing()

        if not saw_target:
            return None, f"/etc/throttled.conf has no [{target_section}] section; throttled may override RAPL."

        updated = "".join(out)
        self._create_throttled_backup_once(original, orig_mode)

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.throttled_conf_path.parent,
                prefix=".throttled.conf.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(updated)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, orig_mode)
            os.replace(tmp_path, self.throttled_conf_path)
        except OSError as exc:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise ControlError(f"Failed updating {self.throttled_conf_path}: {exc.strerror or exc}") from exc

        warn = None if autoreload else "/etc/throttled.conf has Autoreload=False; restart throttled to apply."
        return target_section, warn

    def _is_live_cache_fresh(self, cached: dict[str, Any]) -> bool:
        if not cached:
            return False
        boot_id = self._read_boot_id()
        cached_boot = cached.get("boot_id")
        if boot_id is not None and cached_boot not in (None, boot_id):
            return False
        mono_s = cached.get("monotonic_s")
        if isinstance(mono_s, (int, float)):
            age = time.monotonic() - float(mono_s)
            return 0.0 <= age <= LIVE_POWER_MAX_AGE_S
        epoch_s = cached.get("epoch_s")
        if isinstance(epoch_s, (int, float)):
            age = time.time() - float(epoch_s)
            return 0.0 <= age <= LIVE_POWER_MAX_AGE_S
        return False

    def _sampler_watchdog_active(self) -> bool:
        cached = load_json(self.live_power_path)
        return bool(cached.get("watchdog_managed")) and self._is_live_cache_fresh(cached)

    def _compute_energy_delta_w(
        self,
        prev_uj: int,
        cur_uj: int,
        dt_s: float,
        max_range_uj: int | None,
    ) -> float | None:
        if dt_s <= 0:
            return None
        if cur_uj >= prev_uj:
            delta_uj = cur_uj - prev_uj
        elif max_range_uj and max_range_uj > prev_uj:
            delta_uj = (max_range_uj - prev_uj) + cur_uj
        else:
            return None
        watts = (delta_uj / 1_000_000.0) / dt_s
        if watts < 0 or watts > 500.0:
            return None
        return round(watts, 1)

    def _read_rapl_energy_uj(self, zone_rel: str) -> tuple[int | None, int | None]:
        zone = self.root / "sys/class/powercap" / zone_rel
        energy = read_int(zone / "energy_uj")
        if energy is None:
            return None, None
        max_range = read_int(zone / "max_energy_range_uj")
        return energy, max_range

    def _read_fallback_supply_watts(self) -> tuple[float | None, str | None, str | None]:
        for hwmon in self._iter_hwmon_dirs():
            for pfile in sorted(hwmon.glob("power*_input")):
                uw = read_int(pfile)
                if uw is not None and uw > 0:
                    name = read_text(hwmon / "name") or hwmon.name
                    scope = "cpu" if name in ("k10temp", "zenpower", "amdgpu") else "system"
                    return round(uw / 1_000_000.0, 1), f"hwmon:{name}", scope
        ps_base = self.root / "sys/class/power_supply"
        if ps_base.exists():
            for ps in sorted(p for p in ps_base.iterdir() if p.is_dir()):
                uw = read_int(ps / "power_now")
                if uw is not None and uw > 0:
                    return round(uw / 1_000_000.0, 1), f"power_supply:{ps.name}", "system"
        return None, None, None

    def _get_live_power_watts(self) -> tuple[float | None, str | None, str | None]:
        cached = load_json(self.live_power_path)
        if self._is_live_cache_fresh(cached) and isinstance(cached.get("live_w"), (int, float)):
            source = str(cached.get("source") or "intel-rapl:0")
            scope = str(cached.get("scope") or ("cpu" if source.startswith("intel-rapl") else "system"))
            return round(float(cached["live_w"]), 1), source, scope

        # Direct short sample only when running with permission to read RAPL energy_uj.
        energy1, max_range = self._read_rapl_energy_uj("intel-rapl:0")
        if energy1 is not None:
            t1 = time.monotonic()
            time.sleep(0.15)
            energy2, _ = self._read_rapl_energy_uj("intel-rapl:0")
            t2 = time.monotonic()
            if energy2 is not None:
                watts = self._compute_energy_delta_w(energy1, energy2, t2 - t1, max_range)
                if watts is not None:
                    return watts, "intel-rapl:0", "cpu"

        return self._read_fallback_supply_watts()

    def sample_power_loop(self, interval_s: float = 2.0, *, iterations: int = 0) -> None:
        if not math.isfinite(interval_s) or interval_s < 0.5 or interval_s > 10.0:
            raise ControlError("Sample interval must be a finite number between 0.5 and 10 seconds.")
        stop = False

        def _handle_stop(_signum: int, _frame: Any) -> None:
            nonlocal stop
            stop = True

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        boot_id = self._read_boot_id()
        prev_pkg, max_pkg = self._read_rapl_energy_uj("intel-rapl:0")
        prev_psys, max_psys = self._read_rapl_energy_uj("intel-rapl:1")
        prev_t = time.monotonic()
        prev_boot_off = _boottime_offset_s()
        last_wd_ping = 0.0
        wd_ok = False

        first_wait = min(0.2, interval_s)
        count = 0
        while not stop:
            wait_s = first_wait if count == 0 else interval_s
            deadline = time.monotonic() + wait_s
            while not stop and time.monotonic() < deadline:
                time.sleep(min(0.2, max(0.01, deadline - time.monotonic())))
            if stop:
                break

            now_t = time.monotonic()
            cur_boot_off = _boottime_offset_s()
            suspended = abs(cur_boot_off - prev_boot_off) > 1.5
            cur_pkg, cur_max_pkg = self._read_rapl_energy_uj("intel-rapl:0")
            cur_psys, cur_max_psys = self._read_rapl_energy_uj("intel-rapl:1")
            dt = now_t - prev_t

            live_w: float | None = None
            source: str | None = None
            scope: str | None = None
            psys_w: float | None = None
            if not suspended and prev_pkg is not None and cur_pkg is not None:
                live_w = self._compute_energy_delta_w(prev_pkg, cur_pkg, dt, cur_max_pkg or max_pkg)
                if live_w is not None:
                    source = "intel-rapl:0"
                    scope = "cpu"
            if not suspended and prev_psys is not None and cur_psys is not None:
                psys_w = self._compute_energy_delta_w(prev_psys, cur_psys, dt, cur_max_psys or max_psys)

            if live_w is None and not suspended:
                live_w, source, scope = self._read_fallback_supply_watts()

            # Check thermal guard every tick; re-arm EC watchdog every ~10s.
            rearm_ec = (count == 0) or ((now_t - last_wd_ping) >= 9.5)
            try:
                self.ping_watchdog(rearm_ec=rearm_ec)
                if rearm_ec:
                    last_wd_ping = now_t
                    wd_ok = True
                moved = self.follow_fan_curve()
                if moved:
                    print(moved, flush=True)
            except ControlError:
                wd_ok = False

            # Always publish sampler heartbeat; never expose raw energy_uj world-readable.
            payload: dict[str, Any] = {
                "live_w": live_w,
                "source": source,
                "scope": scope,
                "monotonic_s": round(now_t, 3),
                "boot_id": boot_id,
                "watchdog_managed": wd_ok,
            }
            if psys_w is not None:
                payload["psys_w"] = psys_w
            write_json_atomic(self.live_power_path, payload)

            prev_pkg, max_pkg = cur_pkg, cur_max_pkg
            prev_psys, max_psys = cur_psys, cur_max_psys
            prev_t = now_t
            prev_boot_off = cur_boot_off
            count += 1
            if iterations > 0 and count >= iterations:
                break

    def _iter_hwmon_dirs(self) -> list[Path]:
        base = self.root / "sys/class/hwmon"
        if not base.exists():
            return []
        return sorted(p for p in base.iterdir() if p.is_dir())

    def _read_temperatures(self) -> tuple[float | None, float | None]:
        cpu_temp: float | None = None
        fallback_cpu_temp: float | None = None
        gpu_temp: float | None = None

        for hwmon in self._iter_hwmon_dirs():
            name = read_text(hwmon / "name") or ""
            if name in ("coretemp", "k10temp", "zenpower"):
                for input_file in sorted(hwmon.glob("temp*_input")):
                    val = read_int(input_file)
                    if val is None or val <= 0:
                        continue
                    label_file = hwmon / input_file.name.replace("_input", "_label")
                    label = (read_text(label_file) or "").lower()
                    celsius = round(val / 1000.0, 1)
                    if "package" in label or "tctl" in label or "tdie" in label:
                        cpu_temp = celsius
                        break
                    if fallback_cpu_temp is None:
                        fallback_cpu_temp = celsius
            elif name == "thinkpad":
                for input_file in sorted(hwmon.glob("temp*_input")):
                    val = read_int(input_file)
                    if val is None or val <= 0:
                        continue
                    label_file = hwmon / input_file.name.replace("_input", "_label")
                    label = (read_text(label_file) or "").lower()
                    celsius = round(val / 1000.0, 1)
                    if label == "cpu" and fallback_cpu_temp is None:
                        fallback_cpu_temp = celsius
                    elif label == "gpu" and gpu_temp is None:
                        gpu_temp = celsius
            elif name == "acpitz" and fallback_cpu_temp is None:
                val = read_int(hwmon / "temp1_input")
                if val is not None and val > 0:
                    fallback_cpu_temp = round(val / 1000.0, 1)

        return (cpu_temp if cpu_temp is not None else fallback_cpu_temp), gpu_temp

    def _max_temp_c(self, fan_info: dict[str, Any]) -> float | None:
        temps = [t for t in (fan_info.get("temp_c"), fan_info.get("gpu_temp_c")) if isinstance(t, (int, float))]
        return max(temps) if temps else None

    def _find_hwmon_by_name(self, target: str) -> Path | None:
        for hwmon in self._iter_hwmon_dirs():
            if read_text(hwmon / "name") == target:
                return hwmon
        return None

    def _find_generic_pwm_hwmon(self) -> Path | None:
        for hwmon in self._iter_hwmon_dirs():
            name = read_text(hwmon / "name") or ""
            if name in ("thinkpad", "amdgpu", "nouveau", "i915", "xe"):
                continue
            if (hwmon / "pwm1").exists():
                return hwmon
        return None

    def _parse_thinkpad_fan(self, proc_fan: Path) -> dict[str, Any]:
        raw = read_text(proc_fan) or ""
        status_val: str | None = None
        rpm: int | None = None
        level: str | None = None
        for line in raw.splitlines():
            match = re.match(r"^\s*([a-zA-Z0-9_-]+):\s*(.+?)\s*$", line)
            if not match:
                continue
            key, val = match.group(1).lower(), match.group(2).strip()
            if key == "status":
                status_val = val
            elif key == "speed":
                try:
                    rpm = int(val)
                except ValueError:
                    rpm = None
            elif key == "level":
                level = val
        return {"status": status_val, "rpm": rpm, "level": level}

    def _thinkpad_fan_rpm(self) -> tuple[dict[str, int], bool]:
        """RPM at each EC level, and whether it was measured on this model or is an estimate."""
        model = read_text(self.root / "sys/class/dmi/id/product_version") or ""
        measured = THINKPAD_FAN_RPM.get(model)
        return dict(zip(THINKPAD_LEVELS, measured or THINKPAD_FAN_RPM_ESTIMATE)), measured is not None

    def _thinkpad_fan_stops(self) -> list[dict[str, Any]]:
        """The speeds the fan can hold, slowest first. percent is the share of full speed.
        Levels that share a speed are one stop, reached through the highest of them."""
        rpm_by_level, measured = self._thinkpad_fan_rpm()
        level_by_rpm = {rpm: level for level, rpm in rpm_by_level.items()}
        full_rpm = rpm_by_level["full-speed"]
        return [
            {"level": level, "percent": round(100 * rpm / full_rpm), "rpm": rpm if measured else None}
            for rpm, level in sorted(level_by_rpm.items())
        ]

    def get_fan_info(self) -> dict[str, Any]:
        cpu_temp, gpu_temp = self._read_temperatures()
        proc_fan = self.root / "proc/acpi/ibm/fan"
        if proc_fan.exists():
            parsed = self._parse_thinkpad_fan(proc_fan)
            hwmon = self._find_hwmon_by_name("thinkpad")
            param = read_text(self.root / "sys/module/thinkpad_acpi/parameters/fan_control")
            fan_control_enabled = param in ("Y", "y", "1")
            pwm = read_int(hwmon / "pwm1") if hwmon else None
            pwm_enable = read_int(hwmon / "pwm1_enable") if hwmon else None
            rpm = parsed["rpm"]
            if rpm is None and hwmon:
                rpm = read_int(hwmon / "fan1_input")
            level = parsed["level"] or "unknown"
            rpm_by_level, measured = self._thinkpad_fan_rpm()
            full_rpm = rpm_by_level["full-speed"]
            stops = self._thinkpad_fan_stops()
            top = {mode: next(s for s in stops if s["level"] == curve[-1][0]) for mode, curve in FAN_CURVES.items()}
            # Use the tachometer in every mode. In Auto, pwm1 only repeats the last fixed level.
            speed = rpm if rpm is not None else rpm_by_level.get("full-speed" if level == "disengaged" else level)
            return {
                "backend": "thinkpad",
                "status": parsed["status"] or "unknown",
                "rpm": rpm,
                "level": level,
                "max_level": THINKPAD_MAX_LEVEL,
                "quiet_level": THINKPAD_QUIET_LEVEL,
                "pwm": pwm,
                "pwm_enable": pwm_enable,
                "percent": min(100, round(100 * speed / full_rpm)) if speed is not None else None,
                "max_rpm": full_rpm if measured else None,
                "stops": stops,
                "fan_control_enabled": fan_control_enabled,
                "writable": fan_control_enabled,
                "hwmon_path": str(hwmon) if hwmon else None,
                "temp_c": cpu_temp,
                "gpu_temp_c": gpu_temp,
                "watchdog_seconds": WATCHDOG_SECONDS,
                "presets": {
                    "quiet": {
                        "label": "Quiet",
                        "level": str(THINKPAD_QUIET_LEVEL),
                        "percent": round(100 * rpm_by_level[str(THINKPAD_QUIET_LEVEL)] / full_rpm),
                        "top": top["quiet"],
                    },
                    "auto": {"label": "Auto", "level": "auto", "percent": 57, "top": top["auto"]},
                    "max": {"label": "Max", "level": "full-speed", "percent": 100},
                },
            }

        hwmon = self._find_generic_pwm_hwmon()
        if hwmon is not None:
            pwm = read_int(hwmon / "pwm1")
            pwm_enable = read_int(hwmon / "pwm1_enable")
            rpm = read_int(hwmon / "fan1_input")
            pct = pwm_to_pct(pwm) if pwm is not None else 0
            level = "auto" if pwm_enable in (0, 2) else f"{pct}%"
            return {
                "backend": "hwmon",
                "status": "enabled",
                "rpm": rpm,
                "level": level,
                "max_level": 100,
                "quiet_level": HWMON_QUIET_PWM_PCT,
                "pwm": pwm,
                "pwm_enable": pwm_enable,
                "percent": pct,
                "fan_control_enabled": True,
                "writable": True,
                "hwmon_path": str(hwmon),
                "temp_c": cpu_temp,
                "gpu_temp_c": gpu_temp,
                "watchdog_seconds": 0,
                "presets": {
                    "quiet": {"label": "Quiet", "level": f"{HWMON_QUIET_PWM_PCT}%", "percent": HWMON_QUIET_PWM_PCT},
                    "auto": {"label": "Auto", "level": "auto", "percent": 50},
                    "max": {"label": "Max", "level": "100%", "percent": 100},
                },
            }

        return {
            "backend": "none",
            "status": "unavailable",
            "rpm": None,
            "level": "unavailable",
            "max_level": 100,
            "quiet_level": HWMON_QUIET_PWM_PCT,
            "pwm": None,
            "pwm_enable": None,
            "percent": 0,
            "fan_control_enabled": False,
            "writable": False,
            "hwmon_path": None,
            "temp_c": cpu_temp,
            "gpu_temp_c": gpu_temp,
            "watchdog_seconds": 0,
            "presets": {
                "quiet": {"label": "Quiet", "level": "30%", "percent": 30},
                "auto": {"label": "Auto", "level": "auto", "percent": 50},
                "max": {"label": "Max", "level": "100%", "percent": 100},
            },
        }

    def _find_rapl_package_zones(self) -> list[tuple[str, Path]]:
        base = self.root / "sys/class/powercap"
        candidates = [
            ("msr", base / "intel-rapl:0"),
            ("mmio", base / "intel-rapl-mmio:0"),
        ]
        zones: list[tuple[str, Path]] = []
        for kind, path in candidates:
            if not path.is_dir():
                continue
            name = read_text(path / "name")
            if name == "package-0" and (path / "constraint_0_power_limit_uw").exists():
                zones.append((kind, path))
        return zones

    def _read_zone_watts(self, zone: Path, filename: str) -> float | None:
        uw = read_int(zone / filename)
        if uw is None or uw <= 0:
            return None
        return round(uw / 1_000_000.0, 1)

    def _load_baseline(self) -> dict[str, Any]:
        for path in (self.var_baseline_path, self.run_baseline_path):
            data = load_json(path)
            if data:
                return data
        return {}

    def _ensure_baseline(self, nominal_tdp_w: float, pl1_w: float | None, pl2_w: float | None) -> dict[str, Any]:
        existing = self._load_baseline()
        if existing:
            return existing
        baseline = {
            "nominal_tdp_w": nominal_tdp_w,
            "pl1_w": pl1_w if pl1_w is not None else nominal_tdp_w,
            "pl2_w": pl2_w if pl2_w is not None else round(nominal_tdp_w * 1.8),
        }
        write_json_atomic(self.var_baseline_path, baseline)
        write_json_atomic(self.run_baseline_path, baseline)
        return baseline

    def _compute_power_profile_spec(
        self,
        nominal_tdp_w: float,
        observed_pl1_w: float | None,
        observed_pl2_w: float | None,
        baseline: dict[str, Any],
    ) -> dict[str, Any]:
        tdp = float(baseline.get("nominal_tdp_w") or nominal_tdp_w or 15.0)
        base_pl1 = float(baseline.get("pl1_w") or observed_pl1_w or tdp)
        base_pl2 = float(baseline.get("pl2_w") or observed_pl2_w or round(max(tdp, base_pl1) * 1.6))

        if 12.0 <= tdp <= 18.0:
            min_w = 5
            saver_pl1, saver_pl2 = 10, 18
            bal_pl1, bal_pl2 = 21, 30
            hard_ceiling = 35
            boost_pl1 = min(hard_ceiling, max(28, int(round(base_pl1))))
            boost_pl2 = min(65, max(51, int(round(base_pl2))))
            max_w = hard_ceiling
        else:
            min_w = max(5, int(round(tdp * 0.35)))
            saver_pl1 = max(min_w, int(round(tdp * 0.65)))
            saver_pl2 = max(saver_pl1 + 5, int(round(tdp * 1.1)))
            bal_pl1 = max(saver_pl1 + 2, int(round(tdp)))
            bal_pl2 = max(bal_pl1 + 8, int(round(tdp * 1.6)))
            # Hard ceiling derived from nominal TDP prevents across-reboot ratcheting.
            hard_ceiling = max(bal_pl1 + 10, int(round(tdp * 2.0)))
            boost_pl1 = min(hard_ceiling, max(bal_pl1 + 5, int(round(tdp * 1.5)), int(round(base_pl1))))
            boost_pl2 = min(int(round(tdp * 3.0)), max(boost_pl1 + 10, int(round(boost_pl1 * 1.4)), int(round(base_pl2))))
            max_w = hard_ceiling

        return {
            "nominal_tdp_w": round(tdp, 1),
            "min_w": min_w,
            "max_w": max_w,
            "max_pl2_w": boost_pl2,
            "presets": {
                "saver": {
                    "label": "Saver",
                    "pl1_w": saver_pl1,
                    "pl2_w": burst_limit_w(saver_pl1, saver_pl2),
                    "platform_profile": "low-power",
                },
                "balanced": {
                    "label": "Balanced",
                    "pl1_w": bal_pl1,
                    "pl2_w": burst_limit_w(bal_pl1, bal_pl2),
                    "platform_profile": "balanced",
                },
                "boost": {
                    "label": "Boost",
                    "pl1_w": boost_pl1,
                    "pl2_w": burst_limit_w(boost_pl1, boost_pl2),
                    "platform_profile": "performance",
                },
            },
        }

    def _read_platform_profile(self) -> tuple[str | None, list[str]]:
        current = read_text(self.root / "sys/firmware/acpi/platform_profile")
        choices_raw = read_text(self.root / "sys/firmware/acpi/platform_profile_choices")
        choices = choices_raw.split() if choices_raw else []
        return current, choices

    def _set_ppd_profile(self, ppd_profile: str) -> bool:
        """Switch power-profiles-daemon's active profile. Returns False if the daemon is unreachable."""
        if self.root != Path("/"):
            return False  # fake sysfs roots (tests) must never touch the host's system bus
        busctl = _find_busctl()
        if busctl is None:
            return False
        for name, obj, iface in PPD_BUS_TARGETS:
            try:
                res = subprocess.run(
                    [busctl, "--system", "set-property", name, obj, iface, "ActiveProfile", "s", ppd_profile],
                    capture_output=True, text=True, timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired):
                return False
            if res.returncode == 0:
                return True
        return False

    def _write_platform_profile(self, desired: str) -> None:
        profile_path = self.root / "sys/firmware/acpi/platform_profile"
        _, choices = self._read_platform_profile()
        if not profile_path.exists() or desired not in choices:
            return
        ppd_profile = PPD_PROFILE_FOR_PLATFORM.get(desired)
        if ppd_profile and self._set_ppd_profile(ppd_profile) and read_text(profile_path) == desired:
            return
        write_text(profile_path, f"{desired}\n")

    def get_power_info(self) -> dict[str, Any]:
        zones = self._find_rapl_package_zones()
        platform_profile, choices = self._read_platform_profile()
        epp = read_text(self.root / "sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference")
        lap_mode_val = read_int(self.root / "sys/devices/platform/thinkpad_acpi/dytc_lapmode")
        lap_mode = lap_mode_val == 1
        live_w, live_source, live_scope = self._get_live_power_watts()
        throttled_enabled, throttled_autoreload = self._parse_throttled_flags()

        if zones:
            msr_pl1: float | None = None
            mmio_pl1: float | None = None
            pl1_values: list[float] = []
            pl2_values: list[float] = []
            nominal_values: list[float] = []
            for kind, zone in zones:
                pl1 = self._read_zone_watts(zone, "constraint_0_power_limit_uw")
                pl2 = self._read_zone_watts(zone, "constraint_1_power_limit_uw")
                nominal = self._read_zone_watts(zone, "constraint_0_max_power_uw")
                if kind == "msr":
                    msr_pl1 = pl1
                elif kind == "mmio":
                    mmio_pl1 = pl1
                if pl1 is not None:
                    pl1_values.append(pl1)
                if pl2 is not None:
                    pl2_values.append(pl2)
                if nominal is not None:
                    nominal_values.append(nominal)

            effective_pl1 = min(pl1_values) if pl1_values else None
            effective_pl2 = min(pl2_values) if pl2_values else None
            nominal_tdp = nominal_values[0] if nominal_values else (effective_pl1 or 15.0)
            baseline = self._load_baseline()
            spec = self._compute_power_profile_spec(nominal_tdp, effective_pl1, effective_pl2, baseline)
            return {
                "backend": "intel-rapl",
                "zones": [kind for kind, _ in zones],
                "pl1_w": effective_pl1,
                "pl2_w": effective_pl2,
                "live_w": live_w,
                "live_source": live_source,
                "live_scope": live_scope,
                "msr_pl1_w": msr_pl1,
                "mmio_pl1_w": mmio_pl1,
                "nominal_tdp_w": spec["nominal_tdp_w"],
                "min_w": spec["min_w"],
                "max_w": spec["max_w"],
                "max_pl2_w": spec["max_pl2_w"],
                "platform_profile": platform_profile,
                "platform_profile_choices": choices,
                "energy_performance_preference": epp,
                "lap_mode": lap_mode,
                "throttled_active": throttled_enabled,
                "throttled_autoreload": throttled_autoreload,
                "throttled_section": self._active_power_section() if throttled_enabled else None,
                "writable": True,
                "presets": spec["presets"],
            }

        spec = self._compute_power_profile_spec(15.0, None, None, {})
        has_platform = platform_profile is not None and bool(choices)
        return {
            "backend": "platform-profile" if has_platform else "none",
            "zones": [],
            "pl1_w": None,
            "pl2_w": None,
            "live_w": live_w,
            "live_source": live_source,
            "live_scope": live_scope,
            "msr_pl1_w": None,
            "mmio_pl1_w": None,
            "nominal_tdp_w": None,
            "min_w": spec["min_w"],
            "max_w": spec["max_w"],
            "max_pl2_w": spec["max_pl2_w"],
            "platform_profile": platform_profile,
            "platform_profile_choices": choices,
            "energy_performance_preference": epp,
            "lap_mode": lap_mode,
            "throttled_active": throttled_enabled,
            "throttled_autoreload": throttled_autoreload,
            "throttled_section": self._active_power_section() if throttled_enabled else None,
            "writable": has_platform,
            "presets": spec["presets"],
        }

    def get_cpu_info(self) -> dict[str, Any]:
        """Current clock (mean of the active cores) and the CPU's rated maximum, in MHz.

        The kernel reports an idle core at its minimum frequency, so idle cores are left out;
        averaging them in would show a fast CPU slowing down whenever its load is light.
        """
        active: list[int] = []
        idle: list[int] = []
        rated: list[int] = []
        for policy in (self.root / "sys/devices/system/cpu/cpufreq").glob("policy*"):
            max_khz = read_int(policy / "cpuinfo_max_freq")
            if max_khz:
                rated.append(max_khz)
            cur_khz = read_int(policy / "scaling_cur_freq")
            if cur_khz:
                min_khz = read_int(policy / "cpuinfo_min_freq") or 0
                (active if cur_khz > min_khz else idle).append(cur_khz)
        clocks = active or idle
        return {
            "clock_mhz": round(sum(clocks) / len(clocks) / 1000) if clocks else None,
            "max_clock_mhz": round(max(rated) / 1000) if rated else None,
        }

    def get_status(self, message: str | None = None, warning: str | None = None) -> dict[str, Any]:
        fan = self.get_fan_info()
        state = load_json(self.state_path)
        # Reconcile visible state if hardware reverted to auto (e.g., EC watchdog timeout).
        if fan.get("backend") == "thinkpad" and fan.get("level") == "auto" and state.get("fan_mode") not in (None, "auto"):
            state = dict(state)
            state["fan_mode"] = "auto"
            state["fan_target_level"] = "auto"
        payload: dict[str, Any] = {
            "ok": True,
            "sampler_watchdog": self._sampler_watchdog_active(),
            "fan": fan,
            "cpu": self.get_cpu_info(),
            "power": self.get_power_info(),
            "state": state,
        }
        if message:
            payload["message"] = message
        if warning:
            payload["warning"] = warning
        return payload

    def _update_state_locked(self, **updates: Any) -> dict[str, Any]:
        state = load_json(self.state_path)
        state.update(updates)
        write_json_atomic(self.state_path, state)
        return state

    def _write_thinkpad_fan(self, level_cmd: str, arm_watchdog: bool) -> None:
        proc_fan = self.root / "proc/acpi/ibm/fan"
        if not proc_fan.exists():
            raise ControlError("ThinkPad fan interface (/proc/acpi/ibm/fan) is unavailable.")
        param = read_text(self.root / "sys/module/thinkpad_acpi/parameters/fan_control")
        if param not in ("Y", "y", "1"):
            raise ControlError(
                "ThinkPad fan control is disabled (thinkpad_acpi fan_control=N). "
                "Enable it via 'fan-power-ctl enable-thinkpad-fan' and reboot if needed."
            )
        if arm_watchdog:
            # Arm watchdog BEFORE setting a fixed level so failure never leaves fan unguarded.
            write_text(proc_fan, f"watchdog {WATCHDOG_SECONDS}\n")
            try:
                write_text(proc_fan, f"level {level_cmd}\n")
            except ControlError:
                try:
                    write_text(proc_fan, "level auto\n")
                    write_text(proc_fan, "watchdog 0\n")
                except ControlError:
                    pass
                raise
        else:
            write_text(proc_fan, f"level {level_cmd}\n")
            write_text(proc_fan, "watchdog 0\n")

    def _write_hwmon_fan(self, hwmon: Path, auto: bool, pct: int = 50, restore_enable: int | None = None) -> None:
        pwm_enable_path = hwmon / "pwm1_enable"
        pwm_path = hwmon / "pwm1"
        if auto:
            if pwm_enable_path.exists():
                target_enable = restore_enable if restore_enable is not None and restore_enable != 1 else 2
                write_text(pwm_enable_path, f"{target_enable}\n")
            else:
                write_text(pwm_path, f"{pct_to_pwm(50)}\n")
            return
        if pwm_enable_path.exists():
            write_text(pwm_enable_path, "1\n")
        write_text(pwm_path, f"{pct_to_pwm(pct)}\n")

    def set_fan_preset(self, preset: str) -> dict[str, Any]:
        if preset not in FAN_PRESETS:
            raise ControlError(f"Unsupported fan preset {preset!r}. Expected one of: {', '.join(FAN_PRESETS)}.")
        with self._exclusive_lock():
            info = self.get_fan_info()
            state = load_json(self.state_path)
            backend = info["backend"]
            extra_state: dict[str, Any] = {}
            if backend == "thinkpad":
                if preset == "auto":
                    self._write_thinkpad_fan("auto", arm_watchdog=False)
                    level_str = "auto"
                    pct = info["presets"]["auto"]["percent"]
                elif preset == "quiet":
                    level_str = str(THINKPAD_QUIET_LEVEL)
                    self._write_thinkpad_fan(level_str, arm_watchdog=True)
                    pct = info["presets"]["quiet"]["percent"]
                else:
                    level_str = "full-speed"
                    self._write_thinkpad_fan(level_str, arm_watchdog=True)
                    pct = 100
            elif backend == "hwmon":
                hwmon = Path(info["hwmon_path"])
                if "orig_pwm_enable" not in state and info.get("pwm_enable") is not None:
                    extra_state["orig_pwm_enable"] = info["pwm_enable"]
                if preset == "auto":
                    self._write_hwmon_fan(hwmon, auto=True, restore_enable=state.get("orig_pwm_enable"))
                    level_str = "auto"
                    pct = 50
                elif preset == "quiet":
                    self._write_hwmon_fan(hwmon, auto=False, pct=HWMON_QUIET_PWM_PCT)
                    level_str = f"{HWMON_QUIET_PWM_PCT}%"
                    pct = HWMON_QUIET_PWM_PCT
                else:
                    self._write_hwmon_fan(hwmon, auto=False, pct=100)
                    level_str = "100%"
                    pct = 100
            else:
                raise ControlError("No controllable fan interface was detected on this system.")

            self._update_state_locked(
                fan_mode=preset,
                fan_target_level=level_str,
                fan_target_pct=pct,
                temp_window=[],
                thermal_override=False,
                **extra_state,
            )
            return self.get_status()

    def set_fan_manual(self, pct: int) -> dict[str, Any]:
        if not isinstance(pct, int) or pct < 0 or pct > 100:
            raise ControlError("Manual fan speed must be an integer between 0 and 100.")
        with self._exclusive_lock():
            info = self.get_fan_info()
            state = load_json(self.state_path)
            backend = info["backend"]
            max_temp = self._max_temp_c(info)
            extra_state: dict[str, Any] = {}

            if backend == "thinkpad":
                stop = min(info["stops"], key=lambda s: abs(s["percent"] - pct))
                level_str = stop["level"]
                if level_str == "0" and (max_temp is None or max_temp >= FAN_OFF_MAX_TEMP_C):
                    temp_msg = f"CPU/GPU is {max_temp:.0f}°C" if max_temp is not None else "temperature sensor unavailable"
                    raise ControlError(
                        f"Fan Off (Level 0) is blocked when {temp_msg} (>= {int(FAN_OFF_MAX_TEMP_C)}°C safety limit)."
                    )
                snapped_pct = stop["percent"]
                self._write_thinkpad_fan(level_str, arm_watchdog=True)
            elif backend == "hwmon":
                if pct < HWMON_MIN_WARM_PCT and (max_temp is None or max_temp >= FAN_OFF_MAX_TEMP_C):
                    raise ControlError(
                        f"Fan speed below {HWMON_MIN_WARM_PCT}% is blocked at >= {int(FAN_OFF_MAX_TEMP_C)}°C for safety."
                    )
                hwmon = Path(info["hwmon_path"])
                if "orig_pwm_enable" not in state and info.get("pwm_enable") is not None:
                    extra_state["orig_pwm_enable"] = info["pwm_enable"]
                snapped_pct = pct
                level_str = f"{pct}%"
                self._write_hwmon_fan(hwmon, auto=False, pct=pct)
            else:
                raise ControlError("No controllable fan interface was detected on this system.")

            self._update_state_locked(
                fan_mode="manual",
                fan_manual_pct=snapped_pct,
                fan_target_level=level_str,
                fan_target_pct=snapped_pct,
                temp_window=[],
                thermal_override=False,
                **extra_state,
            )
            return self.get_status()

    def ping_watchdog(self, *, rearm_ec: bool = True) -> dict[str, Any]:
        with self._exclusive_lock():
            info = self.get_fan_info()
            state = load_json(self.state_path)
            fan_mode = state.get("fan_mode", "auto")
            backend = info["backend"]
            if backend == "none" or (backend == "thinkpad" and not info["fan_control_enabled"]):
                return self.get_status()

            # Reconcile state if EC watchdog already returned ThinkPad fan to auto.
            if backend == "thinkpad" and info["level"] == "auto" and fan_mode in ("quiet", "max", "manual"):
                write_text(self.root / "proc/acpi/ibm/fan", "watchdog 0\n")
                self._update_state_locked(
                    fan_mode="auto",
                    fan_target_level="auto",
                    temp_window=[],
                )
                return self.get_status()

            # Full speed is already the most cooling there is; Auto could only slow the fan down.
            if fan_mode in ("quiet", "manual") and state.get("fan_target_level") != "full-speed":
                max_temp = self._max_temp_c(info)
                low_fan = (
                    (backend == "thinkpad" and str(state.get("fan_target_level")) in ("0", "1"))
                    or (backend == "hwmon" and int(state.get("fan_target_pct", 50)) < 20)
                )
                threshold = THERMAL_OVERRIDE_LOW_FAN_TEMP_C if low_fan else THERMAL_OVERRIDE_TEMP_C

                # Missing temperature sensor while in reduced/manual fan mode -> fail safe to Auto.
                if max_temp is None:
                    if backend == "thinkpad":
                        self._write_thinkpad_fan("auto", arm_watchdog=False)
                    elif backend == "hwmon":
                        self._write_hwmon_fan(Path(info["hwmon_path"]), auto=True, restore_enable=state.get("orig_pwm_enable"))
                    self._update_state_locked(
                        fan_mode="auto",
                        fan_target_level="auto",
                        temp_window=[],
                        thermal_override=True,
                        thermal_override_temp_c=None,
                    )
                    return self.get_status(message="Temperature sensor unreadable; fan restored to Auto for safety.")

                window = list(state.get("temp_window") or [])
                window.append(max_temp >= threshold)
                window = window[-THERMAL_WINDOW_SIZE:]
                if sum(1 for hit in window if hit) >= THERMAL_WINDOW_HITS:
                    if backend == "thinkpad":
                        self._write_thinkpad_fan("auto", arm_watchdog=False)
                    elif backend == "hwmon":
                        self._write_hwmon_fan(Path(info["hwmon_path"]), auto=True, restore_enable=state.get("orig_pwm_enable"))
                    self._update_state_locked(
                        fan_mode="auto",
                        fan_target_level="auto",
                        temp_window=[],
                        thermal_override=True,
                        thermal_override_temp_c=max_temp,
                    )
                    return self.get_status(
                        message=f"Thermal guard tripped at {max_temp:.0f}°C; fan restored to Auto."
                    )
                if window != state.get("temp_window"):
                    self._update_state_locked(temp_window=window)

            # Auto needs the watchdog too while its curve holds the fan at full speed.
            fixed_level = fan_mode in ("quiet", "max", "manual") or state.get("fan_target_level") == "full-speed"
            if rearm_ec and backend == "thinkpad" and info["level"] != "auto" and fixed_level:
                write_text(self.root / "proc/acpi/ibm/fan", f"watchdog {WATCHDOG_SECONDS}\n")

            return self.get_status()

    def follow_fan_curve(self) -> str | None:
        """Move Quiet or Auto along its FAN_CURVES entry. Returns a note when the level changed.
        Only the sampler calls this; without it, both hold the first level of their curve."""
        with self._exclusive_lock():
            info = self.get_fan_info()
            temp = self._max_temp_c(info)
            if temp is None:
                self._fan_curve_temps.clear()
            else:
                self._fan_curve_temps.append(temp)
            mode = load_json(self.state_path).get("fan_mode", "auto")
            curve = FAN_CURVES.get(mode)
            if info["backend"] != "thinkpad" or not info["fan_control_enabled"] or curve is None:
                return None
            levels = [level for level, _up, _down in curve]
            current = "full-speed" if info["level"] == "disengaged" else info["level"]
            if current not in levels:
                return None  # set by another tool
            step = levels.index(current)
            if temp is None:
                step = 0
                avg = None
            elif len(self._fan_curve_temps) < FAN_CURVE_SAMPLES:
                return None
            else:
                avg = sum(self._fan_curve_temps) / len(self._fan_curve_temps)
                while step + 1 < len(curve) and avg >= curve[step + 1][1]:
                    step += 1
                while step > 0 and avg < curve[step][2]:
                    step -= 1
            level = levels[step]
            if level == current:
                return None
            self._write_thinkpad_fan(level, arm_watchdog=level != "auto")
            self._update_state_locked(fan_target_level=level)
            return f"fan {mode}: {current} -> {level} ({'no temperature' if avg is None else f'{avg:.0f} °C average'})"

    def _apply_rapl_limits(self, pl1_w: int, pl2_w: int) -> str | None:
        zones = self._find_rapl_package_zones()
        if not zones:
            raise ControlError("Intel RAPL package control interface is unavailable.")
        pl1_uw = f"{int(pl1_w) * 1_000_000}\n"
        pl2_uw = f"{int(pl2_w) * 1_000_000}\n"
        applied = 0
        errors: list[str] = []
        for kind, zone in zones:
            try:
                enabled_path = zone / "enabled"
                if enabled_path.exists() and read_text(enabled_path) != "1":
                    write_text(enabled_path, "1\n")
                cur_pl1 = self._read_zone_watts(zone, "constraint_0_power_limit_uw") or 0.0
                pl2_path = zone / "constraint_1_power_limit_uw"
                if pl1_w > cur_pl1 and pl2_path.exists():
                    # Raise PL2 before PL1 so PL1 never transiently exceeds PL2.
                    try:
                        write_text(pl2_path, pl2_uw)
                    except ControlError:
                        pass
                    write_text(zone / "constraint_0_power_limit_uw", pl1_uw)
                else:
                    write_text(zone / "constraint_0_power_limit_uw", pl1_uw)
                    if pl2_path.exists():
                        try:
                            write_text(pl2_path, pl2_uw)
                        except ControlError:
                            pass
                applied += 1
            except ControlError as exc:
                errors.append(f"{kind}: {exc}")

        if applied == 0:
            raise ControlError("; ".join(errors) if errors else "Unable to update Intel RAPL power limit.")

        # Verify effective read-back across all detected zones.
        readbacks = [
            self._read_zone_watts(zone, "constraint_0_power_limit_uw")
            for _kind, zone in zones
        ]
        valid = [v for v in readbacks if v is not None]
        if errors:
            return f"Partial RAPL write ({'; '.join(errors)})."
        if valid and abs(min(valid) - float(pl1_w)) >= 1.5:
            return f"Firmware clamped effective PL1 to {min(valid):.0f} W (requested {pl1_w} W)."
        return None

    def set_power_preset(self, preset: str) -> dict[str, Any]:
        if preset not in POWER_PRESETS:
            raise ControlError(f"Unsupported power preset {preset!r}. Expected one of: {', '.join(POWER_PRESETS)}.")
        with self._exclusive_lock():
            warnings = self._apply_power_preset_locked(preset)
            return self.get_status(warning=" ".join(warnings) if warnings else None)

    def _apply_power_preset_locked(self, preset: str) -> list[str]:
        info = self.get_power_info()
        backend = info["backend"]
        preset_cfg = info["presets"][preset]
        warnings: list[str] = []

        if backend == "intel-rapl":
            self._ensure_baseline(info["nominal_tdp_w"] or 15.0, info["pl1_w"], info["pl2_w"])
            _, t_warn = self._sync_throttled_conf(preset_cfg["pl1_w"], preset_cfg["pl2_w"])
            if t_warn:
                warnings.append(t_warn)
            self._write_platform_profile(preset_cfg["platform_profile"])
            r_warn = self._apply_rapl_limits(preset_cfg["pl1_w"], preset_cfg["pl2_w"])
            if r_warn:
                warnings.append(r_warn)
        elif backend == "platform-profile":
            self._write_platform_profile(preset_cfg["platform_profile"])
        else:
            raise ControlError("No controllable CPU power limit interface was detected on this system.")

        self._update_state_locked(
            power_mode=preset,
            power_target_pl1_w=preset_cfg["pl1_w"],
            power_target_pl2_w=preset_cfg["pl2_w"],
            platform_profile_seen=self._read_platform_profile()[0],
        )
        return warnings

    def follow_platform_profile(self) -> str | None:
        """Switch to the preset matching a platform_profile change made outside ThinkFan: GNOME's
        power mode, GNOME's automatic low-battery Power Saver, or a firmware hotkey.
        Returns the preset applied, or None when nothing changed."""
        with self._exclusive_lock():
            current, _ = self._read_platform_profile()
            if current is None:
                return None
            state = load_json(self.state_path)
            seen = state.get("platform_profile_seen")
            if current == seen:
                return None
            preset = PRESET_FOR_PLATFORM.get(current)
            # First look (after boot or upgrade), an unmapped profile, or already on the matching
            # preset: record the profile and leave the limits alone.
            if seen is None or preset is None or preset == state.get("power_mode"):
                self._update_state_locked(platform_profile_seen=current)
                return None
            try:
                self._apply_power_preset_locked(preset)
            except ControlError:
                self._update_state_locked(platform_profile_seen=current)  # don't retry every tick
                raise
            return preset

    def follow_power_profile_loop(self, interval_s: float = 2.0, *, iterations: int = 0) -> None:
        if not math.isfinite(interval_s) or interval_s < 0.5 or interval_s > 10.0:
            raise ControlError("Follow interval must be a finite number between 0.5 and 10 seconds.")
        stop = False

        def _handle_stop(_signum: int, _frame: Any) -> None:
            nonlocal stop
            stop = True

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)
        count = 0
        while not stop:
            try:
                before = load_json(self.state_path).get("platform_profile_seen")
                preset = self.follow_platform_profile()
                if preset:
                    print(f"power mode {before} -> {self._read_platform_profile()[0]}: applied {preset} preset", flush=True)
            except (ControlError, OSError) as exc:
                print(f"follow-power-profile: {exc}", file=sys.stderr, flush=True)
            count += 1
            if iterations > 0 and count >= iterations:
                break
            deadline = time.monotonic() + interval_s
            while not stop and time.monotonic() < deadline:
                time.sleep(min(0.2, max(0.01, deadline - time.monotonic())))

    def set_power_manual(self, watts: int) -> dict[str, Any]:
        with self._exclusive_lock():
            info = self.get_power_info()
            if info["backend"] != "intel-rapl":
                raise ControlError("Manual watt power limit requires Intel RAPL (/sys/class/powercap/intel-rapl:0).")
            min_w = int(info["min_w"])
            max_w = int(info["max_w"])
            if not isinstance(watts, int) or watts < min_w or watts > max_w:
                raise ControlError(f"Manual power limit must be an integer between {min_w} W and {max_w} W.")

            self._ensure_baseline(info["nominal_tdp_w"] or 15.0, info["pl1_w"], info["pl2_w"])
            nominal_tdp = float(info["nominal_tdp_w"] or 15.0)
            if watts > nominal_tdp:
                desired_profile = "performance"
            elif watts <= info["presets"]["saver"]["pl1_w"]:
                desired_profile = "low-power"
            else:
                desired_profile = "balanced"

            max_pl2_w = max(watts + 5, int(info["max_pl2_w"]))
            pl2_w = burst_limit_w(watts, max(watts + 5, min(max_pl2_w, int(round(watts * 1.6)))))
            warnings: list[str] = []
            _, t_warn = self._sync_throttled_conf(watts, pl2_w)
            if t_warn:
                warnings.append(t_warn)
            self._write_platform_profile(desired_profile)
            r_warn = self._apply_rapl_limits(watts, pl2_w)
            if r_warn:
                warnings.append(r_warn)

            self._update_state_locked(
                power_mode="manual",
                power_manual_w=watts,
                power_target_pl1_w=watts,
                power_target_pl2_w=pl2_w,
                platform_profile_seen=self._read_platform_profile()[0],
            )
            return self.get_status(warning=" ".join(warnings) if warnings else None)

    def enable_thinkpad_fan(self) -> dict[str, Any]:
        proc_fan = self.root / "proc/acpi/ibm/fan"
        if not proc_fan.exists():
            raise ControlError("This system does not expose /proc/acpi/ibm/fan.")
        conf_path = self.root / MODPROBE_REL_PATH
        try:
            conf_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            conf_path.write_text("options thinkpad_acpi fan_control=1\n", encoding="utf-8")
            os.chmod(conf_path, 0o644)
        except OSError as exc:
            raise ControlError(f"Failed writing {conf_path}: {exc.strerror or exc}") from exc

        if self.root != Path("/"):
            return self.get_status(message=f"Wrote {conf_path}.")

        param = read_text(self.root / "sys/module/thinkpad_acpi/parameters/fan_control")
        if param in ("Y", "y", "1"):
            return self.get_status(message="ThinkPad fan control is already enabled.")

        if not Path(f"/lib/modules/{os.uname().release}").is_dir():
            return self.get_status(
                message="Saved /etc/modprobe.d/thinkpad-fan-control.conf. Reboot required to activate fan control (running kernel modules updated on disk)."
            )

        modprobe = _find_modprobe()
        unload = subprocess.run([modprobe, "-r", "thinkpad_acpi"], capture_output=True, text=True)
        if unload.returncode == 0:
            reload_res = subprocess.run([modprobe, "thinkpad_acpi", "fan_control=1"], capture_output=True, text=True)
            if reload_res.returncode == 0:
                return self.get_status(message="ThinkPad fan control enabled.")
            # Restore default module if fan_control=1 reload failed.
            subprocess.run([modprobe, "thinkpad_acpi"], capture_output=True, text=True)
            raise ControlError(f"Reloading thinkpad_acpi failed: {reload_res.stderr.strip()}")

        return self.get_status(
            message="Saved /etc/modprobe.d/thinkpad-fan-control.conf. Reboot to activate fan control (module is currently in use)."
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fan-power-ctl", description="Control fan speed and CPU power limits.")
    parser.add_argument("--sys-root", default=None, help=argparse.SUPPRESS)

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Print hardware status JSON.")
    sub.add_parser("ping-watchdog", help="Refresh ThinkPad EC fan watchdog and apply thermal failsafe.")
    sub.add_parser("enable-thinkpad-fan", help="Persist thinkpad_acpi fan_control=1 and attempt module reload.")
    sampler = sub.add_parser("sample-power", help="Continuously sample live CPU package wattage.")
    sampler.add_argument("--interval", type=float, default=2.0, help="Sampling interval in seconds (0.5-10).")
    sampler.add_argument("--iterations", type=int, default=0, help=argparse.SUPPRESS)
    follower = sub.add_parser("follow-power-profile", help="Apply the power preset matching GNOME's power mode.")
    follower.add_argument("--interval", type=float, default=2.0, help="Polling interval in seconds (0.5-10).")
    follower.add_argument("--iterations", type=int, default=0, help=argparse.SUPPRESS)

    fan_parser = sub.add_parser("set-fan", help="Configure fan speed.")
    fan_sub = fan_parser.add_subparsers(dest="fan_action", required=True)
    fan_preset = fan_sub.add_parser("preset")
    fan_preset.add_argument("mode", choices=FAN_PRESETS)
    fan_manual = fan_sub.add_parser("manual")
    fan_manual.add_argument("percent", type=int)
    fan_sub.add_parser("auto")

    power_parser = sub.add_parser("set-power", help="Configure CPU package power limit.")
    power_sub = power_parser.add_subparsers(dest="power_action", required=True)
    power_preset = power_sub.add_parser("preset")
    power_preset.add_argument("mode", choices=POWER_PRESETS)
    power_manual = power_sub.add_parser("manual")
    power_manual.add_argument("watts", type=int)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    root = Path("/")
    if args.sys_root is not None:
        if is_privileged_context():
            print(json.dumps({"ok": False, "error": "--sys-root is forbidden in privileged mode."}))
            return 2
        root = Path(args.sys_root)

    if args.command == "sample-power" and "PKEXEC_UID" in os.environ:
        print(json.dumps({"ok": False, "error": "sample-power cannot be run via pkexec; use fan-power-sampler.service."}))
        return 2
    if args.command == "follow-power-profile" and "PKEXEC_UID" in os.environ:
        print(json.dumps({"ok": False, "error": "follow-power-profile cannot be run via pkexec; use fan-power-follow.service."}))
        return 2

    ctl = HardwareController(root=root)
    try:
        if args.command == "status":
            result = ctl.get_status()
        elif args.command == "ping-watchdog":
            result = ctl.ping_watchdog()
        elif args.command == "enable-thinkpad-fan":
            result = ctl.enable_thinkpad_fan()
        elif args.command == "sample-power":
            ctl.sample_power_loop(interval_s=args.interval, iterations=args.iterations)
            return 0
        elif args.command == "follow-power-profile":
            ctl.follow_power_profile_loop(interval_s=args.interval, iterations=args.iterations)
            return 0
        elif args.command == "set-fan":
            if args.fan_action == "auto":
                result = ctl.set_fan_preset("auto")
            elif args.fan_action == "preset":
                result = ctl.set_fan_preset(args.mode)
            else:
                result = ctl.set_fan_manual(args.percent)
        elif args.command == "set-power":
            if args.power_action == "preset":
                result = ctl.set_power_preset(args.mode)
            else:
                result = ctl.set_power_manual(args.watts)
        else:
            raise ControlError(f"Unknown command: {args.command}")
    except ControlError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
