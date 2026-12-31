#!/usr/bin/env python3
"""Adaptive battery monitor, escalating countdown notifier, and preemptive hibernate driver."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import selectors
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class BatteryReading:
    battery_path: str
    native_path: str | None
    state: str
    percentage: float
    capacity_level: str
    energy_wh: float | None
    energy_full_wh: float | None
    energy_rate_w: float | None
    voltage_v: float | None
    source: str = "upower"
    time_to_empty_s: float | None = None
    raw_percentage: float | None = None
    mains_online: bool = False

    @property
    def percentage_int(self) -> int:
        return int(round(self.percentage))

    @property
    def percent_exact(self) -> float:
        if self.source == "profiler":
            return float(self.percentage)
        if (
            self.energy_wh is not None
            and self.energy_full_wh
            and self.energy_full_wh > 0
        ):
            return 100.0 * self.energy_wh / self.energy_full_wh
        return float(self.percentage)


@dataclass
class CountdownStep:
    seconds_before_action: int
    urgency: str
    timeout_ms: int
    title: str | None = None
    message: str | None = None
    play_tone: bool = False


@dataclass
class CountdownState:
    reason: str = ""
    started_at: float | None = None
    deadline: float | None = None
    fired_steps: list[int] = field(default_factory=list)
    last_step_time: float | None = None
    last_step_seconds: int | None = None
    notification_id: str | None = None
    recovery_since: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "started_at": self.started_at,
            "deadline": self.deadline,
            "fired_steps": sorted(set(self.fired_steps), reverse=True),
            "last_step_time": self.last_step_time,
            "last_step_seconds": self.last_step_seconds,
            "notification_id": self.notification_id,
            "recovery_since": self.recovery_since,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CountdownState:
        return cls(
            reason=str(data.get("reason", "")),
            started_at=(
                float(data["started_at"])
                if data.get("started_at") is not None
                else None
            ),
            deadline=float(data["deadline"])
            if data.get("deadline") is not None
            else None,
            fired_steps=[int(x) for x in data.get("fired_steps", [])],
            last_step_time=(
                float(data["last_step_time"])
                if data.get("last_step_time") is not None
                else None
            ),
            last_step_seconds=(
                int(data["last_step_seconds"])
                if data.get("last_step_seconds") is not None
                else None
            ),
            notification_id=(
                str(data["notification_id"]) if data.get("notification_id") else None
            ),
            recovery_since=(
                float(data["recovery_since"])
                if data.get("recovery_since") is not None
                else None
            ),
        )


@dataclass
class CheckOutcome:
    state: str | None
    poll_interval_seconds: int | None
    acted: bool = False
    checked: bool = True


def _read_float_file(path: Path) -> float | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _read_text_file(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def _normalize_sysfs_status(status: str) -> str:
    lowered = status.strip().lower()
    mapping = {
        "discharging": "discharging",
        "charging": "charging",
        "full": "fully-charged",
        "not charging": "pending-charge",
        "unknown": "unknown",
    }
    return mapping.get(lowered, lowered)


def _format_num(value: float | None, decimals: int = 2) -> str:
    if value is None:
        return "unknown"
    return f"{value:.{decimals}f}"


def _format_compact(value: float) -> str:
    return f"{value:g}"


def _format_countdown(seconds: int) -> str:
    if seconds >= 60:
        mins, secs = divmod(seconds, 60)
        if secs == 0:
            return f"{mins}m"
        return f"{mins}m {secs}s"
    return f"{seconds}s"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


class AutoSuspendController:
    def __init__(self, config: dict[str, Any]) -> None:
        self.cfg = config
        self.state_dir = Path(
            os.environ.get("AUTO_SUSPEND_STATE_DIR")
            or config.get("stateDir", "/var/lib/auto-suspend")
        )
        self.runtime_dir = Path(
            os.environ.get("AUTO_SUSPEND_RUNTIME_DIR")
            or config.get("runtimeDir", "/run/auto-suspend")
        )
        self.power_state_file = Path(
            os.environ.get("AUTO_SUSPEND_POWER_STATE_FILE")
            or config.get("powerStateFile", str(self.runtime_dir / "power-state"))
        )
        self.sysfs_dir = Path(
            os.environ.get("AUTO_SUSPEND_SYSFS_DIR")
            or config.get("sysfsDir", "/sys/class/power_supply")
        )
        self.profile_state_file = Path(
            os.environ.get("AUTO_SUSPEND_PROFILE_STATE_FILE")
            or config.get("profileStateFile", "/run/battery-profile/state.json")
        )

        self.state_file = self.state_dir / "last-action"
        self.notified_file = self.state_dir / "notified-levels"
        self.lock_file = self.state_dir / "check.lock"

        self.samples_file = self.runtime_dir / "discharge-samples"
        self.power_samples_file = self.runtime_dir / "power-samples"
        self.countdown_file = self.runtime_dir / "countdown.json"
        self.next_poll_file = self.runtime_dir / "next-poll-seconds"
        self.mains_state_file = self.runtime_dir / "mains-online"
        self.reserve_file = self.runtime_dir / "reserve.json"
        self.reserve_cells = config.get("reserveGuardCells")

        self.upower_bin = str(config["bins"]["upower"])
        self.systemctl_bin = str(config["bins"]["systemctl"])
        self.send_notification_bin = str(config["bins"]["sendNotification"])
        self.dismiss_notifications_bin = str(config["bins"]["dismissNotifications"])
        self.play_tone_bin = str(config["bins"].get("playTone") or "")

        self.repeat_seconds = int(config.get("repeatSeconds", 180))
        self.event_check_interval_seconds = int(
            config.get("eventCheckIntervalSeconds", 15)
        )

        self.hibernate_level = int(config["hibernateLevel"])
        self.emergency_level = (
            int(config["emergencyLevel"])
            if config.get("emergencyLevel") is not None
            else None
        )

        self.notification_levels = sorted(
            int(x) for x in config.get("notificationLevels", [])
        )

        pred = config.get("predictive", {})
        self.predictive_enable = bool(pred.get("enable", True))
        self.predictive_hibernate_minutes = float(pred.get("hibernateMinutes", 3))
        self.predictive_window_seconds = int(pred.get("windowSeconds", 120))

        poll = config.get("polling", {})
        self.poll_normal = int(poll.get("normalIntervalSeconds", 30))
        self.poll_elevated = int(poll.get("elevatedIntervalSeconds", 5))
        self.poll_countdown = int(poll.get("countdownIntervalSeconds", 1))
        self.poll_elevated_threshold = float(poll.get("elevatedThresholdSeconds", 420))
        self.poll_percent_margin = float(poll.get("percentMargin", 5.0))
        self.power_smoothing_window = int(poll.get("powerSmoothingWindowSeconds", 20))
        self.min_power_sustained_seconds = int(poll.get("minPowerSustainedSeconds", 15))

        cd = config.get("countdown", {})
        self.countdown_enable = bool(cd.get("enable", True))
        self.countdown_replace_previous = bool(cd.get("replacePrevious", True))
        self.countdown_cancel_hysteresis = float(cd.get("cancelHysteresisSeconds", 30))
        self.countdown_cancel_confirm = float(cd.get("cancelConfirmSeconds", 5))
        self.countdown_notify_on_cancel = bool(cd.get("notifyOnCancel", True))
        raw_steps = cd.get("notifications", [])
        self.countdown_steps = sorted(
            [
                CountdownStep(
                    seconds_before_action=int(step["secondsBeforeAction"]),
                    urgency=str(step["urgency"]),
                    timeout_ms=int(step["timeoutMs"]),
                    title=step.get("title"),
                    message=step.get("message"),
                    play_tone=bool(step.get("playTone", False)),
                )
                for step in raw_steps
            ],
            key=lambda s: s.seconds_before_action,
            reverse=True,
        )
        max_step = (
            self.countdown_steps[0].seconds_before_action if self.countdown_steps else 0
        )
        raw_lead = cd.get("leadSeconds")
        self.countdown_lead_seconds = (
            int(raw_lead) if raw_lead is not None else max_step
        )
        raw_cd_thresh = poll.get("countdownThresholdSeconds")
        if raw_cd_thresh is not None:
            self.poll_countdown_threshold = float(raw_cd_thresh)
        else:
            self.poll_countdown_threshold = float(
                max(self.countdown_lead_seconds + 15, 75)
            )

        tone = config.get("hibernateTone", {})
        self.tone_enable = bool(tone.get("enable", True))
        self.tone_volume = float(tone.get("volume", 0.5))
        self.tone_sound_file = str(tone.get("resolvedSoundFile") or "")

    def now(self) -> float:
        override = os.environ.get("AUTO_SUSPEND_NOW")
        if override:
            return float(override)
        return time.time()

    def _run(
        self, args: list[str], *, check: bool = False, capture: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            args,
            check=check,
            text=True,
            capture_output=capture,
        )

    def find_battery_path(self) -> str | None:
        proc = self._run([self.upower_bin, "-e"])
        if proc.returncode != 0:
            return None
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if "battery" in stripped.lower():
                return stripped
        return None

    def parse_upower_info(self, battery_path: str, text: str) -> BatteryReading:
        fields: dict[str, str] = {}
        for line in text.splitlines():
            if line.strip().startswith("History ("):
                break
            m = re.match(r"^\s*([a-zA-Z0-9_-]+):\s*(.+?)\s*$", line)
            if m and m.group(1) not in fields:
                fields[m.group(1)] = m.group(2)

        def parse_first_float(key: str) -> float | None:
            raw = fields.get(key)
            if not raw:
                return None
            token = raw.split()[0].rstrip("%")
            try:
                return float(token)
            except ValueError:
                return None

        state = fields.get("state", "unknown").strip().lower()
        percentage = parse_first_float("percentage")
        if percentage is None:
            percentage = 0.0
        capacity_level = fields.get("capacity-level", "normal").strip()
        native_path = fields.get("native-path")

        return BatteryReading(
            battery_path=battery_path,
            native_path=native_path,
            state=state,
            percentage=percentage,
            capacity_level=capacity_level,
            energy_wh=parse_first_float("energy"),
            energy_full_wh=parse_first_float("energy-full"),
            energy_rate_w=parse_first_float("energy-rate"),
            voltage_v=parse_first_float("voltage"),
            source="upower",
            mains_online=state in ("charging", "fully-charged", "pending-charge"),
        )

    def _read_sysfs_mains_online(self, native_path: str | None = None) -> bool | None:
        if not self.sysfs_dir.is_dir():
            return None
        if native_path and not (self.sysfs_dir / native_path).is_dir():
            return None
        saw_mains = False
        try:
            entries = list(self.sysfs_dir.iterdir())
        except OSError:
            return None
        for entry in entries:
            if not entry.is_dir():
                continue
            if _read_text_file(entry / "type") == "Mains":
                saw_mains = True
                if _read_float_file(entry / "online") == 1.0:
                    return True
        return False if saw_mains else None

    def _overlay_sysfs(self, reading: BatteryReading) -> BatteryReading:
        if not reading.native_path:
            return reading
        dev_dir = self.sysfs_dir / reading.native_path
        if not dev_dir.is_dir():
            return reading

        status_raw = _read_text_file(dev_dir / "status")
        state = _normalize_sysfs_status(status_raw) if status_raw else reading.state

        capacity_raw = _read_float_file(dev_dir / "capacity")
        percentage = capacity_raw if capacity_raw is not None else reading.percentage

        cap_level_raw = _read_text_file(dev_dir / "capacity_level")
        capacity_level = cap_level_raw if cap_level_raw else reading.capacity_level

        voltage_now_uv = _read_float_file(dev_dir / "voltage_now")
        voltage_v = (
            voltage_now_uv / 1e6 if voltage_now_uv is not None else reading.voltage_v
        )

        energy_wh = reading.energy_wh
        energy_full_wh = reading.energy_full_wh
        energy_rate_w = reading.energy_rate_w

        energy_now_uwh = _read_float_file(dev_dir / "energy_now")
        energy_full_uwh = _read_float_file(dev_dir / "energy_full")
        power_now_uw = _read_float_file(dev_dir / "power_now")

        if energy_now_uwh is not None and energy_full_uwh is not None:
            energy_wh = energy_now_uwh / 1e6
            energy_full_wh = energy_full_uwh / 1e6
            if power_now_uw is not None:
                energy_rate_w = abs(power_now_uw) / 1e6
        else:
            charge_now_uah = _read_float_file(dev_dir / "charge_now")
            charge_full_uah = _read_float_file(dev_dir / "charge_full")
            current_now_ua = _read_float_file(dev_dir / "current_now")
            voltage_design_uv = _read_float_file(dev_dir / "voltage_min_design")
            v_ref = None
            if voltage_design_uv is not None and voltage_design_uv > 0:
                v_ref = voltage_design_uv / 1e6
            elif voltage_v is not None and voltage_v > 0:
                v_ref = voltage_v
            if (
                charge_now_uah is not None
                and charge_full_uah is not None
                and v_ref is not None
            ):
                energy_wh = (charge_now_uah / 1e6) * v_ref
                energy_full_wh = (charge_full_uah / 1e6) * v_ref
                if current_now_ua is not None:
                    energy_rate_w = abs(current_now_ua / 1e6) * v_ref

        sysfs_mains = self._read_sysfs_mains_online(reading.native_path)
        mains_online = (
            sysfs_mains
            if sysfs_mains is not None
            else (
                reading.mains_online
                or state in ("charging", "fully-charged", "pending-charge")
            )
        )

        return BatteryReading(
            battery_path=reading.battery_path,
            native_path=reading.native_path,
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

    def _read_profiler_state(self) -> BatteryReading | None:
        if not self.profile_state_file.is_file():
            return None
        try:
            data = json.loads(self.profile_state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            return None
        updated_at = data.get("updated_at")
        if not isinstance(updated_at, (int, float)):
            return None
        if abs(self.now() - float(updated_at)) > 60.0:
            return None
        status_raw = str(data.get("status") or "")
        state = _normalize_sysfs_status(status_raw) if status_raw else "unknown"
        dev_name = str(data.get("device_name") or "") or None
        if dev_name:
            live_status = _read_text_file(self.sysfs_dir / dev_name / "status")
            if live_status:
                state = _normalize_sysfs_status(live_status)
        eff_pct = data.get("effective_percent")
        if not isinstance(eff_pct, (int, float)):
            return None
        usable_wh = data.get("usable_energy_wh")
        usable_full_wh = data.get("usable_full_wh")
        power_w = data.get("smoothed_power_w")
        if not isinstance(power_w, (int, float)):
            power_w = data.get("power_w")
        voltage_v = data.get("smoothed_voltage_v")
        if not isinstance(voltage_v, (int, float)):
            voltage_v = data.get("voltage_v")
        tte = data.get("time_to_empty_s")
        raw_pct = data.get("raw_percent")
        mains_online = bool(data.get("mains_online", False))
        sysfs_mains = self._read_sysfs_mains_online(dev_name)
        if sysfs_mains is not None:
            mains_online = sysfs_mains
        elif state in ("charging", "fully-charged", "pending-charge"):
            mains_online = True
        return BatteryReading(
            battery_path=f"/org/freedesktop/UPower/devices/battery_{dev_name or 'BAT0'}",
            native_path=dev_name,
            state=state,
            percentage=float(eff_pct),
            capacity_level=str(data.get("capacity_level") or "Normal"),
            energy_wh=float(usable_wh) if isinstance(usable_wh, (int, float)) else None,
            energy_full_wh=(
                float(usable_full_wh)
                if isinstance(usable_full_wh, (int, float))
                else None
            ),
            energy_rate_w=float(power_w) if isinstance(power_w, (int, float)) else None,
            voltage_v=float(voltage_v) if isinstance(voltage_v, (int, float)) else None,
            source="profiler",
            time_to_empty_s=float(tte) if isinstance(tte, (int, float)) else None,
            raw_percentage=float(raw_pct)
            if isinstance(raw_pct, (int, float))
            else None,
            mains_online=mains_online,
        )

    def read_battery(self, battery_path: str | None = None) -> BatteryReading | None:
        if battery_path is None:
            profiled = self._read_profiler_state()
            if profiled is not None:
                return profiled
        bpath = battery_path or self.find_battery_path()
        if not bpath:
            return None
        proc = self._run([self.upower_bin, "-i", bpath])
        if proc.returncode != 0:
            return None
        reading = self.parse_upower_info(bpath, proc.stdout)
        return self._overlay_sysfs(reading)

    def current_state(self, reading: BatteryReading) -> str:
        if reading.source in ("sysfs", "profiler") and reading.native_path:
            status_raw = _read_text_file(
                self.sysfs_dir / reading.native_path / "status"
            )
            if status_raw:
                return _normalize_sysfs_status(status_raw)
        if reading.source == "profiler":
            fresh = self._read_profiler_state()
            if fresh is not None:
                return fresh.state
        proc = self._run([self.upower_bin, "-i", reading.battery_path])
        if proc.returncode != 0:
            return reading.state
        return self.parse_upower_info(reading.battery_path, proc.stdout).state

    def current_mains_online(self, reading: BatteryReading) -> bool:
        sysfs_mains = self._read_sysfs_mains_online(reading.native_path)
        if sysfs_mains is not None:
            return sysfs_mains
        if reading.source == "profiler":
            fresh = self._read_profiler_state()
            if fresh is not None:
                return fresh.mains_online
        return reading.mains_online

    def send_notification(
        self,
        title: str,
        message: str,
        urgency: str,
        *,
        timeout_ms: int | None = None,
        replace_id: str | None = None,
    ) -> str | None:
        cmd = [self.send_notification_bin, title, message, urgency]
        if timeout_ms is not None or replace_id:
            cmd.append("" if timeout_ms is None else str(timeout_ms))
            if replace_id:
                cmd.append(str(replace_id))
        proc = self._run(cmd)
        if proc.returncode != 0:
            return None
        out = proc.stdout.strip()
        if out.isdigit():
            return out
        return replace_id

    def dismiss_notifications(self) -> None:
        self._run([self.dismiss_notifications_bin])

    def _tone_cmd(self) -> list[str] | None:
        if not self.tone_enable or not self.play_tone_bin or self.tone_volume <= 0:
            return None
        cmd = [self.play_tone_bin]
        if self.tone_sound_file:
            cmd.append(self.tone_sound_file)
            cmd.append(f"{self.tone_volume:.3f}")
        return cmd

    def play_tone(self) -> None:
        cmd = self._tone_cmd()
        if not cmd:
            return
        proc = self._run(cmd)
        if proc.returncode != 0 and proc.stderr.strip():
            print(f"Tone playback warning: {proc.stderr.strip()}", flush=True)

    def play_tone_async(self) -> subprocess.Popen[str] | None:
        cmd = self._tone_cmd()
        if not cmd:
            return None
        try:
            return subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except OSError as exc:
            print(f"Tone playback warning: {exc}", flush=True)
            return None

    def _clear_runtime_tracking(self) -> None:
        for path in (
            self.samples_file,
            self.power_samples_file,
            self.reserve_file,
            self.countdown_file,
            self.next_poll_file,
        ):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def reset_discharge_cycle(self) -> None:
        self.dismiss_notifications()
        for path in (
            self.state_file,
            self.notified_file,
        ):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        self._clear_runtime_tracking()

    def load_countdown(self) -> CountdownState | None:
        if not self.countdown_file.is_file():
            return None
        try:
            data = json.loads(self.countdown_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return CountdownState.from_dict(data)

    def save_countdown(self, cd: CountdownState) -> None:
        _atomic_write(
            self.countdown_file, json.dumps(cd.to_dict(), sort_keys=True) + "\n"
        )

    def clear_countdown(self) -> None:
        try:
            self.countdown_file.unlink()
        except FileNotFoundError:
            pass

    def write_next_poll(self, seconds: int | None) -> None:
        if seconds is None:
            try:
                self.next_poll_file.unlink()
            except FileNotFoundError:
                pass
            return
        _atomic_write(self.next_poll_file, f"{int(seconds)}\n")

    def read_next_poll(self) -> int | None:
        raw = _read_text_file(self.next_poll_file)
        if raw and raw.isdigit():
            val = int(raw)
            if val > 0:
                return val
        return None

    def _slept_since(self, check_started: float) -> bool:
        for name in ("last-sleep", "last-resume"):
            marker = self.runtime_dir / name
            raw = _read_text_file(marker)
            if raw and raw.isdigit():
                if int(raw) >= int(check_started):
                    return True
        return False

    def _reserve_remaining(self, reading: BatteryReading, now: float) -> float | None:
        """Return seconds to the independent safety deadline, or None after recovery."""
        if not self.reserve_cells or not reading.native_path:
            return None

        # Read the pack directly. The gauge can revise charge_full by a factor
        # of two across sleep. The calibrated percentage can also lag a collapse.
        pack = self.sysfs_dir / reading.native_path
        voltage = _read_float_file(pack / "voltage_now")
        charge = _read_float_file(pack / "charge_now")
        design = _read_float_file(pack / "charge_full_design")
        if charge is None or design is None:
            charge = _read_float_file(pack / "energy_now")
            design = _read_float_file(pack / "energy_full_design")

        watch = json.loads(_read_text_file(self.reserve_file) or "{}")
        if watch and (
            watch["ac"] != reading.mains_online
            or not 0 <= now - watch["last"] <= 2 * self.poll_normal
        ):
            watch = {}

        cell_v = (voltage or 0) / (1e6 * self.reserve_cells)
        if charge is None or not design:
            self.reserve_file.unlink(missing_ok=True)
            return None
        fraction = charge / design
        # Severe cell-voltage sag near BMS cutoff must arm even when a degraded
        # pack's fuel gauge still reports >20% of design capacity.
        severe_threshold = 3.15 + (0.05 if watch.get("severe") else 0.0)
        severe = 2.0 <= cell_v <= severe_threshold
        # At moderate charge require deeper sag. Near empty, leave more
        # voltage for the write. Allow 50 mV/cell of recovery noise.
        threshold = 3.55 if fraction <= 0.15 else 3.40
        if watch:
            threshold += 0.05
        low_reserve = 0 <= fraction <= 0.20 and 2.0 <= cell_v <= threshold
        if not (severe or low_reserve):
            if watch.get("warned"):
                self.dismiss_notifications()
            self.reserve_file.unlink(missing_ok=True)
            return None

        if not watch:
            watch = {
                "start": now,
                "ac": reading.mains_online,
                "charge": charge,
                "drop": now,
                "lost_charge": False,
                "severe": severe,
                "severe_start": now if severe else None,
            }
        else:
            if severe:
                if not watch.get("severe"):
                    watch["severe"] = True
                    watch["severe_start"] = now
            else:
                watch["severe"] = False
                watch["severe_start"] = None
            if reading.mains_online:
                # Hybrid power can report discharge without any net loss.
                if charge < watch["charge"]:
                    watch.update(charge=charge, drop=now, lost_charge=True)
                elif charge > watch["charge"] or now - watch["drop"] >= 30:
                    if watch.get("warned"):
                        self.dismiss_notifications()
                    self.reserve_file.unlink(missing_ok=True)
                    return None

        deadlines: list[float] = []
        if low_reserve:
            deadlines.append(watch["start"] + 90)
        if severe and watch.get("severe_start") is not None:
            deadlines.append(watch["severe_start"] + 10)
        remaining = min(deadlines) - now
        if reading.mains_online and not watch.get("lost_charge", False):
            # On AC, wait for confirmed charge loss before triggering.
            remaining = max(remaining, 1.0)
        if 0 < remaining <= 60 and not watch.get("warned"):
            self.send_notification(
                "Battery voltage low under load",
                f"Battery at {reading.percentage_int}%. "
                "Connect power or reduce load. "
                f"Emergency hibernation in {remaining:.0f}s if voltage stays low.",
                "critical",
                timeout_ms=int(remaining * 1000),
            )
            watch["warned"] = True
        watch["last"] = now
        _atomic_write(self.reserve_file, json.dumps(watch))
        return remaining

    def _sleep_failed(self, verb: str, since_us: int) -> bool:
        # logind accepts the request before systemd-sleep writes the image.
        # Only an exit from this attempt can justify another sleep request.
        unit = f"systemd-{verb}.service"
        while True:
            result = self._run(
                [
                    self.systemctl_bin,
                    "show",
                    "--property=Result,ExecMainExitTimestampMonotonic,Job,ActiveState",
                    unit,
                ]
            )
            fields = dict(
                line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
            )
            if not fields:
                return False
            if int(fields.get("ExecMainExitTimestampMonotonic") or 0) >= since_us:
                return fields.get("Result") != "success"
            # Delay inhibitors can postpone the start of the job by five seconds.
            if not fields.get("Job") and fields.get("ActiveState") != "activating":
                if time.monotonic_ns() // 1000 - since_us >= 6_000_000:
                    return False
            time.sleep(1)

    def _request_sleep(
        self, verb: str, *, ignore_inhibitors: bool = False
    ) -> tuple[bool, bool]:
        cmd = [self.systemctl_bin]
        if ignore_inhibitors:
            cmd.append("--check-inhibitors=no")
        cmd.append(verb)
        since_us = time.monotonic_ns() // 1000
        proc = self._run(cmd)
        if proc.returncode == 0:
            if ignore_inhibitors and self._sleep_failed(verb, since_us):
                print(
                    f"systemd-{verb}.service failed after accepting sleep", flush=True
                )
                return (False, False)
            print(f"Successfully initiated {verb}", flush=True)
            return (True, False)
        output = (proc.stdout + "\n" + proc.stderr).strip()
        if output:
            print(output, flush=True)
        if "already in progress" in output:
            print("A sleep operation is already in progress", flush=True)
            return (True, False)
        return (False, "block inhibitor" in output.lower())

    def _do_sleep(
        self, reading: BatteryReading, *, ignore_inhibitors: bool = False
    ) -> tuple[bool, bool]:
        any_inhibited = False
        verbs = ["hibernate", "suspend-then-hibernate", "suspend"]
        if ignore_inhibitors:
            verbs.insert(0, "hibernate")
        for idx, verb in enumerate(verbs):
            if ignore_inhibitors and idx:
                if idx == 1:
                    time.sleep(2)
                if self.current_state(reading) != "discharging" or (
                    not reading.mains_online and self.current_mains_online(reading)
                ):
                    return (False, False)
                if verb == "suspend-then-hibernate":
                    self.send_notification(
                        "Hibernation failed twice",
                        "Trying sleep instead. Connect power now to protect the session in RAM.",
                        "critical",
                        timeout_ms=0,
                    )
            ok, inhibited = self._request_sleep(
                verb, ignore_inhibitors=ignore_inhibitors
            )
            if ok:
                return (True, False)
            if inhibited:
                any_inhibited = True
            print(f"{verb} failed", flush=True)
        return (False, any_inhibited)

    def _read_last_action(self) -> tuple[str, int]:
        raw = _read_text_file(self.state_file)
        if not raw:
            return ("", 0)
        parts = raw.split()
        action = parts[0] if parts else ""
        ts = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        return (action, ts)

    def _read_last_resume(self) -> int:
        raw = _read_text_file(self.runtime_dir / "last-resume")
        if raw and raw.isdigit():
            return int(raw)
        return 0

    def _update_discharge_samples(
        self, now: float, percent_exact: float
    ) -> tuple[float | None, float | None]:
        """Update discharge-samples file and return (drain_pct_per_min, minutes_left)."""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        keep_window = self.predictive_window_seconds * 2
        existing: list[tuple[float, float]] = []
        if self.samples_file.is_file():
            for line in self.samples_file.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) < 2:
                    continue
                try:
                    t = float(parts[0])
                    p = float(parts[1])
                except ValueError:
                    continue
                existing.append((t, p))

        now_sec = int(now)
        kept: list[tuple[int, float]] = []
        if existing and (now_sec - int(existing[-1][0])) <= 300:
            kept = [
                (int(t), p) for (t, p) in existing if (now_sec - int(t)) <= keep_window
            ]

        rate_pct_per_min: float | None = None
        minutes_left: float | None = None
        for t, old_p in kept:
            dt = now_sec - t
            if dt <= self.predictive_window_seconds and dt >= 45:
                rate = (old_p - percent_exact) / dt * 60.0
                if rate > 0:
                    left = max(0.0, percent_exact / rate)
                    rate_pct_per_min = rate
                    minutes_left = left
                break

        kept.append((now_sec, percent_exact))
        lines = [f"{t} {p:.3f}\n" for (t, p) in kept]
        _atomic_write(self.samples_file, "".join(lines))
        return (rate_pct_per_min, minutes_left)

    def _update_power_samples(
        self, now: float, energy_rate_w: float | None
    ) -> tuple[float | None, float | None]:
        """Update power-samples and return (instant_w, sustained_smoothed_w)."""
        if energy_rate_w is None or energy_rate_w <= 0:
            return (None, None)

        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        existing: list[tuple[float, float]] = []
        if self.power_samples_file.is_file():
            for line in self.power_samples_file.read_text(
                encoding="utf-8"
            ).splitlines():
                parts = line.split()
                if len(parts) < 2:
                    continue
                try:
                    t = float(parts[0])
                    w = float(parts[1])
                except ValueError:
                    continue
                existing.append((t, w))

        kept: list[tuple[float, float]] = []
        if existing and (now - existing[-1][0]) <= 300:
            kept = [
                (t, w)
                for (t, w) in existing
                if 0 <= (now - t) <= self.power_smoothing_window
            ]

        kept.append((now, energy_rate_w))
        lines = [f"{t:.3f} {w:.3f}\n" for (t, w) in kept]
        _atomic_write(self.power_samples_file, "".join(lines))

        span = kept[-1][0] - kept[0][0] if len(kept) >= 2 else 0.0
        sustained_w: float | None = None
        if span >= self.min_power_sustained_seconds:
            sustained_w = sum(w for (_, w) in kept) / len(kept)
        return (energy_rate_w, sustained_w)

    def _format_step_notification(
        self,
        step: CountdownStep,
        *,
        remaining_seconds: int,
        reading: BatteryReading,
        minutes_left: float | None,
        reason: str,
    ) -> tuple[str, str]:
        pct_str = str(reading.percentage_int)
        energy_str = _format_num(reading.energy_wh, 1)
        energy_full_str = _format_num(reading.energy_full_wh, 1)
        power_str = _format_num(reading.energy_rate_w, 1)
        voltage_str = (
            _format_compact(reading.voltage_v)
            if reading.voltage_v is not None
            else "unknown"
        )
        min_left_str = _format_num(minutes_left, 1)
        remaining_str = _format_countdown(remaining_seconds)

        values = {
            "seconds": remaining_seconds,
            "remaining": remaining_str,
            "action": "hibernate",
            "action_title": "Preemptive Hibernate",
            "percent": pct_str,
            "energy": energy_str,
            "energy_full": energy_full_str,
            "power": power_str,
            "voltage": voltage_str,
            "minutes_left": min_left_str,
            "reason": reason,
        }

        title = ""
        if step.title:
            try:
                title = step.title.format(**values)
            except (KeyError, ValueError) as exc:
                print(
                    f"Invalid countdown title template ({exc}); using default",
                    flush=True,
                )
        if not title:
            if step.urgency == "critical" or remaining_seconds <= 10:
                title = f"Hibernating in {remaining_str}"
            elif remaining_seconds <= 15:
                title = f"Preemptive Hibernate Imminent ({remaining_str})"
            else:
                title = f"Preemptive Hibernate in {remaining_str}"

        message = ""
        if step.message:
            try:
                message = step.message.format(**values)
            except (KeyError, ValueError) as exc:
                print(
                    f"Invalid countdown message template ({exc}); using default",
                    flush=True,
                )
        if not message:
            details: list[str] = [f"{pct_str}%"]
            if reading.energy_wh is not None:
                details.append(f"{energy_str} Wh")
            if reading.energy_rate_w is not None and reading.energy_rate_w > 0:
                details.append(f"{power_str} W")
            if reading.voltage_v is not None and reading.voltage_v > 0:
                details.append(f"{voltage_str} V")
            if minutes_left is not None:
                details.append(f"~{min_left_str} min to empty")
            detail_str = ", ".join(details)

            if step.urgency == "critical" or remaining_seconds <= 10:
                message = (
                    f"Battery critical ({detail_str}). "
                    f"Hibernating in {remaining_str} to preserve your session."
                )
            elif remaining_seconds <= 15:
                message = f"Battery at {detail_str}. Save work or plug in power now."
            else:
                message = (
                    f"Battery at {detail_str}. Plug in power or reduce load to cancel."
                )

        return (title, message)

    def _fire_countdown_step(
        self,
        cd: CountdownState,
        remaining_seconds: float,
        *,
        reading: BatteryReading,
        minutes_left: float | None,
        now: float,
    ) -> CountdownStep | None:
        """Fire the most urgent unfired step whose breakpoint has been reached."""
        candidate: CountdownStep | None = None
        for step in self.countdown_steps:
            if (
                remaining_seconds <= step.seconds_before_action
                and step.seconds_before_action not in cd.fired_steps
            ):
                candidate = step

        if candidate is None:
            return None

        display_seconds = max(1, int(round(remaining_seconds)))
        if remaining_seconds > candidate.seconds_before_action - 1:
            display_seconds = candidate.seconds_before_action

        title, message = self._format_step_notification(
            candidate,
            remaining_seconds=display_seconds,
            reading=reading,
            minutes_left=minutes_left,
            reason=cd.reason,
        )
        replace_id = cd.notification_id if self.countdown_replace_previous else None
        new_id = self.send_notification(
            title,
            message,
            candidate.urgency,
            timeout_ms=candidate.timeout_ms,
            replace_id=replace_id,
        )
        if new_id:
            cd.notification_id = new_id

        if candidate.play_tone:
            self.play_tone()

        for step in self.countdown_steps:
            if (
                step.seconds_before_action >= candidate.seconds_before_action
                and step.seconds_before_action not in cd.fired_steps
            ):
                cd.fired_steps.append(step.seconds_before_action)
        cd.last_step_time = now
        cd.last_step_seconds = candidate.seconds_before_action
        print(
            f"Countdown notification (hibernate, {candidate.seconds_before_action}s, "
            f"urgency={candidate.urgency}, timeout={candidate.timeout_ms}ms): {title}",
            flush=True,
        )
        return candidate

    def _arm_deadline(self, cd: CountdownState, now: float) -> float:
        """Compute a grace deadline when a hibernate threshold is breached."""
        if cd.deadline is not None:
            return cd.deadline

        min_deadline = (
            cd.started_at + self.countdown_lead_seconds
            if cd.started_at is not None
            else now + self.countdown_lead_seconds
        )
        unfired = [
            s.seconds_before_action
            for s in self.countdown_steps
            if s.seconds_before_action not in cd.fired_steps
        ]
        if not cd.fired_steps:
            cd.deadline = max(now + self.countdown_lead_seconds, min_deadline)
        elif unfired:
            cd.deadline = max(now + max(unfired), min_deadline)
        elif cd.last_step_time is not None and cd.last_step_seconds is not None:
            cd.deadline = max(cd.last_step_time + cd.last_step_seconds, min_deadline)
        else:
            cd.deadline = max(now, min_deadline)
        return cd.deadline

    def _compute_poll_interval(
        self,
        *,
        seconds_to_hibernate: float | None,
        instant_seconds_to_hibernate: float | None,
        countdown_active: bool,
        hibernate_triggered: bool,
        reading: BatteryReading,
    ) -> int:
        if countdown_active or hibernate_triggered:
            return self.poll_countdown

        best_eta: float | None = seconds_to_hibernate
        if instant_seconds_to_hibernate is not None:
            if best_eta is None or instant_seconds_to_hibernate < best_eta:
                best_eta = instant_seconds_to_hibernate

        if best_eta is not None and best_eta <= self.poll_countdown_threshold:
            return self.poll_countdown

        if best_eta is not None and best_eta <= self.poll_elevated_threshold:
            return self.poll_elevated

        if (
            reading.percent_exact - self.hibernate_level
        ) <= self.poll_percent_margin or (
            reading.mains_online
            and reading.energy_rate_w is not None
            and reading.energy_rate_w >= 15.0
        ):
            return self.poll_elevated

        return self.poll_normal

    def check_once(self) -> CheckOutcome:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.lock_file.open("w", encoding="utf-8") as lock_fp:
            try:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Another battery check is running, skipping", flush=True)
                return CheckOutcome(
                    state=None, poll_interval_seconds=self.read_next_poll()
                )
            outcome = self._check_locked()
            if (
                self.reserve_file.exists()
                and outcome.poll_interval_seconds
                and outcome.poll_interval_seconds > self.poll_elevated
            ):
                outcome.poll_interval_seconds = self.poll_elevated
                self.write_next_poll(self.poll_elevated)
            return outcome

    def _check_locked(self) -> CheckOutcome:
        check_started = self.now()
        reading = self.read_battery()
        if reading is None:
            print("No battery found, skipping auto-suspend check", flush=True)
            self.write_next_poll(None)
            return CheckOutcome(state=None, poll_interval_seconds=None)

        if reading.state != "discharging":
            print(
                f"Battery is {reading.state} ({reading.percentage_int}%, "
                f"{_format_num(reading.energy_wh)} Wh), not hibernating",
                flush=True,
            )
            self.reset_discharge_cycle()
            on_mains = reading.mains_online or reading.state in (
                "charging",
                "fully-charged",
                "pending-charge",
            )
            _atomic_write(self.mains_state_file, "1\n" if on_mains else "0\n")
            return CheckOutcome(state=reading.state, poll_interval_seconds=None)

        prev_mains = _read_text_file(self.mains_state_file) == "1"
        _atomic_write(self.mains_state_file, "1\n" if reading.mains_online else "0\n")
        if reading.mains_online and not prev_mains:
            print(
                "AC mains connected during discharge; dismissing unplugged warnings",
                flush=True,
            )
            self.reset_discharge_cycle()
            _atomic_write(self.mains_state_file, "1\n")

        now = self.now()

        # Predictive drain model (calibrated % drain rate, sustained power, and profiler ETA).
        predicted_hibernate = False
        drain_per_min: float | None = None
        safety_minutes: float | None = None
        instant_w: float | None = None
        sustained_w: float | None = None
        sample_rate_pm: float | None = None
        sample_min_left: float | None = None

        if self.predictive_enable:
            sample_rate_pm, sample_min_left = self._update_discharge_samples(
                now, reading.percent_exact
            )
            instant_w, sustained_w = self._update_power_samples(
                now, reading.energy_rate_w
            )

            candidates: list[tuple[float, float | None]] = []
            if sample_min_left is not None:
                candidates.append((sample_min_left, sample_rate_pm))
            if not reading.mains_online:
                if (
                    sustained_w is not None
                    and sustained_w > 0
                    and reading.energy_wh is not None
                    and reading.energy_full_wh
                    and reading.energy_full_wh > 0
                ):
                    power_min_left = max(0.0, reading.energy_wh / sustained_w * 60.0)
                    power_rate_pm = (
                        (sustained_w / reading.energy_full_wh) * 100.0 / 60.0
                    )
                    candidates.append((power_min_left, power_rate_pm))
                if (
                    reading.time_to_empty_s is not None
                    and sustained_w is not None
                    and sustained_w > 0
                ):
                    prof_min = max(0.0, reading.time_to_empty_s / 60.0)
                    prof_rate = (
                        (reading.percent_exact / prof_min) if prof_min > 0.05 else None
                    )
                    candidates.append((prof_min, prof_rate))

            if candidates:
                safety_minutes, drain_per_min = min(candidates, key=lambda c: c[0])
                predicted_hibernate = (
                    safety_minutes <= self.predictive_hibernate_minutes
                )

        # Keep the shortest projection for safety. Show the same depletion ETA as Waybar.
        minutes_left = (
            reading.time_to_empty_s / 60.0
            if reading.time_to_empty_s is not None
            else safety_minutes
        )
        if safety_minutes is not None:
            rate = (
                f"Draining {drain_per_min:.2f}%/min. "
                if drain_per_min is not None
                else ""
            )
            print(
                f"{rate}Safety projection: {safety_minutes:.1f} min; "
                f"estimated time to empty: {minutes_left:.1f} min",
                flush=True,
            )

        last_action, last_action_time = self._read_last_action()
        prior_hibernate = last_action in ("hibernate", "critical")
        prior_deferred = last_action in ("inhibited", "failed")
        last_resume = self._read_last_resume()

        voltage_part = (
            f", {_format_compact(reading.voltage_v)} V"
            if reading.voltage_v is not None and reading.voltage_v > 0
            else ""
        )
        power_part = (
            f", {reading.energy_rate_w:.1f} W"
            if reading.energy_rate_w is not None and reading.energy_rate_w > 0
            else ""
        )
        raw_part = (
            f", raw {int(round(reading.raw_percentage))}%"
            if reading.raw_percentage is not None
            else ""
        )
        mains_part = ", mains: online" if reading.mains_online else ""
        emerg_part = (
            f", emergency={self.emergency_level}%"
            if self.emergency_level is not None
            else ""
        )
        print(
            f"Battery at {reading.percentage_int}% [{reading.source}] "
            f"({_format_num(reading.energy_wh)} Wh of "
            f"{_format_num(reading.energy_full_wh)} Wh{voltage_part}{power_part}{raw_part}), "
            f"capacity-level: {reading.capacity_level}, state: {reading.state}{mains_part}, "
            f"last action: {last_action}",
            flush=True,
        )
        print(
            f"Thresholds: hibernate={self.hibernate_level}%{emerg_part}",
            flush=True,
        )

        reserve = self._reserve_remaining(reading, now)
        # Standard percentage-level reminders (one per check, most urgent uncrossed level).
        notified_levels: set[int] = set()
        if self.notified_file.is_file():
            for tok in self.notified_file.read_text(encoding="utf-8").split():
                if tok.isdigit():
                    notified_levels.add(int(tok))

        notify_level: int | None = None
        if not reading.mains_online:
            for level in self.notification_levels:
                if reading.percentage_int <= level and level not in notified_levels:
                    notify_level = level

        if notify_level is not None and (reserve is None or reserve > 60):
            latest_state = self.current_state(reading)
            if latest_state != "discharging":
                print(
                    f"Battery is {latest_state}, cancelling discharge actions",
                    flush=True,
                )
                self.reset_discharge_cycle()
                _atomic_write(self.mains_state_file, "1\n")
                return CheckOutcome(state=latest_state, poll_interval_seconds=None)

            if not reading.mains_online and self.current_mains_online(reading):
                print(
                    "AC mains connected, cancelling discharge actions",
                    flush=True,
                )
                self.reset_discharge_cycle()
                _atomic_write(self.mains_state_file, "1\n")
                return CheckOutcome(
                    state=reading.state, poll_interval_seconds=self.poll_normal
                )

            # Avoid sending a duplicate banner in the same tick that the escalating
            # countdown notification fires at or below hibernateLevel.
            suppress_for_countdown = (
                reading.percentage_int <= self.hibernate_level
                and not prior_hibernate
                and self.countdown_enable
                and bool(self.countdown_steps)
            )
            if not suppress_for_countdown:
                print(
                    f"Battery crossed {notify_level}% threshold, sending notification",
                    flush=True,
                )
                if reading.percentage_int <= self.hibernate_level:
                    urgency = "critical"
                    if prior_hibernate:
                        message = (
                            f"Battery critically low at {reading.percentage_int}%! "
                            "System will hibernate again in a few minutes unless plugged in."
                        )
                    else:
                        message = (
                            f"Battery critically low at {reading.percentage_int}%! "
                            "System will hibernate immediately."
                        )
                else:
                    urgency = "normal"
                    message = (
                        f"Battery at {reading.percentage_int}%. Please plug in charger."
                    )

                self.send_notification("Low Battery", message, urgency)

            newly_marked = [
                level
                for level in self.notification_levels
                if reading.percentage_int <= level and level not in notified_levels
            ]
            if newly_marked:
                with self.notified_file.open("a", encoding="utf-8") as nf:
                    for level in newly_marked:
                        nf.write(f"{level}\n")

        # Determine active hibernate triggers.
        # While AC mains is online, transient hybrid-power dips do not trigger
        # unplugged level warnings; sustained net discharge on an undersized
        # adapter still acts via predictive drain or confirmed emergency drain.
        cap_lower = reading.capacity_level.lower()
        hibernate_by_level = (not reading.mains_online) and (
            cap_lower == "critical" or reading.percent_exact <= self.hibernate_level
        )
        hibernate_triggered = hibernate_by_level or predicted_hibernate

        emergency_triggered = False
        emergency_reason = ""
        if (
            self.emergency_level is not None
            and reading.percent_exact <= self.emergency_level
        ):
            on_ac_confirmed = (
                reading.percent_exact <= 1.0
                or (sample_rate_pm is not None and sample_rate_pm > 0)
                or (sustained_w is not None and sustained_w >= 15.0)
            )
            if not reading.mains_online or on_ac_confirmed:
                emergency_triggered = True
                emergency_reason = f"charge {reading.percentage_int}% <= emergency {self.emergency_level}%"

        if reserve is not None and reserve <= 0:
            emergency_triggered = True
            emergency_reason = "sustained low voltage and low charge under load"

        # Project seconds until preemptive hibernate using sustained & instantaneous rates.
        effective_watts: float | None = None
        if not reading.mains_online and sustained_w is not None and sustained_w > 0:
            effective_watts = sustained_w
        if drain_per_min is not None and drain_per_min > 0 and reading.energy_full_wh:
            sample_w = (drain_per_min / 100.0) * reading.energy_full_wh * 60.0
            if effective_watts is None or sample_w > effective_watts:
                effective_watts = sample_w

        def project_seconds(
            *, watts: float | None, pred_min_left: float | None
        ) -> float | None:
            candidates: list[float] = []
            if pred_min_left is not None:
                candidates.append(
                    max(0.0, (pred_min_left - self.predictive_hibernate_minutes) * 60.0)
                )
            if reading.mains_online:
                return min(candidates) if candidates else None
            if (
                watts is not None
                and watts > 0
                and reading.energy_full_wh
                and reading.energy_full_wh > 0
            ):
                pct_above_hib = max(0.0, reading.percent_exact - self.hibernate_level)
                wh_to_hib = reading.energy_full_wh * pct_above_hib / 100.0
                candidates.append(max(0.0, wh_to_hib / watts * 3600.0))
                if self.predictive_enable:
                    wh_to_empty = (
                        reading.energy_wh
                        if reading.energy_wh is not None
                        else reading.energy_full_wh * reading.percent_exact / 100.0
                    )
                    sec_to_empty = max(0.0, wh_to_empty / watts * 3600.0)
                    candidates.append(
                        max(
                            0.0, sec_to_empty - self.predictive_hibernate_minutes * 60.0
                        )
                    )
            elif reading.time_to_empty_s is not None and reading.percent_exact > 0:
                pct_above_hib = max(0.0, reading.percent_exact - self.hibernate_level)
                candidates.append(
                    max(
                        0.0,
                        reading.time_to_empty_s * pct_above_hib / reading.percent_exact,
                    )
                )
            return min(candidates) if candidates else None

        seconds_to_hibernate = project_seconds(
            watts=effective_watts, pred_min_left=safety_minutes
        )
        instant_seconds_to_hibernate = project_seconds(
            watts=instant_w, pred_min_left=None
        )

        # Check repeat cooldown after resuming while still at hibernate threshold.
        since = max(last_action_time, last_resume)
        in_cooldown = prior_hibernate and (int(now) - since) < self.repeat_seconds
        repeat_remaining = max(0.0, self.repeat_seconds - (now - since))

        def execute_hibernate(
            reason_log: str,
            *,
            fast_drain_notice: bool,
            ignore_inhibitors: bool = False,
        ) -> CheckOutcome:
            latest_state = self.current_state(reading)
            if latest_state != "discharging":
                print(
                    f"Battery is {latest_state}, cancelling discharge actions",
                    flush=True,
                )
                self.reset_discharge_cycle()
                _atomic_write(self.mains_state_file, "1\n")
                return CheckOutcome(state=latest_state, poll_interval_seconds=None)

            if not reading.mains_online and self.current_mains_online(reading):
                print(
                    "AC mains connected, cancelling discharge actions",
                    flush=True,
                )
                self.reset_discharge_cycle()
                _atomic_write(self.mains_state_file, "1\n")
                return CheckOutcome(
                    state=reading.state, poll_interval_seconds=self.poll_normal
                )

            if self._slept_since(check_started):
                print(
                    "System slept during this check; the next check decides with fresh data",
                    flush=True,
                )
                return CheckOutcome(
                    state=reading.state, poll_interval_seconds=self.poll_normal
                )

            print(reason_log, flush=True)
            cd_active = self.load_countdown()
            replace_id = (
                cd_active.notification_id
                if (cd_active and self.countdown_replace_previous)
                else None
            )
            if (
                fast_drain_notice
                and not prior_deferred
                and drain_per_min is not None
                and minutes_left is not None
            ):
                self.send_notification(
                    "Low Battery",
                    f"Battery at {reading.percentage_int}%, about {minutes_left:.1f} min to empty. "
                    "Hibernating now due to rapid discharge.",
                    "critical",
                )

            tone_proc: subprocess.Popen[str] | None = None
            if ignore_inhibitors:
                tone_proc = self.play_tone_async()
            elif not prior_deferred:
                self.play_tone()
            slept, blocked_by_inhibitor = self._do_sleep(
                reading, ignore_inhibitors=ignore_inhibitors
            )
            if tone_proc is not None:
                try:
                    tone_proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            self.clear_countdown()
            if slept:
                _atomic_write(self.state_file, f"hibernate {int(now)}\n")
            else:
                tag = "inhibited" if blocked_by_inhibitor else "failed"
                _atomic_write(self.state_file, f"{tag} {int(now)}\n")
                if blocked_by_inhibitor and last_action != "inhibited":
                    emerg_clause = (
                        f" or at {self.emergency_level}% emergency floor"
                        if self.emergency_level is not None
                        else ""
                    )
                    self.send_notification(
                        "Preemptive Hibernate Deferred",
                        f"Active sleep inhibitor blocked hibernation ({reading.percentage_int}%). "
                        f"Retrying periodically{emerg_clause}.",
                        "normal",
                        timeout_ms=15000,
                        replace_id=replace_id,
                    )
                elif not blocked_by_inhibitor and replace_id:
                    self.dismiss_notifications()
            self.write_next_poll(self.poll_normal)
            return CheckOutcome(
                state=reading.state,
                poll_interval_seconds=self.poll_normal,
                acted=True,
            )

        if reserve is not None and 0 < reserve <= 60 and not emergency_triggered:
            # Do not replace the critical warning with a longer normal countdown.
            cd = self.load_countdown()
            if not cd or cd.deadline is None or cd.deadline > now + reserve:
                self.write_next_poll(self.poll_elevated)
                return CheckOutcome(
                    state=reading.state, poll_interval_seconds=self.poll_elevated
                )

        # ---- Branch 1: Hibernate triggered ----
        if hibernate_triggered or emergency_triggered:
            if in_cooldown and not emergency_triggered:
                print(
                    f"Hibernate ran or system resumed {int(now) - since}s ago; "
                    f"repeating after {self.repeat_seconds}s",
                    flush=True,
                )
                cd = self.load_countdown()
                if self.countdown_enable and self.countdown_steps:
                    max_step = self.countdown_steps[0].seconds_before_action
                    if repeat_remaining <= max_step:
                        repeat_deadline = float(since + self.repeat_seconds)
                        skipped_steps = [
                            s.seconds_before_action
                            for s in self.countdown_steps
                            if s.seconds_before_action > self.repeat_seconds
                        ]
                        if cd is None:
                            cd = CountdownState(
                                reason="hibernate repeat",
                                started_at=float(since),
                                deadline=repeat_deadline,
                                fired_steps=skipped_steps,
                            )
                        else:
                            if cd.started_at is None:
                                cd.started_at = float(since)
                            if cd.deadline is None:
                                cd.deadline = repeat_deadline
                        cd.recovery_since = None
                        self._fire_countdown_step(
                            cd,
                            repeat_remaining,
                            reading=reading,
                            minutes_left=minutes_left,
                            now=now,
                        )
                        self.save_countdown(cd)
                poll_sec = self._compute_poll_interval(
                    seconds_to_hibernate=repeat_remaining,
                    instant_seconds_to_hibernate=repeat_remaining,
                    countdown_active=cd is not None,
                    hibernate_triggered=False,
                    reading=reading,
                )
                self.write_next_poll(poll_sec)
                return CheckOutcome(state=reading.state, poll_interval_seconds=poll_sec)

            if prior_deferred and not emergency_triggered:
                deferred_elapsed = int(now) - last_action_time
                if deferred_elapsed < self.repeat_seconds:
                    print(
                        f"Hibernation deferred ({last_action}) {deferred_elapsed}s ago; "
                        f"retrying after {self.repeat_seconds}s",
                        flush=True,
                    )
                    self.write_next_poll(self.poll_normal)
                    return CheckOutcome(
                        state=reading.state,
                        poll_interval_seconds=self.poll_normal,
                    )
                return execute_hibernate(
                    f"Retrying deferred preemptive hibernate ({last_action} {deferred_elapsed}s ago)",
                    fast_drain_notice=False,
                )

            if emergency_triggered:
                cd = self.load_countdown()
                replace_id = (
                    cd.notification_id
                    if (cd and self.countdown_replace_previous)
                    else None
                )
                self.send_notification(
                    "Emergency Hibernate Now",
                    f"Battery reached emergency floor ({emergency_reason}). "
                    "Hibernating immediately to preserve your session.",
                    "critical",
                    timeout_ms=0,
                    replace_id=replace_id,
                )
                return execute_hibernate(
                    f"Emergency battery floor reached ({emergency_reason}), hibernating immediately",
                    fast_drain_notice=False,
                    ignore_inhibitors=True,
                )

            if hibernate_by_level:
                reason_log = (
                    f"Battery critical (capacity-level={reading.capacity_level} or "
                    f"{reading.percentage_int}% <= {self.hibernate_level}%), hibernating"
                )
                short_reason = "low battery"
            else:
                reason_log = (
                    f"Battery draining at {drain_per_min or 0.0:.2f}%/min, "
                    f"safety projection {safety_minutes:.1f} min, hibernating"
                )
                short_reason = "rapid battery drain"

            if not self.countdown_enable or not self.countdown_steps:
                return execute_hibernate(
                    reason_log,
                    fast_drain_notice=(not hibernate_by_level),
                )

            latest_state = self.current_state(reading)
            if latest_state != "discharging":
                print(
                    f"Battery is {latest_state}, cancelling discharge actions",
                    flush=True,
                )
                self.reset_discharge_cycle()
                _atomic_write(self.mains_state_file, "1\n")
                return CheckOutcome(state=latest_state, poll_interval_seconds=None)

            if not reading.mains_online and self.current_mains_online(reading):
                print(
                    "AC mains connected, cancelling discharge actions",
                    flush=True,
                )
                self.reset_discharge_cycle()
                _atomic_write(self.mains_state_file, "1\n")
                return CheckOutcome(
                    state=reading.state, poll_interval_seconds=self.poll_normal
                )

            cd = self.load_countdown() or CountdownState(
                reason=short_reason, started_at=now
            )
            if cd.started_at is None:
                cd.started_at = now
            cd.reason = short_reason
            cd.recovery_since = None
            deadline = self._arm_deadline(cd, now)
            remaining = max(0.0, deadline - now)

            self._fire_countdown_step(
                cd,
                remaining,
                reading=reading,
                minutes_left=minutes_left,
                now=now,
            )

            if remaining <= 0.0:
                return execute_hibernate(reason_log, fast_drain_notice=False)

            self.save_countdown(cd)
            print(
                f"Preemptive hibernate countdown active ({short_reason}): "
                f"{remaining:.0f}s remaining",
                flush=True,
            )
            self.write_next_poll(self.poll_countdown)
            return CheckOutcome(
                state=reading.state, poll_interval_seconds=self.poll_countdown
            )

        # ---- Branch 2: Above hibernate threshold (approaching or healthy) ----
        if cap_lower != "critical" and last_action:
            print(
                f"Battery recovered (capacity-level={reading.capacity_level}), clearing state",
                flush=True,
            )
            try:
                self.state_file.unlink()
            except FileNotFoundError:
                pass
            self.dismiss_notifications()

        cd = self.load_countdown()
        if self.countdown_enable and self.countdown_steps:
            max_step = self.countdown_steps[0].seconds_before_action
            cancel_threshold = (
                self.countdown_lead_seconds + self.countdown_cancel_hysteresis
            )

            if seconds_to_hibernate is not None and seconds_to_hibernate <= max_step:
                latest_state = self.current_state(reading)
                if latest_state != "discharging":
                    print(
                        f"Battery is {latest_state}, cancelling discharge actions",
                        flush=True,
                    )
                    self.reset_discharge_cycle()
                    return CheckOutcome(state=latest_state, poll_interval_seconds=None)

                if cd is None:
                    cd = CountdownState(reason="projected drain", started_at=now)
                else:
                    if cd.started_at is None:
                        cd.started_at = now
                    cd.deadline = None
                cd.recovery_since = None
                effective_remaining = seconds_to_hibernate
                if self.countdown_lead_seconds > 0:
                    min_remaining = max(
                        0.0, (cd.started_at + self.countdown_lead_seconds) - now
                    )
                    effective_remaining = max(effective_remaining, min_remaining)
                self._fire_countdown_step(
                    cd,
                    effective_remaining,
                    reading=reading,
                    minutes_left=minutes_left,
                    now=now,
                )
                self.save_countdown(cd)
            elif cd is not None:
                cd.deadline = None
                recovered = (
                    seconds_to_hibernate is None
                    or seconds_to_hibernate > cancel_threshold
                )
                if recovered:
                    if cd.recovery_since is None:
                        cd.recovery_since = now
                        self.save_countdown(cd)
                    elif (now - cd.recovery_since) >= self.countdown_cancel_confirm:
                        print(
                            "Battery drain recovered; cancelling preemptive hibernate countdown",
                            flush=True,
                        )
                        replace_id = (
                            cd.notification_id
                            if self.countdown_replace_previous
                            else None
                        )
                        self.clear_countdown()
                        cd = None
                        if self.countdown_notify_on_cancel:
                            self.send_notification(
                                "Preemptive Hibernate Cancelled",
                                f"Battery drain stabilized ({reading.percentage_int}%, "
                                f"{_format_num(reading.energy_wh, 1)} Wh). Session will stay awake.",
                                "low",
                                timeout_ms=5000,
                                replace_id=replace_id,
                            )
                        else:
                            self.dismiss_notifications()
                else:
                    cd.recovery_since = None
                    self.save_countdown(cd)

        poll_sec = self._compute_poll_interval(
            seconds_to_hibernate=seconds_to_hibernate,
            instant_seconds_to_hibernate=instant_seconds_to_hibernate,
            countdown_active=cd is not None,
            hibernate_triggered=False,
            reading=reading,
        )
        self.write_next_poll(poll_sec)
        return CheckOutcome(state=reading.state, poll_interval_seconds=poll_sec)

    def handle_power_state_event(
        self, *, run_check_inline: bool = False
    ) -> CheckOutcome:
        """Handle a UPower device-changed event."""
        reading = self.read_battery()
        if reading is None:
            return CheckOutcome(state=None, poll_interval_seconds=None)

        previous_state = _read_text_file(self.power_state_file) or ""
        state_key = (
            "discharging-ac"
            if (reading.state == "discharging" and reading.mains_online)
            else reading.state
        )
        if state_key != previous_state:
            _atomic_write(self.power_state_file, f"{state_key}\n")

        if reading.state == "discharging":
            trigger_file = Path(f"{self.power_state_file}.last-check")
            now = int(self.now())
            last_check_raw = _read_text_file(trigger_file)
            last_check = (
                int(last_check_raw)
                if (last_check_raw and last_check_raw.isdigit())
                else 0
            )

            adaptive_poll = self.read_next_poll()
            min_spacing = self.event_check_interval_seconds
            if adaptive_poll is not None and adaptive_poll < min_spacing:
                min_spacing = adaptive_poll

            if state_key != previous_state or (now - last_check) >= min_spacing:
                _atomic_write(trigger_file, f"{now}\n")
                if run_check_inline:
                    return self.check_once()
                self._run(
                    [
                        self.systemctl_bin,
                        "start",
                        "--no-block",
                        "auto-suspend-check.service",
                    ]
                )
                return CheckOutcome(
                    state=reading.state,
                    poll_interval_seconds=adaptive_poll or self.poll_normal,
                    checked=True,
                )
            return CheckOutcome(
                state=reading.state,
                poll_interval_seconds=adaptive_poll or self.poll_normal,
                checked=False,
            )

        if reading.state == previous_state:
            return CheckOutcome(state=reading.state, poll_interval_seconds=None)

        self._run([self.systemctl_bin, "stop", "auto-suspend-check.service"])
        self.dismiss_notifications()
        for path in (
            self.state_file,
            self.notified_file,
        ):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        self._clear_runtime_tracking()
        print(
            f"Battery is {reading.state}; cancelled discharge actions and dismissed warnings",
            flush=True,
        )
        return CheckOutcome(state=reading.state, poll_interval_seconds=None)

    def run_monitor(self, max_iterations: int | None = None) -> int:
        """Long-running adaptive power monitor driven by upower --monitor + adaptive timer."""
        try:
            self.power_state_file.unlink()
        except FileNotFoundError:
            pass

        proc = subprocess.Popen(
            [self.upower_bin, "--monitor"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        os.set_blocking(proc.stdout.fileno(), False)

        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ)

        try:
            outcome = self.handle_power_state_event(run_check_inline=True)
            last_check_mono = time.monotonic()
            iterations = 0
            buf = ""

            while True:
                if max_iterations is not None and iterations >= max_iterations:
                    return 0

                if outcome.state == "discharging":
                    interval = float(outcome.poll_interval_seconds or self.poll_normal)
                    elapsed = time.monotonic() - last_check_mono
                    timeout: float | None = max(0.1, interval - elapsed)
                else:
                    timeout = None

                events = sel.select(timeout=timeout)
                iterations += 1

                if not events:
                    outcome = self.check_once()
                    last_check_mono = time.monotonic()
                    if outcome.state and outcome.state != "discharging":
                        _atomic_write(self.power_state_file, f"{outcome.state}\n")
                    continue

                chunk = proc.stdout.read()
                if not chunk:
                    if proc.poll() is not None:
                        return proc.returncode or 1
                    continue

                buf += chunk
                lines = buf.splitlines(keepends=True)
                if lines and not lines[-1].endswith("\n"):
                    buf = lines.pop()
                else:
                    buf = ""

                device_changed = any("device changed:" in line for line in lines)
                if device_changed:
                    new_outcome = self.handle_power_state_event(run_check_inline=True)
                    outcome = new_outcome
                    if new_outcome.checked:
                        last_check_mono = time.monotonic()
        finally:
            sel.close()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Adaptive battery preemptive hibernate controller"
    )
    parser.add_argument(
        "--mode",
        choices=("check", "handle-power-state", "monitor"),
        required=True,
    )
    parser.add_argument(
        "--config", required=True, help="Path to JSON configuration file"
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Optional iteration cap for monitor mode (used in tests)",
    )
    args = parser.parse_args(argv[1:])

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    controller = AutoSuspendController(config)

    if args.mode == "check":
        controller.check_once()
        return 0
    if args.mode == "handle-power-state":
        controller.handle_power_state_event(run_check_inline=False)
        return 0
    return controller.run_monitor(max_iterations=args.max_iterations)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
