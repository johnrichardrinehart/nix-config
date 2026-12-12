"""Tests for waybar-battery floor calibration and voltage warnings."""

from __future__ import annotations

import io
import json
import pathlib
import tempfile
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
    def test_auto_detect_skips_peripheral_batteries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            write_sysfs_device(
                root,
                "ACAD",
                {"type": "Mains", "online": "1"},
            )
            write_sysfs_device(
                root,
                "hidpp_battery_0",
                {
                    "type": "Battery",
                    "scope": "Device",
                    "present": "1",
                    "capacity": "80",
                },
            )
            bat1 = write_sysfs_device(
                root,
                "BAT1",
                {"type": "Battery", "present": "1", "capacity": "50"},
            )
            self.assertEqual(mod.find_battery_dir(root), bat1)

    def test_framie_charge_sysfs_calibration_and_critical_states(self) -> None:
        # Reproduce 2026-12-12 pre-cutoff reading: 11.41 / 38.02 Wh (raw 30%) at 11.979 V, 43.7 W.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bat = write_sysfs_device(
                root,
                "BAT1",
                {
                    "type": "Battery",
                    "present": "1",
                    "status": "Discharging",
                    "voltage_min_design": "15400000",
                    "voltage_now": "11979000",
                    "charge_full": "2468831",  # 38.02 Wh at 15.4 V
                    "charge_now": "740909",  # 11.41 Wh at 15.4 V
                    "current_now": "3648050",  # 43.7 W at 11.979 V
                    "capacity": "30",
                },
            )
            reading = mod.read_battery(bat)
            assert reading is not None
            payload = mod.format_waybar_payload(
                reading, empty_energy_wh=10.0, critical_voltage=12.5
            )
            self.assertEqual(payload["percentage"], 5)
            self.assertEqual(payload["text"], f"5% {mod.LEVEL_ICONS[0]}")
            self.assertEqual(payload["class"], ["critical"])
            self.assertIn(
                "Usable: 5% (1.4 / 28.0 Wh above 10.0 Wh floor)", payload["tooltip"]
            )
            self.assertIn("Raw: 30% (11.4 / 38.0 Wh)", payload["tooltip"])
            self.assertIn("critical <= 12.5 V", payload["tooltip"])
            self.assertIn("Discharging: 43.7 W (3.65 A)", payload["tooltip"])
            self.assertIn("Time to floor: 2m", payload["tooltip"])

    def test_below_floor_discharging_clamps_to_zero(self) -> None:
        reading = mod.BatteryReading(
            name="BAT1",
            status="Discharging",
            energy_wh=9.96,
            full_wh=39.84,
            raw_percent=25,
            voltage_v=12.80,
            power_w=40.7,
        )
        payload = mod.format_waybar_payload(
            reading, empty_energy_wh=10.0, critical_voltage=12.5
        )
        self.assertEqual(payload["percentage"], 0)
        self.assertEqual(payload["class"], ["critical"])
        self.assertIn("Time to floor: 0m (at floor)", payload["tooltip"])

    def test_below_floor_charging_shows_zero_and_charging_class(self) -> None:
        reading = mod.BatteryReading(
            name="BAT1",
            status="Charging",
            energy_wh=7.28,
            full_wh=26.92,
            raw_percent=27,
            voltage_v=17.25,
            power_w=30.0,
        )
        payload = mod.format_waybar_payload(
            reading, empty_energy_wh=10.0, critical_voltage=12.5
        )
        self.assertEqual(payload["percentage"], 0)
        self.assertEqual(payload["text"], f"0% {mod.CHARGING_ICON}")
        self.assertEqual(payload["class"], ["charging"])
        self.assertIn("to floor)", payload["tooltip"])
        self.assertIn("Charging: 30.0 W (1.74 A)", payload["tooltip"])

    def test_voltage_sag_forces_critical_even_above_percent_threshold(self) -> None:
        reading = mod.BatteryReading(
            name="BAT1",
            status="Discharging",
            energy_wh=20.0,
            full_wh=38.0,
            raw_percent=53,
            voltage_v=12.45,
            power_w=42.0,
        )
        payload = mod.format_waybar_payload(
            reading, empty_energy_wh=10.0, critical_voltage=12.5
        )
        self.assertEqual(payload["percentage"], 36)
        self.assertEqual(payload["class"], ["critical"])
        self.assertIn("critical <= 12.5 V", payload["tooltip"])

    def test_voltage_below_threshold_while_charging_is_not_critical(self) -> None:
        reading = mod.BatteryReading(
            name="BAT1",
            status="Charging",
            energy_wh=14.0,
            full_wh=38.0,
            raw_percent=37,
            voltage_v=12.40,
            power_w=25.0,
        )
        payload = mod.format_waybar_payload(
            reading, empty_energy_wh=10.0, critical_voltage=12.5
        )
        self.assertEqual(payload["class"], ["charging"])

    def test_energy_sysfs_convention_and_warning_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bat = write_sysfs_device(
                root,
                "BAT0",
                {
                    "type": "Battery",
                    "present": "1",
                    "status": "Discharging",
                    "energy_full": "50000000",
                    "energy_now": "18000000",
                    "power_now": "16000000",
                    "voltage_now": "14800000",
                    "capacity": "36",
                },
            )
            reading = mod.read_battery(bat)
            assert reading is not None
            payload = mod.format_waybar_payload(
                reading, empty_energy_wh=10.0, critical_voltage=12.5
            )
            self.assertEqual(payload["percentage"], 20)
            self.assertEqual(payload["class"], ["warning"])
            self.assertIn("Time to floor: 30m", payload["tooltip"])
            self.assertIn("Discharging: 16.0 W (1.08 A)", payload["tooltip"])

    def test_degraded_full_below_floor_does_not_divide_by_zero(self) -> None:
        reading = mod.BatteryReading(
            name="BAT1",
            status="Discharging",
            energy_wh=8.0,
            full_wh=9.0,
            raw_percent=89,
            voltage_v=13.0,
            power_w=10.0,
        )
        payload = mod.format_waybar_payload(reading, empty_energy_wh=10.0)
        self.assertEqual(payload["percentage"], 0)
        self.assertEqual(payload["class"], ["critical"])

    def test_cli_outputs_valid_json_when_missing_battery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mod.main(["--power-supply-root", tmp, "--empty-energy-wh", "10"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue()), {"text": "", "class": []})


if __name__ == "__main__":
    unittest.main()
