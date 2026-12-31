#!/usr/bin/env python3
"""Unit tests for unified preemptive hibernate polling, countdown alerts, and tone synthesis."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import battery_monitor
import generate_tone


class ToneSynthesisTests(unittest.TestCase):
    def test_synthesize_and_write_wav(self) -> None:
        notes = [
            {
                "frequencyHz": 210.0,
                "endFrequencyHz": 78.0,
                "durationMs": 850,
                "gapMs": 0,
                "purrHz": 26.0,
                "purrDepth": 0.42,
            },
        ]
        samples = generate_tone.synthesize_samples(notes=notes, sample_rate_hz=48000)
        self.assertEqual(len(samples), 40800)
        self.assertGreater(max(samples), 10000)
        self.assertLess(min(samples), -10000)
        self.assertEqual(samples[0], 0)
        self.assertEqual(samples[-1], 0)

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "tone.wav"
            generate_tone.write_wav(wav_path, samples, sample_rate_hz=48000)
            with wave.open(str(wav_path), "rb") as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 48000)
                self.assertEqual(wf.getnframes(), len(samples))
                raw = wf.readframes(10)
                decoded = struct.unpack("<10h", raw)
                self.assertEqual(decoded[0], 0)


class FakeAutoSuspendController(battery_monitor.AutoSuspendController):
    """Test double that intercepts external binaries and clock deterministically."""

    def __init__(
        self, config: dict, *, reading: battery_monitor.BatteryReading, now_ts: float
    ) -> None:
        super().__init__(config)
        self.fake_reading = reading
        self.fake_now = now_ts
        self.notifications: list[dict] = []
        self.dismiss_count = 0
        self.tones: list[tuple[str, float]] = []
        self.systemctl_calls: list[list[str]] = []
        self.block_inhibitor_active = False
        self.failing_verbs: set[str] = set()
        self.next_notif_id = 100

    def now(self) -> float:
        return self.fake_now

    def read_battery(
        self, battery_path: str | None = None
    ) -> battery_monitor.BatteryReading | None:
        del battery_path
        return self.fake_reading

    def current_state(self, reading: battery_monitor.BatteryReading) -> str:
        del reading
        return self.fake_reading.state

    def send_notification(
        self,
        title: str,
        message: str,
        urgency: str,
        *,
        timeout_ms: int | None = None,
        replace_id: str | None = None,
    ) -> str | None:
        notif_id = replace_id if replace_id else str(self.next_notif_id)
        if not replace_id:
            self.next_notif_id += 1
        self.notifications.append(
            {
                "id": notif_id,
                "title": title,
                "message": message,
                "urgency": urgency,
                "timeout_ms": timeout_ms,
                "replace_id": replace_id,
            }
        )
        return notif_id

    def dismiss_notifications(self) -> None:
        self.dismiss_count += 1

    def play_tone(self) -> None:
        if self.tone_enable and self.tone_volume > 0:
            self.tones.append((self.tone_sound_file, self.tone_volume))

    def play_tone_async(self):
        self.play_tone()
        return None

    def _run(self, args: list[str], *, check: bool = False, capture: bool = True):
        del check, capture
        if args[1] == "show":
            return mock.Mock(
                stdout="Result=success\nExecMainExitTimestampMonotonic=999999999999999\n"
            )
        self.systemctl_calls.append(args)
        ignore_inhibitors = "--check-inhibitors=no" in args
        verb = args[-1] if args else ""

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        res = Result()
        if (
            self.block_inhibitor_active
            and not ignore_inhibitors
            and verb in ("hibernate", "suspend-then-hibernate", "suspend")
        ):
            res.returncode = 1
            res.stderr = "Call to Hibernate failed: Operation denied due to active block inhibitor\n"
        elif verb in self.failing_verbs:
            res.returncode = 1
            res.stderr = f"Call to {verb} failed: Sleep verb not supported\n"
        return res


def _base_config(tmp: Path) -> dict:
    return {
        "stateDir": str(tmp / "state"),
        "runtimeDir": str(tmp / "run"),
        "powerStateFile": str(tmp / "run" / "power-state"),
        "sysfsDir": str(tmp / "sysfs"),
        "profileStateFile": str(tmp / "run" / "battery-profile-state.json"),
        "hibernateLevel": 10,
        "emergencyLevel": 4,
        "notificationLevels": [30, 20, 15, 10],
        "repeatSeconds": 180,
        "eventCheckIntervalSeconds": 15,
        "predictive": {
            "enable": True,
            "hibernateMinutes": 3,
            "windowSeconds": 120,
        },
        "polling": {
            "normalIntervalSeconds": 30,
            "elevatedIntervalSeconds": 5,
            "countdownIntervalSeconds": 1,
            "elevatedThresholdSeconds": 300,
            "countdownThresholdSeconds": None,
            "percentMargin": 5,
            "powerSmoothingWindowSeconds": 20,
            "minPowerSustainedSeconds": 15,
        },
        "countdown": {
            "enable": True,
            "leadSeconds": None,
            "replacePrevious": True,
            "cancelHysteresisSeconds": 30,
            "cancelConfirmSeconds": 5,
            "notifyOnCancel": True,
            "notifications": [
                {"secondsBeforeAction": 180, "urgency": "low", "timeoutMs": 15000},
                {"secondsBeforeAction": 120, "urgency": "low", "timeoutMs": 15000},
                {"secondsBeforeAction": 60, "urgency": "normal", "timeoutMs": 15000},
                {"secondsBeforeAction": 30, "urgency": "normal", "timeoutMs": 15000},
                {"secondsBeforeAction": 15, "urgency": "normal", "timeoutMs": 12000},
                {"secondsBeforeAction": 5, "urgency": "critical", "timeoutMs": 0},
            ],
        },
        "hibernateTone": {
            "enable": True,
            "volume": 0.85,
            "resolvedSoundFile": "/nix/store/fake-tone.ogg",
        },
        "bins": {
            "upower": "/bin/upower",
            "systemctl": "/bin/systemctl",
            "sendNotification": "/bin/notify",
            "dismissNotifications": "/bin/dismiss",
            "playTone": "/bin/play-tone",
        },
    }


def _reading(
    *,
    state: str = "discharging",
    percentage: float = 50.0,
    energy_wh: float = 20.0,
    energy_full_wh: float = 40.0,
    energy_rate_w: float | None = 10.0,
    voltage_v: float | None = 15.0,
    capacity_level: str = "Normal",
    mains_online: bool = False,
) -> battery_monitor.BatteryReading:
    return battery_monitor.BatteryReading(
        battery_path="/org/freedesktop/UPower/devices/battery_BAT1",
        native_path="BAT1",
        state=state,
        percentage=percentage,
        capacity_level=capacity_level,
        energy_wh=energy_wh,
        energy_full_wh=energy_full_wh,
        energy_rate_w=energy_rate_w,
        voltage_v=voltage_v,
        source="sysfs",
        mains_online=mains_online,
    )


class BatteryMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        clean_env = {
            k: v for k, v in os.environ.items() if not k.startswith("AUTO_SUSPEND_")
        }
        self._env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_adaptive_polling_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            # Comfortable battery at 10 W: 50% (20 Wh) -> normal 30s polling.
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(percentage=50, energy_wh=20.0, energy_rate_w=10.0),
                now_ts=1000,
            )
            out = ctrl.check_once()
            self.assertEqual(out.poll_interval_seconds, 30)

            # Heavy CPU spike at 45 W with 18% (7.2 Wh): (7.2 - 4.0) / 45 * 3600 = 256s <= 300s (> 195s) -> elevated 5s.
            ctrl.fake_reading = _reading(
                percentage=18, energy_wh=7.2, energy_rate_w=45.0
            )
            ctrl.fake_now = 1005
            out = ctrl.check_once()
            self.assertEqual(out.poll_interval_seconds, 5)
            self.assertFalse(out.acted)

            # Within percentMargin (14% - 10% = 4% <= 5%) at light load -> elevated 5s.
            ctrl.fake_reading = _reading(
                percentage=14, energy_wh=5.6, energy_rate_w=10.0
            )
            ctrl.fake_now = 1010
            out = ctrl.check_once()
            self.assertEqual(out.poll_interval_seconds, 5)

            # Approaching countdown window: 15.75% (6.3 Wh) at 45 W -> 184s <= 195s -> countdown 1s polling.
            ctrl.fake_reading = _reading(
                percentage=15.75, energy_wh=6.3, energy_rate_w=45.0
            )
            ctrl.fake_now = 1015
            out = ctrl.check_once()
            self.assertEqual(out.poll_interval_seconds, 1)

    def test_gradual_approach_escalating_notifications_and_tone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            # 10% of 40 Wh = 4.0 Wh; 36 W = 0.01 Wh/s -> 1.8 Wh = 180s.
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(percentage=15.5, energy_wh=6.195, energy_rate_w=36.0),
                now_ts=1000,
            )
            for dt, e in ((0, 6.195), (10, 6.095), (20, 5.995)):
                ctrl.fake_now = 1000 + dt
                ctrl.fake_reading = _reading(
                    percentage=e / 40.0 * 100.0, energy_wh=e, energy_rate_w=36.0
                )
                ctrl.check_once()
            ctrl.notifications.clear()

            # 5.795 Wh -> 179.5s to 4.00 Wh (10%) at 36 W -> Step 1 (low, 15000ms).
            ctrl.fake_now = 1040
            ctrl.fake_reading = _reading(
                percentage=14.4875, energy_wh=5.795, energy_rate_w=36.0
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(out.poll_interval_seconds, 1)
            self.assertEqual(len(ctrl.notifications), 1)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 3m"
            )
            self.assertEqual(ctrl.notifications[-1]["urgency"], "low")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 15000)
            first_id = ctrl.notifications[-1]["id"]

            # 5.195 Wh -> 119.5s to 4.00 Wh -> Step 2 (low, 15000ms, replaces previous).
            ctrl.fake_now = 1100
            ctrl.fake_reading = _reading(
                percentage=12.9875, energy_wh=5.195, energy_rate_w=36.0
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(len(ctrl.notifications), 2)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 2m"
            )
            self.assertEqual(ctrl.notifications[-1]["urgency"], "low")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 15000)
            self.assertEqual(ctrl.notifications[-1]["replace_id"], first_id)

            # 4.595 Wh -> 59.5s to 4.00 Wh -> Step 3 (normal, 15000ms).
            ctrl.fake_now = 1160
            ctrl.fake_reading = _reading(
                percentage=11.4875, energy_wh=4.595, energy_rate_w=36.0
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(len(ctrl.notifications), 3)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 1m"
            )
            self.assertEqual(ctrl.notifications[-1]["urgency"], "normal")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 15000)
            self.assertEqual(ctrl.notifications[-1]["replace_id"], first_id)

            # 4.295 Wh -> 29.5s to 4.00 Wh -> Step 4 (normal, 15000ms).
            ctrl.fake_now = 1190
            ctrl.fake_reading = _reading(
                percentage=10.7375, energy_wh=4.295, energy_rate_w=36.0
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(len(ctrl.notifications), 4)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 30s"
            )
            self.assertEqual(ctrl.notifications[-1]["urgency"], "normal")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 15000)
            self.assertEqual(ctrl.notifications[-1]["replace_id"], first_id)

            # 4.145 Wh -> 14.5s to 4.00 Wh -> Step 5 (normal, 12000ms).
            ctrl.fake_now = 1205
            ctrl.fake_reading = _reading(
                percentage=10.3625, energy_wh=4.145, energy_rate_w=36.0
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(len(ctrl.notifications), 5)
            self.assertEqual(ctrl.notifications[-1]["urgency"], "normal")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 12000)

            # 4.045 Wh -> 4.5s to 4.00 Wh -> Step 6 (critical, persistent timeout 0).
            ctrl.fake_now = 1215
            ctrl.fake_reading = _reading(
                percentage=10.1125, energy_wh=4.045, energy_rate_w=36.0
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(len(ctrl.notifications), 6)
            self.assertEqual(ctrl.notifications[-1]["urgency"], "critical")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 0)
            self.assertEqual(ctrl.tones, [])

            # 5 seconds later at 3.995 Wh (9.99% <= 10%) -> plays tone and hibernates immediately!
            ctrl.fake_now = 1220
            ctrl.fake_reading = _reading(
                percentage=9.9875, energy_wh=3.995, energy_rate_w=36.0
            )
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(ctrl.tones, [("/nix/store/fake-tone.ogg", 0.85)])
            self.assertIn(["/bin/systemctl", "hibernate"], ctrl.systemctl_calls)

    def test_sudden_load_spike_preserves_full_three_minute_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(percentage=14.0, energy_wh=5.6, energy_rate_w=10.0),
                now_ts=1500,
            )
            ctrl.check_once()
            ctrl.notifications.clear()

            # Sudden 36 W spike at 4.60 Wh (11.5%) -> projected 60s to 4.00 Wh (10%), yet warning
            # starts at full 180s (3m) and does not compress below leadSeconds.
            for dt in (0, 10, 20):
                ctrl.fake_now = 1520 + dt
                ctrl.fake_reading = _reading(
                    percentage=11.5, energy_wh=4.60, energy_rate_w=36.0
                )
                ctrl.check_once()

            self.assertEqual(len(ctrl.notifications), 1)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 3m"
            )
            self.assertEqual(ctrl.notifications[-1]["urgency"], "low")

            # Crossing below 10% (9.5%, above 4% emergency) only 60s later continues
            # the 3-minute countdown instead of hibernating early.
            ctrl.fake_now = 1600
            ctrl.fake_reading = _reading(
                percentage=9.5, energy_wh=3.80, energy_rate_w=12.0
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 2m"
            )

            # Still does not hibernate at +120s (fires 1m step).
            ctrl.fake_now = 1660
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 1m"
            )
            self.assertEqual(ctrl.notifications[-1]["urgency"], "normal")

            # Hibernates only after the full 180s warning elapses.
            ctrl.fake_now = 1715
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(ctrl.notifications[-1]["urgency"], "critical")

            ctrl.fake_now = 1720
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertIn(["/bin/systemctl", "hibernate"], ctrl.systemctl_calls)

    def test_sudden_hibernate_runs_grace_countdown_then_hibernates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(percentage=9.0, energy_wh=3.6, energy_rate_w=20.0),
                now_ts=2000,
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(out.poll_interval_seconds, 1)
            countdown_notifs = [
                n for n in ctrl.notifications if "Hibernate" in n["title"]
            ]
            self.assertEqual(len(countdown_notifs), 1)
            self.assertEqual(countdown_notifs[0]["title"], "Preemptive Hibernate in 3m")
            self.assertEqual(countdown_notifs[0]["urgency"], "low")

            ctrl.fake_now = 2060
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 2m"
            )
            self.assertEqual(ctrl.notifications[-1]["urgency"], "low")

            ctrl.fake_now = 2120
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 1m"
            )
            self.assertEqual(ctrl.notifications[-1]["urgency"], "normal")

            ctrl.fake_now = 2150
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 30s"
            )
            self.assertEqual(ctrl.notifications[-1]["urgency"], "normal")

            ctrl.fake_now = 2165
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(ctrl.notifications[-1]["urgency"], "normal")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 12000)

            ctrl.fake_now = 2175
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(ctrl.notifications[-1]["urgency"], "critical")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 0)
            self.assertEqual(ctrl.tones, [])

            ctrl.fake_now = 2180
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(ctrl.tones, [("/nix/store/fake-tone.ogg", 0.85)])
            self.assertIn(["/bin/systemctl", "hibernate"], ctrl.systemctl_calls)

    def test_emergency_floor_bypasses_countdown_and_plays_tone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(
                    percentage=3.5, energy_wh=1.4, energy_rate_w=30.0, voltage_v=12.1
                ),
                now_ts=3000,
            )
            ctrl.block_inhibitor_active = True
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(ctrl.tones, [("/nix/store/fake-tone.ogg", 0.85)])
            self.assertEqual(
                ctrl.systemctl_calls,
                [["/bin/systemctl", "--check-inhibitors=no", "hibernate"]],
            )
            self.assertTrue(
                any("Emergency Hibernate Now" in n["title"] for n in ctrl.notifications)
            )

    def test_emergency_floor_overrides_inhibitors_while_normal_respects_them(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            cfg["countdown"]["enable"] = False
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(
                    percentage=9.0, energy_wh=3.6, energy_rate_w=20.0, voltage_v=13.5
                ),
                now_ts=3500,
            )
            ctrl.block_inhibitor_active = True

            # Normal preemptive hibernate respects active block inhibitors.
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(
                ctrl.systemctl_calls,
                [
                    ["/bin/systemctl", "hibernate"],
                    ["/bin/systemctl", "suspend-then-hibernate"],
                    ["/bin/systemctl", "suspend"],
                ],
            )

            # Emergency floor overrides active inhibitors and propagates the flag on fallback.
            ctrl.systemctl_calls.clear()
            ctrl.failing_verbs.add("hibernate")
            ctrl.fake_now = 3530
            ctrl.fake_reading = _reading(
                percentage=3.5, energy_wh=1.4, energy_rate_w=20.0, voltage_v=13.5
            )
            with mock.patch("battery_monitor.time.sleep"):
                out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(
                ctrl.systemctl_calls,
                [
                    ["/bin/systemctl", "--check-inhibitors=no", "hibernate"],
                    ["/bin/systemctl", "--check-inhibitors=no", "hibernate"],
                    [
                        "/bin/systemctl",
                        "--check-inhibitors=no",
                        "suspend-then-hibernate",
                    ],
                ],
            )

    def test_emergency_retry_after_kernel_abort_and_no_retry_after_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = FakeAutoSuspendController(
                _base_config(Path(tmp)), reading=_reading(energy_wh=1.0), now_ts=1000
            )
            run = ctrl._run
            exits = iter(["exit-code", "success", "exit-code"])

            def sleep_result(args):
                result = run(args)
                if args[1] == "show":
                    result.stdout = result.stdout.replace("success", next(exits))
                return result

            with (
                mock.patch.object(ctrl, "_run", sleep_result),
                mock.patch("battery_monitor.time.sleep"),
            ):
                ctrl.check_once()
                self.assertEqual(
                    [c[-1] for c in ctrl.systemctl_calls], ["hibernate"] * 2
                )
                ctrl.systemctl_calls.clear()
                with mock.patch.object(
                    ctrl, "current_state", side_effect=["discharging", "charging"]
                ):
                    ctrl.check_once()
                self.assertEqual([c[-1] for c in ctrl.systemctl_calls], ["hibernate"])

    def test_load_drop_cancels_countdown_after_confirm_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(
                    percentage=9.0, energy_wh=3.6, energy_rate_w=45.0, voltage_v=12.3
                ),
                now_ts=4000,
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertTrue(ctrl.countdown_file.is_file())

            ctrl.fake_reading = _reading(
                percentage=25.0, energy_wh=10.0, energy_rate_w=8.0, voltage_v=14.8
            )
            ctrl.fake_now = 4005
            ctrl.check_once()
            self.assertTrue(ctrl.countdown_file.is_file())

            ctrl.fake_now = 4010
            ctrl.check_once()
            self.assertFalse(ctrl.countdown_file.is_file())
            self.assertTrue(
                any(
                    "Preemptive Hibernate Cancelled" in n["title"]
                    for n in ctrl.notifications
                )
            )
            self.assertEqual(ctrl.systemctl_calls, [])

    def test_sysfs_charge_now_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _base_config(tmp_path)
            bat_dir = tmp_path / "sysfs" / "BAT1"
            bat_dir.mkdir(parents=True)
            (bat_dir / "status").write_text("Discharging\n", encoding="utf-8")
            (bat_dir / "capacity").write_text("44\n", encoding="utf-8")
            (bat_dir / "capacity_level").write_text("Normal\n", encoding="utf-8")
            (bat_dir / "charge_now").write_text("1000000\n", encoding="utf-8")
            (bat_dir / "charge_full").write_text("2500000\n", encoding="utf-8")
            (bat_dir / "current_now").write_text("2000000\n", encoding="utf-8")
            (bat_dir / "voltage_min_design").write_text("15400000\n", encoding="utf-8")
            (bat_dir / "voltage_now").write_text("14200000\n", encoding="utf-8")

            ctrl = battery_monitor.AutoSuspendController(cfg)
            base = battery_monitor.BatteryReading(
                battery_path="/org/freedesktop/UPower/devices/battery_BAT1",
                native_path="BAT1",
                state="charging",
                percentage=99.0,
                capacity_level="Normal",
                energy_wh=50.0,
                energy_full_wh=50.0,
                energy_rate_w=0.0,
                voltage_v=17.0,
            )
            live = ctrl._overlay_sysfs(base)
            self.assertEqual(live.source, "sysfs")
            self.assertEqual(live.state, "discharging")
            self.assertEqual(live.percentage_int, 44)
            self.assertAlmostEqual(live.energy_wh or 0.0, 15.4, places=3)
            self.assertAlmostEqual(live.energy_full_wh or 0.0, 38.5, places=3)
            self.assertAlmostEqual(live.energy_rate_w or 0.0, 30.8, places=3)
            self.assertAlmostEqual(live.voltage_v or 0.0, 14.2, places=3)

    def test_custom_step_templates_and_bad_template_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            cfg["countdown"]["notifications"] = [
                {
                    "secondsBeforeAction": 180,
                    "urgency": "low",
                    "timeoutMs": 9000,
                    "title": "Custom {remaining} / {seconds}s ({percent}%)",
                    "message": "Power {power}W, {energy}Wh",
                    "playTone": True,
                },
                {
                    "secondsBeforeAction": 10,
                    "urgency": "critical",
                    "timeoutMs": 0,
                    "title": "Broken {unknown_key}",
                    "message": None,
                    "playTone": False,
                },
            ]
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(percentage=9.0, energy_wh=3.6, energy_rate_w=25.0),
                now_ts=5000,
            )
            ctrl.check_once()
            self.assertEqual(ctrl.notifications[-1]["title"], "Custom 3m / 180s (9%)")
            self.assertEqual(ctrl.notifications[-1]["message"], "Power 25.0W, 3.6Wh")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 9000)
            self.assertEqual(len(ctrl.tones), 1)

            ctrl.fake_now = 5170
            ctrl.check_once()
            self.assertEqual(ctrl.notifications[-1]["title"], "Hibernating in 10s")
            self.assertEqual(ctrl.notifications[-1]["urgency"], "critical")

    def test_safety_forecast_starts_countdown_but_displays_profiler_eta(self):
        with tempfile.TemporaryDirectory() as tmp:
            reading = _reading(percentage=50.0, energy_wh=20.0, energy_rate_w=10.0)
            reading.source = "profiler"
            reading.time_to_empty_s = 1800
            ctrl = FakeAutoSuspendController(
                _base_config(Path(tmp)), reading=reading, now_ts=1000
            )
            ctrl.check_once()
            ctrl.fake_now += 120
            reading.percentage = 22.0
            reading.energy_wh = 8.8
            reading.time_to_empty_s = 390
            ctrl.check_once()
            # A 14 percentage-point/min drop gives a 1.6 min safety projection.
            self.assertIsNotNone(ctrl.load_countdown().deadline)
            self.assertIn("6.5 min to empty", ctrl.notifications[-1]["message"])

    def test_reads_fresh_profiler_state_and_ignores_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _base_config(tmp_path)
            state_path = Path(cfg["profileStateFile"])
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "updated_at": 1000.0,
                        "device_name": "BAT1",
                        "status": "Discharging",
                        "capacity_level": "Normal",
                        "effective_percent": 7.2,
                        "raw_percent": 31.0,
                        "usable_energy_wh": 2.1,
                        "usable_full_wh": 29.0,
                        "smoothed_power_w": 42.0,
                        "smoothed_voltage_v": 12.2,
                        "time_to_empty_s": 180.0,
                    }
                ),
                encoding="utf-8",
            )
            ctrl = battery_monitor.AutoSuspendController(cfg)
            with mock.patch.object(ctrl, "now", return_value=1010.0):
                reading = ctrl._read_profiler_state()
            assert reading is not None
            self.assertEqual(reading.source, "profiler")
            self.assertAlmostEqual(reading.percent_exact, 7.2, places=2)
            self.assertEqual(reading.percentage_int, 7)
            self.assertAlmostEqual(reading.time_to_empty_s or 0.0, 180.0, places=1)

            with mock.patch.object(ctrl, "now", return_value=1200.0):
                self.assertIsNone(ctrl._read_profiler_state())

    def test_block_inhibitor_defers_cleanly_without_flapping_countdown_or_tone(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            cfg["countdown"]["notifications"].insert(
                0, {"secondsBeforeAction": 300, "urgency": "low", "timeoutMs": 15000}
            )
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(percentage=6.0, energy_wh=1.8, energy_rate_w=35.0),
                now_ts=10000,
            )
            ctrl.block_inhibitor_active = True

            # Start 300s countdown -> 5m notification.
            ctrl.check_once()
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 5m"
            )
            notif_id = ctrl.notifications[-1]["id"]

            # Advance to 5s remaining -> critical sticky notification.
            ctrl.fake_now = 10295
            ctrl.check_once()
            self.assertEqual(ctrl.notifications[-1]["title"], "Hibernating in 5s")
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 0)
            self.assertEqual(ctrl.notifications[-1]["replace_id"], notif_id)

            # Countdown expires at +300s while block inhibitor denies hibernate.
            ctrl.fake_now = 10300
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(len(ctrl.tones), 1)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate Deferred"
            )
            self.assertEqual(ctrl.notifications[-1]["replace_id"], notif_id)
            self.assertEqual(ctrl.notifications[-1]["timeout_ms"], 15000)
            notif_count_after_defer = len(ctrl.notifications)

            # 15s and 60s later: must NOT bounce back to a 4m 45s / 5m countdown!
            for dt in (15, 60, 120):
                ctrl.fake_now = 10300 + dt
                out = ctrl.check_once()
                self.assertFalse(out.acted)
                self.assertEqual(out.poll_interval_seconds, 30)
                self.assertEqual(len(ctrl.notifications), notif_count_after_defer)

            # At +180s (repeatSeconds), quietly retries without replaying tone or notifications.
            ctrl.systemctl_calls.clear()
            ctrl.fake_now = 10480
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(len(ctrl.tones), 1)
            self.assertEqual(len(ctrl.notifications), notif_count_after_defer)
            self.assertIn(["/bin/systemctl", "hibernate"], ctrl.systemctl_calls)

            # Once inhibitor clears, next retry hibernates cleanly.
            ctrl.block_inhibitor_active = False
            ctrl.systemctl_calls.clear()
            ctrl.fake_now = 10660
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(ctrl.systemctl_calls, [["/bin/systemctl", "hibernate"]])

    def test_post_resume_repeat_cooldown_does_not_inflate_above_repeat_seconds(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            cfg["countdown"]["notifications"].insert(
                0, {"secondsBeforeAction": 300, "urgency": "low", "timeoutMs": 15000}
            )
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(percentage=7.0, energy_wh=2.1, energy_rate_w=20.0),
                now_ts=20000,
            )
            ctrl.state_dir.mkdir(parents=True, exist_ok=True)
            ctrl.runtime_dir.mkdir(parents=True, exist_ok=True)
            ctrl.state_file.write_text("hibernate 19000\n", encoding="utf-8")
            (ctrl.runtime_dir / "last-resume").write_text("19985\n", encoding="utf-8")

            # 15s into a 180s post-resume cooldown (165s left): must show 2m 45s, NOT 4m 45s.
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 2m 45s"
            )

            # At 180s post-resume (t=20165), hibernates right on schedule.
            ctrl.fake_now = 20165
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertIn(["/bin/systemctl", "hibernate"], ctrl.systemctl_calls)

    def test_ac_hybrid_power_charging_discharging_bounce_does_not_flap_notifications(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            cfg["countdown"]["notifications"].insert(
                0, {"secondsBeforeAction": 300, "urgency": "low", "timeoutMs": 15000}
            )
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(
                    state="discharging",
                    percentage=6.0,
                    energy_wh=1.8,
                    energy_rate_w=35.0,
                    mains_online=False,
                ),
                now_ts=30000,
            )
            # Unplugged low battery starts 5m countdown.
            ctrl.check_once()
            self.assertEqual(len(ctrl.notifications), 1)
            self.assertEqual(
                ctrl.notifications[-1]["title"], "Preemptive Hibernate in 5m"
            )

            # Plugging in AC under heavy load (still reporting discharging, mains_online=True)
            # immediately dismisses unplugged warnings without starting a new countdown.
            ctrl.fake_now = 30010
            ctrl.fake_reading = _reading(
                state="discharging",
                percentage=6.0,
                energy_wh=1.95,
                energy_rate_w=4.6,
                mains_online=True,
            )
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertGreaterEqual(ctrl.dismiss_count, 1)
            self.assertEqual(len(ctrl.notifications), 1)

            # Repeated Charging <-> Discharging toggles while mains_online=True must stay silent.
            for idx, (st, pw, pct) in enumerate(
                [
                    ("charging", 5.0, 6.1),
                    ("discharging", 3.8, 6.1),
                    ("charging", 5.2, 6.2),
                    ("discharging", 1.1, 6.2),
                    ("charging", 5.5, 6.3),
                ],
                start=1,
            ):
                ctrl.fake_now = 30010 + idx * 5
                ctrl.fake_reading = _reading(
                    state=st,
                    percentage=pct,
                    energy_wh=1.97,
                    energy_rate_w=pw,
                    mains_online=True,
                )
                out = ctrl.check_once()
                self.assertFalse(out.acted)
                self.assertEqual(len(ctrl.notifications), 1)
                self.assertEqual(ctrl.systemctl_calls, [])

            # Severely undersized charger that genuinely loses net SoC on AC
            # down to <=3 min remaining still triggers predictive warning.
            ctrl.fake_now = 30100
            ctrl.fake_reading = _reading(
                state="discharging",
                percentage=6.0,
                energy_wh=1.8,
                energy_rate_w=25.0,
                mains_online=True,
            )
            ctrl.check_once()
            ctrl.fake_now = 30160
            ctrl.fake_reading = _reading(
                state="discharging",
                percentage=3.5,
                energy_wh=1.05,
                energy_rate_w=25.0,
                mains_online=True,
            )
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertIn(
                ["/bin/systemctl", "--check-inhibitors=no", "hibernate"],
                ctrl.systemctl_calls,
            )


class ReserveGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = _base_config(Path(tmp.name))
        cfg["reserveGuardCells"] = 4
        self.pack = Path(cfg["sysfsDir"]) / "BAT1"
        self.pack.mkdir(parents=True)
        (self.pack / "charge_full_design").write_text("3572000")
        reading = _reading(percentage=31, energy_wh=4.91, energy_rate_w=28.4)
        reading.source = "profiler"
        self.ctrl = FakeAutoSuspendController(cfg, reading=reading, now_ts=1000)
        self.ctrl.block_inhibitor_active = True

    def sample(self, elapsed, voltage, charge):
        (self.pack / "voltage_now").write_text(str(round(voltage * 1e6)))
        (self.pack / "charge_now").write_text(str(charge))
        self.ctrl.fake_now = 1000 + elapsed
        return self.ctrl.check_once()

    def test_loss_traces_override_cooldown_and_inhibitors_before_last_sample(self):
        # Seconds before the last persisted sample, pack voltage and raw Wh.
        for trace in (
            [
                (310, 13.70, 9.70),
                (278, 13.49, 9.50),
                (246, 13.63, 9.29),
                (214, 13.51, 9.06),
                (182, 13.58, 8.82),
            ],
            [
                (305, 14.24, 8.30),
                (289, 14.16, 8.24),
                (257, 14.11, 8.13),
                (225, 13.99, 8.02),
                (193, 13.72, 7.90),
            ],
        ):
            with self.subTest(trace=trace):
                self.ctrl.reset_discharge_cycle()
                self.ctrl.systemctl_calls.clear()
                self.ctrl.notifications.clear()
                self.ctrl.state_dir.mkdir(exist_ok=True)
                self.ctrl.state_file.write_text("hibernate 1000\n")
                for lead, voltage, wh in trace:
                    if self.sample(
                        trace[0][0] - lead, voltage, round(wh * 1e6 / 15.4)
                    ).acted:
                        break
                self.assertGreaterEqual(lead, 120)
                self.assertEqual(
                    self.ctrl.systemctl_calls,
                    [["/bin/systemctl", "--check-inhibitors=no", "hibernate"]],
                )
                self.assertTrue(
                    any(
                        "Battery voltage low" in n["title"]
                        for n in self.ctrl.notifications
                    )
                )

    def test_ordinary_level_reminder_does_not_interrupt_reserve_warning(self):
        for t in range(0, 61, 15):
            self.sample(t, 13.0, 500000)
        self.ctrl.fake_reading.percentage = 15.0
        self.sample(75, 13.0, 490000)
        self.assertEqual(
            self.ctrl.notifications[-1]["title"], "Battery voltage low under load"
        )

    def test_charge_or_voltage_alone_and_transient_sag_do_not_trip(self):
        for t in range(0, 150, 15):
            self.sample(t, 13.3, 1600000)
        for t in range(150, 300, 15):
            self.sample(t, 14.7, 280000)
        self.sample(300, 13.8, 280000)
        self.sample(330, 13.9, 280000)
        self.sample(360, 14.6, 280000)
        self.sample(390, 13.9, 280000)
        self.assertEqual(self.ctrl.systemctl_calls, [])
        self.assertGreater(self.ctrl.dismiss_count, 0)

    def test_ac_requires_continuous_charge_loss_and_resets_on_recovery(self):
        self.ctrl.fake_reading.mains_online = True
        for t in range(0, 150, 5):
            self.sample(t, 13.8, 500000)
        self.assertFalse(self.ctrl.notifications)
        for t in range(150, 215, 5):
            self.sample(t, 13.8, 500000 - 100 * t)
        self.ctrl.fake_reading.state = "charging"
        self.sample(215, 17.1, 485000)
        self.assertFalse(self.ctrl.systemctl_calls)
        self.ctrl.fake_reading.state = "discharging"
        for t in range(220, 310, 5):
            self.assertFalse(self.sample(t, 13.8, 500000 - 100 * t).acted)
        self.assertTrue(self.sample(310, 13.8, 469000).acted)

    def test_failure_falls_back_to_ram_only_after_both_hibernate_attempts(self):
        self.ctrl.failing_verbs.update(["hibernate", "suspend-then-hibernate"])
        with mock.patch("battery_monitor.time.sleep"):
            for t in range(0, 91, 15):
                self.sample(t, 13.8, 500000)
        self.assertEqual(
            [c[-1] for c in self.ctrl.systemctl_calls],
            ["hibernate", "hibernate", "suspend-then-hibernate", "suspend"],
        )
        self.assertTrue(any("RAM" in n["message"] for n in self.ctrl.notifications))

    def test_dec31_ac_heavy_discharge_and_severe_voltage_sag_hibernates_early(self):
        # Dec 31 cutoff trace: AC mains reported online while pack discharged at
        # 33-45 W and voltage plunged to 12.30 -> 12.15 V even though raw charge
        # stayed at 30-33% of design capacity until the instant of BMS cutoff.
        self.ctrl.fake_reading.mains_online = True
        self.ctrl.fake_reading.energy_rate_w = 35.5
        self.ctrl.fake_reading.percentage = 6.0
        self.ctrl.fake_reading.energy_wh = 1.92
        trace = [
            (46, 12.296, 17.83),
            (41, 12.270, 17.55),
            (36, 12.245, 17.28),
            (30, 12.224, 17.00),
            (15, 12.149, 16.22),
        ]
        acted_lead = None
        for lead, voltage, wh in trace:
            out = self.sample(trace[0][0] - lead, voltage, round(wh * 1e6 / 15.4))
            if out.acted:
                acted_lead = lead
                break
            self.assertEqual(out.poll_interval_seconds, 5)
        self.assertIsNotNone(acted_lead)
        self.assertGreaterEqual(acted_lead, 30)
        self.assertEqual(
            self.ctrl.systemctl_calls,
            [["/bin/systemctl", "--check-inhibitors=no", "hibernate"]],
        )
        self.assertEqual(self.ctrl.tones, [("/nix/store/fake-tone.ogg", 0.85)])

    def test_severe_voltage_sag_on_ac_without_charge_loss_does_not_trip(self):
        self.ctrl.fake_reading.mains_online = True
        self.ctrl.fake_reading.energy_rate_w = 20.0
        for t in (0, 5, 10, 15, 20, 25):
            out = self.sample(t, 12.3, 1200000)
            self.assertFalse(out.acted)
        self.assertEqual(self.ctrl.systemctl_calls, [])

    def test_ac_heavy_discharge_confirms_emergency_floor_before_45s_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(
                    state="discharging",
                    percentage=4.0,
                    energy_wh=1.6,
                    energy_rate_w=35.0,
                    mains_online=True,
                ),
                now_ts=40000,
            )
            ctrl.block_inhibitor_active = True
            # First sample starts power window; stays at elevated 5s polling.
            out = ctrl.check_once()
            self.assertFalse(out.acted)
            self.assertEqual(out.poll_interval_seconds, 5)

            # After 15s of sustained >=15W draw at <=4% emergency floor, hibernates
            # immediately without waiting 45s for discharge-samples.
            ctrl.fake_now = 40015
            ctrl.fake_reading = _reading(
                state="discharging",
                percentage=3.5,
                energy_wh=1.4,
                energy_rate_w=38.0,
                mains_online=True,
            )
            out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(
                ctrl.systemctl_calls,
                [["/bin/systemctl", "--check-inhibitors=no", "hibernate"]],
            )
            self.assertEqual(ctrl.tones, [("/nix/store/fake-tone.ogg", 0.85)])

    def test_emergency_hibernate_starts_tone_asynchronously(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _base_config(Path(tmp))
            ctrl = FakeAutoSuspendController(
                cfg,
                reading=_reading(
                    percentage=3.0, energy_wh=1.2, energy_rate_w=35.0, voltage_v=12.1
                ),
                now_ts=50000,
            )
            events: list[str] = []

            class FakeProc:
                def wait(self, timeout=None):
                    events.append(f"wait:{timeout}")
                    return 0

            def fake_async():
                events.append("tone_async")
                return FakeProc()

            def fake_sleep(reading, *, ignore_inhibitors=False):
                del reading, ignore_inhibitors
                events.append("do_sleep")
                return (True, False)

            with (
                mock.patch.object(ctrl, "play_tone_async", side_effect=fake_async),
                mock.patch.object(ctrl, "_do_sleep", side_effect=fake_sleep),
            ):
                out = ctrl.check_once()
            self.assertTrue(out.acted)
            self.assertEqual(events, ["tone_async", "do_sleep", "wait:1"])


if __name__ == "__main__":
    unittest.main()
