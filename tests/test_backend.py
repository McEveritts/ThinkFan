#!/usr/bin/env python3
"""Unit and smoke tests for backend/fan-power-ctl.py."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_DIR / "backend" / "fan-power-ctl.py"

SPEC = importlib.util.spec_from_file_location("fan_power_ctl", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_thinkpad_tree(
    root: Path,
    *,
    fan_control: str = "Y",
    temp_mc: int = 58000,
    pl1_uw: int = 28_000_000,
    nominal_uw: int = 15_000_000,
    fan_level: str = "auto",
) -> None:
    _write(root / "proc/acpi/ibm/fan", f"status:\t\tenabled\nspeed:\t\t3200\nlevel:\t\t{fan_level}\n")
    _write(root / "sys/module/thinkpad_acpi/parameters/fan_control", f"{fan_control}\n")
    _write(root / "sys/devices/platform/thinkpad_acpi/dytc_lapmode", "0\n")

    hw_tp = root / "sys/class/hwmon/hwmon1"
    _write(hw_tp / "name", "thinkpad\n")
    _write(hw_tp / "fan1_input", "3200\n")
    _write(hw_tp / "pwm1", "128\n")
    _write(hw_tp / "pwm1_enable", "2\n")
    _write(hw_tp / "temp1_label", "CPU\n")
    _write(hw_tp / "temp1_input", f"{temp_mc}\n")
    _write(hw_tp / "temp2_label", "GPU\n")
    _write(hw_tp / "temp2_input", "51000\n")

    hw_core = root / "sys/class/hwmon/hwmon2"
    _write(hw_core / "name", "coretemp\n")
    _write(hw_core / "temp1_label", "Package id 0\n")
    _write(hw_core / "temp1_input", f"{temp_mc + 2000}\n")

    for zone_name in ("intel-rapl:0", "intel-rapl-mmio:0"):
        z = root / "sys/class/powercap" / zone_name
        _write(z / "name", "package-0\n")
        _write(z / "enabled", "1\n")
        _write(z / "constraint_0_max_power_uw", f"{nominal_uw}\n")
        _write(z / "constraint_0_power_limit_uw", f"{pl1_uw}\n")
        _write(z / "constraint_1_power_limit_uw", "51000000\n")

    _write(root / "sys/firmware/acpi/platform_profile", "performance\n")
    _write(root / "sys/firmware/acpi/platform_profile_choices", "low-power balanced performance\n")


def _build_hwmon_tree(root: Path, *, temp_mc: int = 55500, pwm_enable: int = 5) -> None:
    # GPU hwmon should be skipped in favor of motherboard/fan controller.
    hw_gpu = root / "sys/class/hwmon/hwmon0"
    _write(hw_gpu / "name", "amdgpu\n")
    _write(hw_gpu / "pwm1", "100\n")

    hw = root / "sys/class/hwmon/hwmon1"
    _write(hw / "name", "nct6775\n")
    _write(hw / "fan1_input", "1450\n")
    _write(hw / "pwm1", "128\n")
    _write(hw / "pwm1_enable", f"{pwm_enable}\n")

    hw_cpu = root / "sys/class/hwmon/hwmon2"
    _write(hw_cpu / "name", "k10temp\n")
    _write(hw_cpu / "temp1_label", "Tctl\n")
    _write(hw_cpu / "temp1_input", f"{temp_mc}\n")


class FanPowerBackendTests(unittest.TestCase):
    def test_thinkpad_status_and_locked_fan_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root, fan_control="N")
            ctl = MOD.HardwareController(root=root)
            status = ctl.get_status()
            self.assertEqual(status["fan"]["backend"], "thinkpad")
            self.assertEqual(status["fan"]["rpm"], 3200)
            self.assertEqual(status["fan"]["temp_c"], 60.0)
            self.assertEqual(status["fan"]["gpu_temp_c"], 51.0)
            self.assertFalse(status["fan"]["writable"])
            self.assertEqual(status["power"]["pl1_w"], 28.0)
            self.assertEqual(status["power"]["min_w"], 5)
            self.assertEqual(status["power"]["max_w"], 35)

            with self.assertRaises(MOD.ControlError):
                ctl.set_fan_preset("quiet")

    def test_thinkpad_watchdog_armed_before_level_and_fan_off_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root, fan_control="Y", temp_mc=50000)  # coretemp 52 C (< 65 C)
            ctl = MOD.HardwareController(root=root)
            writes: list[tuple[str, str]] = []
            orig_write = MOD.write_text

            def record_write(path: Path, value: str) -> None:
                writes.append((path.name, value))
                orig_write(path, value)

            with mock.patch.object(MOD, "write_text", side_effect=record_write):
                ctl.set_fan_preset("quiet")
                ctl.set_fan_manual(0)  # allowed when cool (52 C)
                ctl.set_fan_manual(57)
                ctl.set_fan_preset("max")
                ctl.set_fan_preset("auto")

            self.assertEqual(
                writes,
                [
                    ("fan", "watchdog 30\n"),
                    ("fan", "level 2\n"),
                    ("fan", "watchdog 30\n"),
                    ("fan", "level 0\n"),
                    ("fan", "watchdog 30\n"),
                    ("fan", "level 4\n"),
                    ("fan", "watchdog 30\n"),
                    ("fan", "level full-speed\n"),
                    ("fan", "level auto\n"),
                    ("fan", "watchdog 0\n"),
                ],
            )

            # Warm CPU (>= 65 C) must refuse manual level 0 (fan off).
            _write(root / "sys/class/hwmon/hwmon2/temp1_input", "72000\n")
            with self.assertRaises(MOD.ControlError):
                ctl.set_fan_manual(0)

    def test_thermal_override_2_of_3_oscillating_and_missing_sensor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root, fan_control="Y", temp_mc=94000, fan_level="3")  # Package 96 C
            ctl = MOD.HardwareController(root=root)
            ctl.set_fan_manual(43)
            # Keep mock proc/acpi/ibm/fan reflecting level 3 (not reverted to auto by EC).
            _write(root / "proc/acpi/ibm/fan", "status:\t\tenabled\nspeed:\t\t3200\nlevel:\t\t3\n")

            # Tick 1: 96 C (hit)
            r1 = ctl.ping_watchdog()
            self.assertEqual(r1["state"]["fan_mode"], "manual")
            # Tick 2: dips to 93 C (miss — simulates TjMax throttling oscillation)
            _write(root / "sys/class/hwmon/hwmon2/temp1_input", "93000\n")
            _write(root / "sys/class/hwmon/hwmon1/temp1_input", "91000\n")
            r2 = ctl.ping_watchdog()
            self.assertEqual(r2["state"]["fan_mode"], "manual")
            # Tick 3: 96 C (2nd hit out of 3 -> trips!)
            _write(root / "sys/class/hwmon/hwmon2/temp1_input", "96000\n")
            r3 = ctl.ping_watchdog()
            self.assertEqual(r3["state"]["fan_mode"], "auto")
            self.assertTrue(r3["state"]["thermal_override"])
            self.assertIn("restored to Auto", r3["message"])

            # Missing sensor while in quiet mode must fail safe to Auto immediately.
            ctl.set_fan_preset("quiet")
            _write(root / "proc/acpi/ibm/fan", "status:\t\tenabled\nspeed:\t\t2500\nlevel:\t\t2\n")
            for f in (root / "sys/class/hwmon").rglob("temp*_input"):
                f.unlink()
            r_missing = ctl.ping_watchdog()
            self.assertEqual(r_missing["state"]["fan_mode"], "auto")
            self.assertTrue(r_missing["state"]["thermal_override"])

    def test_ec_watchdog_timeout_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root, fan_control="Y", temp_mc=55000, fan_level="auto")
            ctl = MOD.HardwareController(root=root)
            ctl.set_fan_manual(57)
            # Simulate EC watchdog having reset hardware back to level: auto.
            _write(root / "proc/acpi/ibm/fan", "status:\t\tenabled\nspeed:\t\t3000\nlevel:\t\tauto\n")
            st = ctl.get_status()
            self.assertEqual(st["state"]["fan_mode"], "auto")
            ctl.ping_watchdog()
            persisted = json.loads((root / MOD.STATE_REL_PATH).read_text(encoding="utf-8"))
            self.assertEqual(persisted["fan_mode"], "auto")

    def test_hwmon_skips_gpu_restores_orig_pwm_enable_and_guards_thermals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_hwmon_tree(root, temp_mc=55500, pwm_enable=5)
            ctl = MOD.HardwareController(root=root)
            st = ctl.get_status()
            self.assertEqual(st["fan"]["backend"], "hwmon")
            self.assertIn("hwmon1", st["fan"]["hwmon_path"])

            ctl.set_fan_manual(80)
            self.assertEqual((root / "sys/class/hwmon/hwmon1/pwm1_enable").read_text(encoding="utf-8").strip(), "1")
            self.assertEqual((root / "sys/class/hwmon/hwmon1/pwm1").read_text(encoding="utf-8").strip(), "204")

            ctl.set_fan_preset("auto")
            # Restores original pwm1_enable (5), not hardcoded 2.
            self.assertEqual((root / "sys/class/hwmon/hwmon1/pwm1_enable").read_text(encoding="utf-8").strip(), "5")

            # Thermal guard also restores auto on hwmon backend.
            ctl.set_fan_preset("quiet")
            _write(root / "sys/class/hwmon/hwmon2/temp1_input", "96000\n")
            ctl.ping_watchdog()
            res = ctl.ping_watchdog()
            self.assertEqual(res["state"]["fan_mode"], "auto")
            self.assertEqual((root / "sys/class/hwmon/hwmon1/pwm1_enable").read_text(encoding="utf-8").strip(), "5")

    def test_power_presets_baseline_no_ratchet_and_pl2_ordering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root, pl1_uw=28_000_000, nominal_uw=15_000_000)
            ctl = MOD.HardwareController(root=root)

            ctl.set_power_preset("saver")
            self.assertTrue((root / MOD.VAR_BASELINE_REL_PATH).exists())

            # Raising power from Saver (10W) -> Boost (28W) must raise PL2 before PL1.
            order: list[str] = []
            orig_write = MOD.write_text

            def record(path: Path, value: str) -> None:
                order.append(f"{path.parent.name}/{path.name}={value.strip()}")
                orig_write(path, value)

            with mock.patch.object(MOD, "write_text", side_effect=record):
                res_boost = ctl.set_power_preset("boost")

            idx_pl2 = order.index("intel-rapl:0/constraint_1_power_limit_uw=51000000")
            idx_pl1 = order.index("intel-rapl:0/constraint_0_power_limit_uw=28000000")
            self.assertLess(idx_pl2, idx_pl1)
            self.assertEqual(res_boost["power"]["pl1_w"], 28.0)

            # Non-15W CPU: max_w must not ratchet across simulated reboots.
            root2 = Path(td) / "h_series"
            _build_thinkpad_tree(root2, pl1_uw=45_000_000, nominal_uw=28_000_000)
            ctl2 = MOD.HardwareController(root=root2)
            max1 = ctl2.get_status()["power"]["max_w"]
            ctl2.set_power_manual(max1)
            # Simulate reboot: /run wiped, /var/lib retained, firmware/throttled re-applied max1.
            (root2 / MOD.RUN_BASELINE_REL_PATH).unlink(missing_ok=True)
            max2 = ctl2.get_status()["power"]["max_w"]
            self.assertEqual(max1, max2)

    def test_power_presets_route_through_power_profiles_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root)
            ctl = MOD.HardwareController(root=root)

            # A fake sysfs root must never reach the host's system bus.
            with mock.patch.object(MOD.subprocess, "run", side_effect=AssertionError("busctl called")):
                self.assertFalse(ctl._set_ppd_profile("performance"))

            requested: list[str] = []
            to_platform = {v: k for k, v in MOD.PPD_PROFILE_FOR_PLATFORM.items()}

            def fake_daemon(profile: str) -> bool:
                requested.append(profile)  # the daemon writes platform_profile itself
                MOD.write_text(root / "sys/firmware/acpi/platform_profile", f"{to_platform[profile]}\n")
                return True

            with mock.patch.object(ctl, "_set_ppd_profile", side_effect=fake_daemon):
                for preset, ppd, platform in (("boost", "performance", "performance"),
                                              ("saver", "power-saver", "low-power"),
                                              ("balanced", "balanced", "balanced")):
                    res = ctl.set_power_preset(preset)
                    self.assertEqual(requested[-1], ppd)
                    self.assertEqual(res["power"]["platform_profile"], platform)

            # Daemon unavailable: fall back to writing platform_profile directly.
            with mock.patch.object(ctl, "_set_ppd_profile", return_value=False):
                res = ctl.set_power_preset("boost")
            self.assertEqual(res["power"]["platform_profile"], "performance")

            # On the real root, the daemon is driven over the system bus.
            host = MOD.HardwareController(root=Path("/"))
            done = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.object(MOD, "_find_busctl", return_value="/usr/bin/busctl"), \
                    mock.patch.object(MOD.subprocess, "run", return_value=done) as run:
                self.assertTrue(host._set_ppd_profile("performance"))
            self.assertEqual(run.call_args.args[0][-3:], ["ActiveProfile", "s", "performance"])

    def test_follows_gnome_power_mode_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root)
            profile = root / "sys/firmware/acpi/platform_profile"
            pl1 = root / "sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw"
            ctl = MOD.HardwareController(root=root)

            # First look (fresh boot): record the profile, leave the limits alone.
            self.assertIsNone(ctl.follow_platform_profile())
            self.assertEqual(MOD.load_json(root / MOD.STATE_REL_PATH)["platform_profile_seen"], "performance")
            self.assertEqual(pl1.read_text().strip(), "28000000")

            # GNOME switches to Power Saver -> Saver preset.
            profile.write_text("low-power\n")
            self.assertEqual(ctl.follow_platform_profile(), "saver")
            state = MOD.load_json(root / MOD.STATE_REL_PATH)
            self.assertEqual((state["power_mode"], state["platform_profile_seen"]), ("saver", "low-power"))
            self.assertEqual(pl1.read_text().strip(), "10000000")
            self.assertIsNone(ctl.follow_platform_profile())  # no change, no re-apply

            # GNOME back to Performance -> Boost preset.
            profile.write_text("performance\n")
            self.assertEqual(ctl.follow_platform_profile(), "boost")
            self.assertEqual(MOD.load_json(root / MOD.STATE_REL_PATH)["power_mode"], "boost")

            # ThinkFan's own preset and manual changes are not mistaken for GNOME changes.
            ctl.set_power_preset("balanced")
            self.assertIsNone(ctl.follow_platform_profile())
            ctl.set_power_manual(20)
            self.assertIsNone(ctl.follow_platform_profile())
            self.assertEqual(MOD.load_json(root / MOD.STATE_REL_PATH)["power_mode"], "manual")

            # A failed apply is recorded so it isn't retried every tick.
            profile.write_text("low-power\n")
            with mock.patch.object(ctl, "_apply_rapl_limits", side_effect=MOD.ControlError("rapl gone")):
                with self.assertRaises(MOD.ControlError):
                    ctl.follow_platform_profile()
            self.assertIsNone(ctl.follow_platform_profile())

            # The loop survives one tick and stops on its own.
            ctl.follow_power_profile_loop(interval_s=0.5, iterations=1)

    def test_concurrent_fan_and_power_writes_preserve_both_in_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root, fan_control="Y", temp_mc=55000)
            ctl = MOD.HardwareController(root=root)

            def run_fan() -> None:
                for pct in (29, 43, 57, 71):
                    ctl.set_fan_manual(pct)

            def run_power() -> None:
                for w in (10, 15, 20, 22):
                    ctl.set_power_manual(w)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(run_fan)
                f2 = pool.submit(run_power)
                f1.result()
                f2.result()

            state = json.loads((root / MOD.STATE_REL_PATH).read_text(encoding="utf-8"))
            self.assertEqual(state["fan_mode"], "manual")
            self.assertEqual(state["fan_manual_pct"], 71)
            self.assertEqual(state["power_mode"], "manual")
            self.assertEqual(state["power_manual_w"], 22)

    def test_throttled_conf_mains_detection_inline_comments_and_eof_newline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root, pl1_uw=28_000_000)
            # Mains named ADP1 (not AC*)
            _write(root / "sys/class/power_supply/ADP1/type", "Mains\n")
            _write(root / "sys/class/power_supply/ADP1/online", "1\n")
            conf_text = (
                "[GENERAL]\n"
                "Enabled: True\n"
                "Autoreload: True\n\n"
                "[BATTERY] # unplug\n"
                "Update_Rate_s: 30\n"
                "PL1_Tdp_W: 18\n"
                "PL2_Tdp_W: 35\n\n"
                "[AC] # docked\n"
                "Update_Rate_s: 5\n"
                "Trip_Temp_C: 95"  # intentionally no trailing newline and missing PL keys
            )
            conf_path = root / MOD.THROTTLED_CONF_REL_PATH
            _write(conf_path, conf_text)
            os.chmod(conf_path, 0o640)
            ctl = MOD.HardwareController(root=root)

            ctl.set_power_preset("saver")
            updated = conf_path.read_text(encoding="utf-8")
            self.assertEqual(stat.S_IMODE(os.stat(conf_path).st_mode), 0o640)
            self.assertIn("Trip_Temp_C: 95\nPL1_Tdp_W: 10\nPL2_Tdp_W: 18\n", updated)
            self.assertEqual((root / MOD.THROTTLED_BACKUP_REL_PATH).read_text(encoding="utf-8"), conf_text)

            # Switch to battery -> edits [BATTERY], keeps [AC] untouched.
            _write(root / "sys/class/power_supply/ADP1/online", "0\n")
            ctl.set_power_manual(14)
            updated_bat = conf_path.read_text(encoding="utf-8")
            self.assertIn("[BATTERY] # unplug\nUpdate_Rate_s: 30\nPL1_Tdp_W: 14\nPL2_Tdp_W: 22\n", updated_bat)
            self.assertIn("PL1_Tdp_W: 10\nPL2_Tdp_W: 18\n", updated_bat)

    def test_live_power_monotonic_cache_no_raw_energy_and_sample_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root)
            _write(root / "proc/sys/kernel/random/boot_id", "boot-abc\n")
            ctl = MOD.HardwareController(root=root)

            self.assertEqual(ctl._compute_energy_delta_w(95_000_000, 15_000_000, 2.0, 100_000_000), 10.0)

            _write(
                root / MOD.LIVE_POWER_REL_PATH,
                json.dumps(
                    {
                        "live_w": 18.6,
                        "source": "intel-rapl:0",
                        "scope": "cpu",
                        "monotonic_s": time.monotonic(),
                        "boot_id": "boot-abc",
                        "watchdog_managed": True,
                    }
                ),
            )
            st = ctl.get_status()
            self.assertEqual(st["power"]["live_w"], 18.6)
            self.assertEqual(st["power"]["live_scope"], "cpu")
            self.assertTrue(st["sampler_watchdog"])

            # NaN interval rejected
            with self.assertRaises(MOD.ControlError):
                ctl.sample_power_loop(interval_s=float("nan"), iterations=1)

            # Sampler loop publishes heartbeat without raw energy_uj even if RAPL energy unreadable.
            ctl.sample_power_loop(interval_s=0.5, iterations=1)
            written = json.loads((root / MOD.LIVE_POWER_REL_PATH).read_text(encoding="utf-8"))
            self.assertNotIn("energy_uj", written)
            self.assertIn("monotonic_s", written)
            self.assertIn("watchdog_managed", written)

    def test_cpu_clock_averages_active_cores_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _build_thinkpad_tree(root)
            ctl = MOD.HardwareController(root=root)
            # No cpufreq driver (e.g. in a VM): report nothing rather than fail the whole status.
            self.assertEqual(ctl.get_status()["cpu"], {"clock_mhz": None, "max_clock_mhz": None})

            def set_clocks(*khz: str) -> None:
                for i, cur in enumerate(khz):
                    policy = root / f"sys/devices/system/cpu/cpufreq/policy{i}"
                    _write(policy / "cpuinfo_min_freq", "400000\n")
                    _write(policy / "cpuinfo_max_freq", f"{4_900_000 if i == 0 else 4_700_000}\n")
                    _write(policy / "scaling_cur_freq", f"{cur}\n")

            # Idle cores sit at the minimum and an offline core has no number; neither counts.
            set_clocks("4300000", "4500000", "400000", "<unknown>")
            self.assertEqual(ctl.get_status()["cpu"], {"clock_mhz": 4400, "max_clock_mhz": 4900})

            # Every core idle: the minimum is the real clock.
            set_clocks("400000", "400000", "400000", "400000")
            self.assertEqual(ctl.get_status()["cpu"]["clock_mhz"], 400)

    def test_privileged_guards_block_sys_root_and_pkexec_sample_power(self) -> None:
        env = os.environ.copy()
        env["PKEXEC_UID"] = "1000"
        p1 = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--sys-root", "/tmp", "status"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(p1.returncode, 2)
        self.assertFalse(json.loads(p1.stdout)["ok"])

        p2 = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "sample-power"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(p2.returncode, 2)
        self.assertIn("pkexec", json.loads(p2.stdout)["error"])

        p3 = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "follow-power-profile"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(p3.returncode, 2)
        self.assertIn("pkexec", json.loads(p3.stdout)["error"])

    def test_live_unprivileged_status_json(self) -> None:
        proc = subprocess.run([sys.executable, str(SCRIPT_PATH), "status"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertIn("fan", payload)
        self.assertIn("power", payload)


if __name__ == "__main__":
    unittest.main()
