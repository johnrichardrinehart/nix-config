"""Tests for waybar-battery consuming battery-profiler state and sysfs fallback."""

from __future__ import annotations

import io
import json
import pathlib
import tempfile
import time
import os
import signal
import subprocess
import sys
import unittest
from contextlib import redirect_stdout

import waybar_battery as mod


def write_sysfs_device(
    root: pathlib.Path, name: str, files: dict[str, str]
) -> pathlib.Path:
    device = root / name
    device.mkdir(parents=True, exist_ok=True)
    for key, value in files.items():
        (device / key).write_text(f"{value}\n", encoding="utf-8")
    return device


class WaybarBatteryTest(unittest.TestCase):
    def test_reads_fresh_profiler_state_discharging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = pathlib.Path(tmp) / "state.json"
            now = time.time()
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "updated_at": now,
                        "status": "Discharging",
                        "effective_percent": 7.4,
                        "raw_percent": 31.0,
                        "energy_wh": 11.8,
                        "effective_full_wh": 38.0,
                        "cutoff_energy_wh": 7.6,
                        "usable_energy_wh": 2.25,
                        "usable_full_wh": 30.4,
                        "voltage_v": 12.19,
                        "power_w": 43.2,
                        "current_a": 3.54,
                        "time_to_empty_s": 188.0,
                        "time_to_full_s": None,
                        "model": {
                            "cell_count": 4,
                            "r_int_ohm": 0.63,
                            "v_cutoff_v": 12.0,
                            "confidence": "high",
                        },
                    }
                ),
                encoding="utf-8",
            )
            state = mod.read_profiler_state(state_path, now=now + 2.0)
            assert state is not None
            payload = mod.format_waybar_payload(state)
            self.assertEqual(payload["percentage"], 7)
            self.assertEqual(payload["text"], f"7% {mod.LEVEL_ICONS[0]}")
            self.assertEqual(payload["class"], ["critical"])
            self.assertIn(
                "Usable: 7% (2.2 / 30.4 Wh above 7.6 Wh cutoff)", payload["tooltip"]
            )
            self.assertIn("Raw: 31% (11.8 / 38.0 Wh)", payload["tooltip"])
            self.assertIn("Discharging: 43.2 W (3.54 A)", payload["tooltip"])
            self.assertIn("Time to 0%: 3m", payload["tooltip"])
            self.assertIn("Profile: 4S | R_int 0.63", payload["tooltip"])

    def test_reads_fresh_profiler_state_charging_cc_cv_eta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = pathlib.Path(tmp) / "state.json"
            now = time.time()
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "updated_at": now,
                        "status": "Charging",
                        "effective_percent": 52.0,
                        "raw_percent": 67.0,
                        "energy_wh": 18.0,
                        "effective_full_wh": 26.9,
                        "cutoff_energy_wh": 4.8,
                        "usable_energy_wh": 11.5,
                        "usable_full_wh": 22.1,
                        "voltage_v": 17.32,
                        "power_w": 16.9,
                        "current_a": 0.98,
                        "time_to_empty_s": None,
                        "time_to_full_s": 3900.0,
                        "model": {
                            "cell_count": 4,
                            "r_int_ohm": 0.63,
                            "v_cutoff_v": 12.0,
                            "confidence": "high",
                        },
                    }
                ),
                encoding="utf-8",
            )
            state = mod.read_profiler_state(state_path, now=now + 1.0)
            assert state is not None
            payload = mod.format_waybar_payload(state)
            self.assertEqual(payload["percentage"], 52)
            self.assertEqual(payload["text"], f"52% {mod.CHARGING_ICON}")
            self.assertEqual(payload["class"], ["charging"])
            self.assertIn("Charging: 16.9 W (0.98 A)", payload["tooltip"])
            self.assertIn("Time to 100%: 1h 05m", payload["tooltip"])

    def test_plugged_in_discharging_uses_struck_charging_symbol_and_classes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = pathlib.Path(tmp) / "state.json"
            now = time.time()
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "updated_at": now,
                        "status": "Discharging",
                        "mains_online": True,
                        "effective_percent": 41.0,
                        "raw_percent": 44.0,
                        "energy_wh": 16.1,
                        "effective_full_wh": 36.5,
                        "cutoff_energy_wh": 1.8,
                        "usable_energy_wh": 14.3,
                        "usable_full_wh": 34.7,
                        "voltage_v": 15.18,
                        "power_w": 3.8,
                        "current_a": 0.25,
                        "time_to_empty_s": 14160.0,
                        "time_to_full_s": None,
                    }
                ),
                encoding="utf-8",
            )
            state = mod.read_profiler_state(state_path, now=now + 1.0)
            assert state is not None
            self.assertTrue(state.mains_online)
            payload = mod.format_waybar_payload(state)
            self.assertEqual(payload["text"], f"41% {mod.CHARGING_STRUCK_ICON}")
            self.assertEqual(payload["class"], ["plugged-discharging"])
            self.assertIn("Plugged in, discharging: 3.8 W (0.25 A)", payload["tooltip"])
            self.assertIn("Time to 0%: 3h 56m", payload["tooltip"])

            # Low-battery thresholds still apply when draining on AC.
            low_state = mod.DisplayBatteryState(
                status="Discharging",
                effective_percent=12,
                raw_percent=15,
                usable_wh=4.0,
                usable_full_wh=34.0,
                cutoff_wh=2.0,
                energy_wh=6.0,
                full_wh=36.0,
                voltage_v=14.2,
                power_w=10.0,
                current_a=0.70,
                time_to_empty_s=1440.0,
                time_to_full_s=None,
                mains_online=True,
            )
            low_payload = mod.format_waybar_payload(low_state)
            self.assertEqual(low_payload["text"], f"12% {mod.CHARGING_STRUCK_ICON}")
            self.assertEqual(low_payload["class"], ["plugged-discharging", "critical"])

    def test_plugged_in_not_charging_uses_struck_charging_symbol_and_plugged_class(
        self,
    ) -> None:
        state = mod.DisplayBatteryState(
            status="Not charging",
            effective_percent=80,
            raw_percent=80,
            usable_wh=28.0,
            usable_full_wh=35.0,
            cutoff_wh=1.5,
            energy_wh=29.5,
            full_wh=36.5,
            voltage_v=16.4,
            power_w=0.0,
            current_a=0.0,
            time_to_empty_s=None,
            time_to_full_s=None,
            mains_online=True,
        )
        payload = mod.format_waybar_payload(state)
        self.assertEqual(payload["text"], f"80% {mod.CHARGING_STRUCK_ICON}")
        self.assertEqual(payload["class"], ["plugged"])
        self.assertIn("Plugged in, not charging: 0.0 W (0.00 A)", payload["tooltip"])

    def test_sysfs_fallback_detects_mains_online_while_discharging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ps_root = pathlib.Path(tmp) / "ps"
            write_sysfs_device(ps_root, "ACAD", {"type": "Mains", "online": "1"})
            bat_dir = write_sysfs_device(
                ps_root,
                "BAT1",
                {
                    "type": "Battery",
                    "present": "1",
                    "status": "Discharging",
                    "energy_full": "50000000",
                    "energy_now": "25000000",
                    "power_now": "5000000",
                    "voltage_now": "15200000",
                    "capacity": "50",
                },
            )
            state = mod.read_sysfs_fallback(bat_dir)
            assert state is not None
            self.assertTrue(state.mains_online)
            payload = mod.format_waybar_payload(state)
            self.assertEqual(payload["text"], f"50% {mod.CHARGING_STRUCK_ICON}")
            self.assertEqual(payload["class"], ["plugged-discharging"])

    def test_stale_profiler_state_falls_back_to_sysfs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_path = root / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "updated_at": 1000.0,
                        "status": "Discharging",
                        "effective_percent": 5.0,
                    }
                ),
                encoding="utf-8",
            )
            ps_root = root / "ps"
            write_sysfs_device(
                ps_root,
                "hidpp_battery_0",
                {
                    "type": "Battery",
                    "scope": "Device",
                    "present": "1",
                    "capacity": "90",
                },
            )
            write_sysfs_device(
                ps_root,
                "BAT1",
                {
                    "type": "Battery",
                    "present": "1",
                    "status": "Discharging",
                    "energy_full": "50000000",
                    "energy_now": "12500000",
                    "power_now": "15000000",
                    "voltage_now": "15000000",
                    "capacity": "25",
                },
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mod.main(
                    [
                        "--state-file",
                        str(state_path),
                        "--power-supply-root",
                        str(ps_root),
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["percentage"], 25)
            self.assertEqual(payload["class"], ["warning"])
            self.assertIn("Discharging: 15.0 W (1.00 A)", payload["tooltip"])

    def test_missing_state_and_battery_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mod.main(
                    [
                        "--state-file",
                        f"{tmp}/missing.json",
                        "--power-supply-root",
                        tmp,
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue()), {"text": "", "class": []})

    def test_tooltip_wh_rounding_stays_arithmetically_consistent(self) -> None:
        # Independent rounding would print 23.6 / 23.6 above 3.4 vs Raw 26.9
        # (23.6 + 3.4 = 27.0 != 26.9). Display values must satisfy
        # usable_full + cutoff == raw_full and usable + cutoff == raw_energy.
        state = mod.DisplayBatteryState(
            status="Discharging",
            effective_percent=100,
            raw_percent=100,
            usable_wh=23.58,
            usable_full_wh=23.58,
            cutoff_wh=3.36,
            energy_wh=26.94,
            full_wh=26.94,
            voltage_v=16.5,
            power_w=20.0,
            current_a=1.21,
            time_to_empty_s=4200.0,
            time_to_full_s=None,
            model_summary="4S | R_int 0.50 Ω | V_cut 12.0 V (high)",
        )
        payload = mod.format_waybar_payload(state)
        self.assertIn(
            "Usable: 100% (23.5 / 23.5 Wh above 3.4 Wh cutoff)",
            payload["tooltip"],
        )
        self.assertIn("Raw: 100% (26.9 / 26.9 Wh)", payload["tooltip"])

    def test_click_cycle_modes_and_local_target_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mode_file = pathlib.Path(tmp) / "mode"
            self.assertEqual(mod.read_display_mode(mode_file), "percent")
            self.assertEqual(mod.cycle_display_mode(mode_file), "time")
            self.assertEqual(mod.cycle_display_mode(mode_file), "energy_voltage")
            self.assertEqual(mod.cycle_display_mode(mode_file), "percent")

            now = 1_797_096_000.0
            expected_clock = mod.format_local_clock(2520.0, now=now)
            state = mod.DisplayBatteryState(
                status="Discharging",
                effective_percent=75,
                raw_percent=77,
                usable_wh=18.2,
                usable_full_wh=24.4,
                cutoff_wh=2.5,
                energy_wh=20.7,
                full_wh=26.9,
                voltage_v=15.18,
                power_w=25.2,
                current_a=1.66,
                time_to_empty_s=2520.0,
                time_to_full_s=None,
                model_summary="4S | R_int 0.68 Ω | V_cut 12.0 V (high)",
            )
            p_pct = mod.format_waybar_payload(state, mode="percent", now=now)
            p_time = mod.format_waybar_payload(state, mode="time", now=now)
            p_ev = mod.format_waybar_payload(state, mode="energy_voltage", now=now)

            self.assertEqual(p_pct["text"], f"75% {mod.LEVEL_ICONS[3]}")
            self.assertEqual(
                p_time["text"], f"42m ({expected_clock}) {mod.LEVEL_ICONS[3]}"
            )
            self.assertEqual(p_ev["text"], f"18.2 Wh / 15.2 V {mod.LEVEL_ICONS[3]}")
            for payload in (p_pct, p_time, p_ev):
                self.assertIn(
                    f"Time to 0%: 42m (at {expected_clock})", payload["tooltip"]
                )

            chg_clock = mod.format_local_clock(1680.0, now=now)
            chg_state = mod.DisplayBatteryState(
                status="Charging",
                effective_percent=85,
                raw_percent=87,
                usable_wh=20.7,
                usable_full_wh=24.4,
                cutoff_wh=2.5,
                energy_wh=23.2,
                full_wh=26.9,
                voltage_v=17.35,
                power_w=9.5,
                current_a=0.55,
                time_to_empty_s=None,
                time_to_full_s=1680.0,
            )
            p_chg_time = mod.format_waybar_payload(chg_state, mode="time", now=now)
            self.assertEqual(
                p_chg_time["text"], f"28m ({chg_clock}) {mod.CHARGING_ICON}"
            )
            self.assertIn(f"Time to 100%: 28m (at {chg_clock})", p_chg_time["tooltip"])

    def test_watch_mode_cycles_instantly_on_sigusr1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_path = root / "state.json"
            mode_file = root / "mode"
            pid_file = root / "waybar-battery.pid"
            now = time.time()
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "updated_at": now,
                        "status": "Discharging",
                        "effective_percent": 60.0,
                        "raw_percent": 64.0,
                        "energy_wh": 17.2,
                        "effective_full_wh": 26.9,
                        "cutoff_energy_wh": 3.5,
                        "usable_energy_wh": 13.7,
                        "usable_full_wh": 23.4,
                        "voltage_v": 14.2,
                        "power_w": 25.0,
                        "current_a": 1.76,
                        "time_to_empty_s": 1800.0,
                        "time_to_full_s": None,
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(pathlib.Path(mod.__file__)),
                    "--watch",
                    "--interval",
                    "60",
                    "--state-file",
                    str(state_path),
                    "--mode-file",
                    str(mode_file),
                    "--pid-file",
                    str(pid_file),
                ],
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                first = json.loads(proc.stdout.readline())
                self.assertTrue(first["text"].startswith("60% "))
                # PID file must already exist before first line is emitted.
                self.assertEqual(int(pid_file.read_text().strip()), proc.pid)

                t0 = time.monotonic()
                os.kill(proc.pid, signal.SIGUSR1)
                second = json.loads(proc.stdout.readline())
                dt_ms = (time.monotonic() - t0) * 1000.0
                self.assertTrue(second["text"].startswith("30m ("))
                self.assertLess(dt_ms, 500.0)

                os.kill(proc.pid, signal.SIGUSR1)
                third = json.loads(proc.stdout.readline())
                self.assertTrue(third["text"].startswith("13.7 Wh / 14.2 V "))

                os.kill(proc.pid, signal.SIGUSR1)
                fourth = json.loads(proc.stdout.readline())
                self.assertTrue(fourth["text"].startswith("60% "))
            finally:
                proc.terminate()
                proc.wait(timeout=5)
            self.assertFalse(pid_file.exists())


if __name__ == "__main__":
    unittest.main()
