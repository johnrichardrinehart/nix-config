#!/usr/bin/env python3
"""Adaptive battery profiling daemon and calibrated percentage estimator.

Continuously samples battery electrical state and host load into SQLite, fits a
recency-weighted per-battery electrochemical/thermal profile (OCV curve, internal
resistance, cutoff voltage, deliverable full energy, load-to-power correlation,
and CC-CV charging taper curve), and publishes calibrated effective percentage:
  - 0%: battery expected to cut off under current load (1% -> 0% transition)
  - 100%: no more energy can be delivered (charging current reaches 0)
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import math
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_STATE_DIR = pathlib.Path("/var/lib/battery-profile")
DEFAULT_RUNTIME_DIR = pathlib.Path("/run/battery-profile")
DEFAULT_POWER_SUPPLY_ROOT = pathlib.Path("/sys/class/power_supply")
DEFAULT_POWERCAP_ROOT = pathlib.Path("/sys/class/powercap")
DEFAULT_HIBERNATE_ENERGY_PATH = pathlib.Path(
    "/sys/devices/platform/hibernate_energy/last_record"
)
DEFAULT_UPOWER_DIR = pathlib.Path("/var/lib/upower")
DEFAULT_RETENTION_DAYS = 90
HALF_LIFE_DAYS = 14.0
MIN_RATE_WATTS = 0.5
DEFAULT_PSYS_POWER_SCALE = 1.15

# Standard Li-ion per-cell OCV(q) fallback curve (V per series cell).
DEFAULT_CELL_OCV_CURVE: tuple[tuple[float, float], ...] = (
    (0.00, 3.00),
    (0.05, 3.45),
    (0.10, 3.60),
    (0.20, 3.70),
    (0.40, 3.79),
    (0.60, 3.89),
    (0.80, 4.02),
    (0.95, 4.15),
    (1.00, 4.20),
)


@dataclass(frozen=True)
class RawBatterySample:
    """Instantaneous measurements from sysfs and /proc."""

    ts: float
    boot_id: str
    battery_id: str
    device_name: str
    manufacturer: str
    model_name: str
    serial_number: str
    status: str
    capacity_level: str
    energy_wh: float
    full_wh: float
    design_wh: float | None
    voltage_v: float | None
    voltage_design_v: float | None
    current_a: float | None
    power_w: float | None
    raw_pct: float
    cycle_count: int | None
    cpu_util: float | None
    load_1m: float | None
    temp_c: float | None
    mains_online: bool = False
    psys_power_w: float | None = None


@dataclass(frozen=True)
class LearnedBatteryModel:
    """Recency-weighted parameters fitted for one physical battery."""

    battery_id: str
    cell_count: int
    r_int_ohm: float
    v_cutoff_v: float
    v_ocv_full_v: float
    v_chg_max_v: float
    i_term_a: float
    effective_full_wh: float | None
    typical_power_w: float
    hibernate_duration_s: float
    hibernate_energy_wh: float
    ocv_curve: list[list[float]]
    charge_power_bins: list[list[float]]
    discharge_wh_scale_bins: list[list[float]]
    charge_wh_scale_bins: list[list[float]]
    load_power_intercept_w: float | None
    load_power_cpu_slope_w: float | None
    sample_count: int
    discharge_sample_count: int
    charge_sample_count: int
    cutoff_events: int
    charge_complete_events: int
    confidence: str
    r_int_bins: list[list[float]] = field(default_factory=list)
    psys_power_scale: float | None = None
    last_hibernate: dict[str, Any] | None = None


def _read_text(path: pathlib.Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _read_int(path: pathlib.Path) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def read_boot_id(
    path: pathlib.Path = pathlib.Path("/proc/sys/kernel/random/boot_id"),
) -> str:
    return _read_text(path) or "unknown"


def read_load_1m(path: pathlib.Path = pathlib.Path("/proc/loadavg")) -> float | None:
    raw = _read_text(path)
    if not raw:
        return None
    try:
        return float(raw.split()[0])
    except (IndexError, ValueError):
        return None


def read_cpu_ticks(
    path: pathlib.Path = pathlib.Path("/proc/stat"),
) -> tuple[int, int] | None:
    raw = _read_text(path)
    if not raw:
        return None
    for line in raw.splitlines():
        if line.startswith("cpu "):
            parts = line.split()[1:]
            try:
                nums = [int(x) for x in parts[:8]]
            except ValueError:
                return None
            if len(nums) < 4:
                return None
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            return (idle, total)
    return None


def compute_cpu_util(
    prev: tuple[int, int] | None, cur: tuple[int, int] | None
) -> float | None:
    if prev is None or cur is None:
        return None
    d_total = cur[1] - prev[1]
    d_idle = cur[0] - prev[0]
    if d_total <= 0:
        return None
    busy = max(0, d_total - max(0, d_idle))
    return max(0.0, min(100.0, 100.0 * busy / d_total))


def find_battery_dir(
    power_supply_root: pathlib.Path = DEFAULT_POWER_SUPPLY_ROOT,
    battery_name: str | None = None,
) -> pathlib.Path | None:
    """Return sysfs directory for the requested or auto-detected system battery."""
    if battery_name:
        candidate = power_supply_root / battery_name
        return candidate if candidate.is_dir() else None

    if not power_supply_root.is_dir():
        return None

    candidates: list[pathlib.Path] = []
    for entry in power_supply_root.iterdir():
        if not entry.is_dir():
            continue
        if _read_text(entry / "type") != "Battery":
            continue
        if _read_text(entry / "scope") == "Device":
            continue
        if _read_int(entry / "present") == 0:
            continue
        candidates.append(entry)

    if not candidates:
        return None
    candidates.sort(key=lambda p: (0 if p.name.startswith("BAT") else 1, p.name))
    return candidates[0]


CHARGE_ZERO_CURRENT_A = 0.05


def is_mains_online(
    power_supply_root: pathlib.Path = DEFAULT_POWER_SUPPLY_ROOT,
) -> bool:
    """Return True if any Mains power supply under power_supply_root is online."""
    if not power_supply_root.is_dir():
        return False
    for entry in power_supply_root.iterdir():
        if not entry.is_dir():
            continue
        if _read_text(entry / "type") == "Mains" and _read_int(entry / "online") == 1:
            return True
    return False


def make_battery_id(
    manufacturer: str, model_name: str, serial_number: str, device_name: str
) -> str:
    parts = [p.strip() for p in (manufacturer, model_name, serial_number) if p.strip()]
    base = "-".join(parts) if parts else device_name
    return re.sub(r"[^A-Za-z0-9._-]+", "_", base)


def read_psys_energy_uj(
    powercap_root: pathlib.Path = DEFAULT_POWERCAP_ROOT,
) -> tuple[int, int] | None:
    """Read Intel RAPL psys total platform energy counter (energy_uj, max_range_uj)."""
    if not powercap_root.is_dir():
        return None
    for entry in sorted(powercap_root.iterdir()):
        if not entry.is_dir() or not entry.name.startswith("intel-rapl"):
            continue
        if _read_text(entry / "name") != "psys":
            continue
        energy_uj = _read_int(entry / "energy_uj")
        max_uj = _read_int(entry / "max_energy_range_uj")
        if energy_uj is not None and max_uj is not None and max_uj > 0:
            return (energy_uj, max_uj)
    return None


def compute_psys_power_w(
    prev: tuple[float, int, int] | None,
    cur: tuple[float, int, int] | None,
) -> float | None:
    """Compute average whole-platform power (W) between two RAPL psys readings."""
    if prev is None or cur is None:
        return None
    t0, e0, max0 = prev
    t1, e1, _ = cur
    dt_s = t1 - t0
    if dt_s <= 0.05 or dt_s > 120.0:
        return None
    delta_uj = e1 - e0
    if delta_uj < 0:
        if max0 <= 0:
            return None
        delta_uj += max0
    power_w = (delta_uj / 1_000_000.0) / dt_s
    if power_w <= 0.0 or power_w > 300.0:
        return None
    return power_w


def read_kernel_hibernate_record(
    path: pathlib.Path = DEFAULT_HIBERNATE_ENERGY_PATH,
) -> dict[str, Any] | None:
    """Read the pre-poweroff record exposed by the hibernate_energy kernel module."""
    raw = _read_text(path)
    if not raw:
        return None
    int_keys = {
        "version",
        "prepare_wall_ns",
        "poweroff_wall_ns",
        "total_ms",
        "prealloc_ms",
        "write_ms",
        "psys_valid",
        "psys_total_uj",
        "psys_write_uj",
        "pkg_valid",
        "pkg_total_uj",
        "pkg_write_uj",
        "bat_valid",
        "bat_start_uwh",
        "bat_end_uwh",
        "bat_delta_uwh",
        "bat_start_uv",
        "bat_end_uv",
        "ac_valid",
        "ac_online_start",
        "ac_online_end",
    }
    rec: dict[str, Any] = {}
    for line in raw.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "empty" and v == "1":
            return None
        if k in int_keys:
            try:
                rec[k] = int(v)
            except ValueError:
                return None
        else:
            rec[k] = v
    if rec.get("version") != 1 or "prepare_wall_ns" not in rec:
        return None
    return rec


def read_raw_sample(
    bat_dir: pathlib.Path,
    *,
    now: float | None = None,
    boot_id: str | None = None,
    cpu_util: float | None = None,
    load_1m: float | None = None,
    psys_power_w: float | None = None,
) -> RawBatterySample | None:
    """Read raw battery telemetry from a sysfs battery directory."""
    ts = time.time() if now is None else now
    status = _read_text(bat_dir / "status") or "Unknown"
    capacity_level = _read_text(bat_dir / "capacity_level") or "Normal"
    manufacturer = _read_text(bat_dir / "manufacturer") or ""
    model_name = _read_text(bat_dir / "model_name") or ""
    serial_number = _read_text(bat_dir / "serial_number") or ""
    battery_id = make_battery_id(manufacturer, model_name, serial_number, bat_dir.name)

    voltage_uv = _read_int(bat_dir / "voltage_now")
    voltage_v = (
        voltage_uv / 1_000_000.0 if voltage_uv is not None and voltage_uv > 0 else None
    )
    voltage_design_uv = _read_int(bat_dir / "voltage_min_design")
    voltage_design_v = (
        voltage_design_uv / 1_000_000.0
        if voltage_design_uv is not None and voltage_design_uv > 0
        else None
    )

    energy_now = _read_int(bat_dir / "energy_now")
    energy_full = _read_int(bat_dir / "energy_full")
    energy_design = _read_int(bat_dir / "energy_full_design")
    if energy_now is not None and energy_full is not None and energy_full > 0:
        energy_wh = max(0.0, energy_now / 1_000_000.0)
        full_wh = energy_full / 1_000_000.0
        design_wh = (
            energy_design / 1_000_000.0
            if energy_design is not None and energy_design > 0
            else None
        )
    else:
        charge_now = _read_int(bat_dir / "charge_now")
        charge_full = _read_int(bat_dir / "charge_full")
        charge_design = _read_int(bat_dir / "charge_full_design")
        if charge_now is None or charge_full is None or charge_full <= 0:
            return None
        v_nom = voltage_design_v or voltage_v
        if v_nom is None or v_nom <= 0:
            return None
        energy_wh = max(0.0, (charge_now / 1_000_000.0) * v_nom)
        full_wh = (charge_full / 1_000_000.0) * v_nom
        design_wh = (
            (charge_design / 1_000_000.0) * v_nom
            if charge_design is not None and charge_design > 0
            else None
        )

    current_ua = _read_int(bat_dir / "current_now")
    current_a = abs(current_ua) / 1_000_000.0 if current_ua is not None else None
    power_uw = _read_int(bat_dir / "power_now")
    if power_uw is not None:
        power_w: float | None = abs(power_uw) / 1_000_000.0
        if current_a is None and voltage_v is not None and voltage_v > 0:
            current_a = power_w / voltage_v
    elif current_a is not None and voltage_v is not None:
        power_w = current_a * voltage_v
    else:
        power_w = None

    raw_cap = _read_int(bat_dir / "capacity")
    if raw_cap is not None:
        raw_pct = float(max(0, min(100, raw_cap)))
    else:
        raw_pct = max(0.0, min(100.0, 100.0 * energy_wh / full_wh))

    temp_raw = _read_int(bat_dir / "temp")
    temp_c = temp_raw / 10.0 if temp_raw is not None else None
    mains_online = is_mains_online(bat_dir.parent)
    # Some ACPI EC firmwares report "Discharging" once firmware capacity hits
    # 99-100% even while mains power is online and low-rate CV trickle current
    # is still entering the battery at charging voltage. Distinguish that from
    # real hybrid-power discharge on an undersized charger using voltage above
    # nominal (1.08 * V_design, valid for both 3.7 V and 3.85 V Li-ion cells)
    # and low trickle power.
    charging_rail_v = (
        1.08 * voltage_design_v
        if voltage_design_v is not None and voltage_design_v > 0
        else 4.15 * infer_cell_count(voltage_design_v, voltage_v)
    )
    if (
        status == "Discharging"
        and raw_pct >= 98.0
        and voltage_v is not None
        and voltage_v >= charging_rail_v
        and (power_w is None or power_w <= max(5.0, 0.25 * full_wh))
        and mains_online
    ):
        status = (
            "Full"
            if (current_a is not None and current_a <= CHARGE_ZERO_CURRENT_A)
            else "Charging"
        )
    return RawBatterySample(
        ts=ts,
        boot_id=boot_id if boot_id is not None else read_boot_id(),
        battery_id=battery_id,
        device_name=bat_dir.name,
        manufacturer=manufacturer,
        model_name=model_name,
        serial_number=serial_number,
        status=status,
        capacity_level=capacity_level,
        energy_wh=energy_wh,
        full_wh=full_wh,
        design_wh=design_wh,
        voltage_v=voltage_v,
        voltage_design_v=voltage_design_v,
        current_a=current_a,
        power_w=power_w,
        raw_pct=raw_pct,
        cycle_count=_read_int(bat_dir / "cycle_count"),
        cpu_util=cpu_util,
        load_1m=load_1m,
        temp_c=temp_c,
        mains_online=mains_online,
        psys_power_w=psys_power_w,
    )


def infer_cell_count(
    voltage_design_v: float | None, observed_max_v: float | None = None
) -> int:
    """Infer series cell count (e.g. 2S/3S/4S) from nominal design or peak voltage."""
    if voltage_design_v is not None and voltage_design_v > 2.5:
        return max(1, min(8, round(voltage_design_v / 3.85)))
    if observed_max_v is not None and observed_max_v > 2.5:
        return max(1, min(8, round(observed_max_v / 4.25)))
    return 4


def _decay_weight(
    ts: float, now: float, half_life_days: float = HALF_LIFE_DAYS
) -> float:
    age_days = max(0.0, (now - ts) / 86400.0)
    return 0.5 ** (age_days / half_life_days)


def _weighted_median(items: list[tuple[float, float]]) -> float:
    """Compute weighted median of (value, weight) pairs."""
    if not items:
        return 0.0
    ordered = sorted(items, key=lambda x: x[0])
    total_w = sum(w for _, w in ordered)
    if total_w <= 0:
        return ordered[len(ordered) // 2][0]
    acc = 0.0
    half = total_w / 2.0
    for val, w in ordered:
        acc += w
        if acc >= half:
            return val
    return ordered[-1][0]


def _weighted_quantile(items: list[tuple[float, float]], q: float) -> float:
    if not items:
        return 0.0
    ordered = sorted(items, key=lambda x: x[0])
    total_w = sum(w for _, w in ordered)
    if total_w <= 0:
        idx = max(0, min(len(ordered) - 1, int(q * (len(ordered) - 1))))
        return ordered[idx][0]
    target = max(0.0, min(1.0, q)) * total_w
    acc = 0.0
    for val, w in ordered:
        acc += w
        if acc >= target:
            return val
    return ordered[-1][0]


def _interp_curve(curve: list[list[float]], x: float) -> float:
    """Evaluate a piecewise-linear curve [(x, y), ...] with endpoint clamping."""
    if not curve:
        return 0.0
    if x <= curve[0][0]:
        return curve[0][1]
    if x >= curve[-1][0]:
        return curve[-1][1]
    for idx in range(len(curve) - 1):
        x0, y0 = curve[idx]
        x1, y1 = curve[idx + 1]
        if x0 <= x <= x1:
            if x1 <= x0:
                return y0
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return curve[-1][1]


def _r_int_at(r_int_bins: list[list[float]], q: float, fallback: float) -> float:
    """Return learned internal resistance (ohm) at charge fraction q."""
    if not r_int_bins:
        return fallback
    return _interp_curve(r_int_bins, max(0.0, min(1.0, q)))


def _find_voltage_cutoff_soc(
    ocv_curve: list[list[float]],
    r_int_bins: list[list[float]],
    fallback_r_int: float,
    v_cutoff_v: float,
    i_load: float,
) -> float:
    """Find the highest SoC where OCV(q) - i_load * R_int(q) <= v_cutoff_v."""
    if not ocv_curve:
        return 0.0
    if not r_int_bins:
        return _invert_curve(ocv_curve, v_cutoff_v + i_load * fallback_r_int)
    qs = sorted(
        {0.0, 1.0}
        | {float(p[0]) for p in ocv_curve}
        | {float(p[0]) for p in r_int_bins}
    )
    loaded = [
        (
            q,
            _interp_curve(ocv_curve, q)
            - i_load * _r_int_at(r_int_bins, q, fallback_r_int),
        )
        for q in qs
    ]
    if loaded[-1][1] <= v_cutoff_v:
        return 1.0
    if all(v > v_cutoff_v for _, v in loaded):
        return 0.0
    for idx in range(len(loaded) - 2, -1, -1):
        q0, v0 = loaded[idx]
        q1, v1 = loaded[idx + 1]
        if v0 <= v_cutoff_v < v1:
            return q0 + (q1 - q0) * (v_cutoff_v - v0) / (v1 - v0)
    return 0.0


def _invert_curve(curve: list[list[float]], y_target: float) -> float:
    """Invert a monotonically increasing piecewise-linear curve [(x, y), ...]."""
    if not curve:
        return 0.0
    if y_target <= curve[0][1]:
        return curve[0][0]
    if y_target >= curve[-1][1]:
        return curve[-1][0]
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if y0 <= y_target <= y1:
            if y1 <= y0:
                return x1
            return x0 + (x1 - x0) * (y_target - y0) / (y1 - y0)
    return curve[-1][0]


def _atomic_write_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


class BatteryHistoryStore:
    """SQLite persistence layer for rolling battery samples and lifecycle events."""

    def __init__(self, db_path: pathlib.Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                boot_id TEXT NOT NULL,
                battery_id TEXT NOT NULL,
                status TEXT NOT NULL,
                energy_wh REAL NOT NULL,
                full_wh REAL NOT NULL,
                design_wh REAL,
                voltage_v REAL,
                current_a REAL,
                power_w REAL,
                raw_pct REAL NOT NULL,
                cpu_util REAL,
                load_1m REAL,
                temp_c REAL
            );
            CREATE INDEX IF NOT EXISTS idx_samples_bat_ts
                ON samples(battery_id, ts);
            CREATE INDEX IF NOT EXISTS idx_samples_boot_ts
                ON samples(boot_id, ts);

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                boot_id TEXT NOT NULL,
                battery_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                energy_wh REAL,
                full_wh REAL,
                voltage_v REAL,
                current_a REAL,
                power_w REAL,
                duration_s REAL,
                meta_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_events_bat_kind_ts
                ON events(battery_id, kind, ts);

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(samples)").fetchall()
        }
        if "psys_power_w" not in cols:
            self.conn.execute("ALTER TABLE samples ADD COLUMN psys_power_w REAL")
        if "mains_online" not in cols:
            self.conn.execute("ALTER TABLE samples ADD COLUMN mains_online INTEGER")
        self.conn.commit()

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def insert_sample(self, sample: RawBatterySample) -> None:
        self.conn.execute(
            """
            INSERT INTO samples (
                ts, boot_id, battery_id, status, energy_wh, full_wh, design_wh,
                voltage_v, current_a, power_w, raw_pct, cpu_util, load_1m, temp_c,
                psys_power_w, mains_online
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sample.ts,
                sample.boot_id,
                sample.battery_id,
                sample.status,
                sample.energy_wh,
                sample.full_wh,
                sample.design_wh,
                sample.voltage_v,
                sample.current_a,
                sample.power_w,
                sample.raw_pct,
                sample.cpu_util,
                sample.load_1m,
                sample.temp_c,
                sample.psys_power_w,
                1 if sample.mains_online else 0,
            ),
        )
        self.conn.commit()

    def insert_event(
        self,
        *,
        ts: float,
        boot_id: str,
        battery_id: str,
        kind: str,
        energy_wh: float | None = None,
        full_wh: float | None = None,
        voltage_v: float | None = None,
        current_a: float | None = None,
        power_w: float | None = None,
        duration_s: float | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO events (
                ts, boot_id, battery_id, kind, energy_wh, full_wh,
                voltage_v, current_a, power_w, duration_s, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                boot_id,
                battery_id,
                kind,
                energy_wh,
                full_wh,
                voltage_v,
                current_a,
                power_w,
                duration_s,
                json.dumps(meta) if meta else None,
            ),
        )
        self.conn.commit()

    def count_samples(self, battery_id: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM samples WHERE battery_id = ?", (battery_id,)
        ).fetchone()
        return int(row["c"]) if row else 0

    def prune(self, now: float, retention_days: int = DEFAULT_RETENTION_DAYS) -> None:
        cutoff_samples = now - retention_days * 86400.0
        cutoff_events = now - max(retention_days, 365) * 86400.0
        self.conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff_samples,))
        self.conn.execute("DELETE FROM events WHERE ts < ?", (cutoff_events,))
        self.conn.commit()

    def fetch_samples(self, battery_id: str, since_ts: float) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT ts, status, energy_wh, full_wh, design_wh, voltage_v,
                       current_a, power_w, raw_pct, cpu_util, load_1m, temp_c,
                       psys_power_w, mains_online
                FROM samples
                WHERE battery_id = ? AND ts >= ?
                ORDER BY ts ASC
                """,
                (battery_id, since_ts),
            ).fetchall()
        )

    def fetch_events(
        self, battery_id: str, kind: str | None = None, since_ts: float = 0.0
    ) -> list[sqlite3.Row]:
        if kind is None:
            return list(
                self.conn.execute(
                    """
                    SELECT ts, boot_id, kind, energy_wh, full_wh, voltage_v,
                           current_a, power_w, duration_s, meta_json
                    FROM events
                    WHERE battery_id = ? AND ts >= ?
                    ORDER BY ts ASC
                    """,
                    (battery_id, since_ts),
                ).fetchall()
            )
        return list(
            self.conn.execute(
                """
                SELECT ts, boot_id, kind, energy_wh, full_wh, voltage_v,
                       current_a, power_w, duration_s, meta_json
                FROM events
                WHERE battery_id = ? AND kind = ? AND ts >= ?
                ORDER BY ts ASC
                """,
                (battery_id, kind, since_ts),
            ).fetchall()
        )

    def detect_previous_boot_cutoff(
        self,
        battery_id: str,
        current_boot_id: str,
        *,
        hibernate_energy_path: pathlib.Path | None = None,
    ) -> bool:
        """Detect if the preceding boot ended uncleanly while discharging."""
        prev_boot = self.get_meta(f"last_boot_id:{battery_id}")
        self.set_meta(f"last_boot_id:{battery_id}", current_boot_id)
        if not prev_boot or prev_boot == current_boot_id:
            return False

        last_sample = self.conn.execute(
            """
            SELECT ts, status, energy_wh, full_wh, voltage_v, current_a, power_w
            FROM samples
            WHERE battery_id = ? AND boot_id = ?
            ORDER BY ts DESC
            LIMIT 1
            """,
            (battery_id, prev_boot),
        ).fetchone()
        last_clean = self.conn.execute(
            """
            SELECT ts, kind FROM events
            WHERE battery_id = ? AND boot_id = ?
              AND kind IN ('clean_shutdown', 'hibernate_complete', 'suspend_complete')
            ORDER BY ts DESC
            LIMIT 1
            """,
            (battery_id, prev_boot),
        ).fetchone()
        last_hib_start = self.conn.execute(
            """
            SELECT ts, energy_wh, full_wh, voltage_v, current_a, power_w, meta_json
            FROM events
            WHERE battery_id = ? AND boot_id = ?
              AND kind = 'hibernate_start'
            ORDER BY ts DESC
            LIMIT 1
            """,
            (battery_id, prev_boot),
        ).fetchone()

        hib_meta = (
            json.loads(last_hib_start["meta_json"])
            if (last_hib_start is not None and last_hib_start["meta_json"])
            else {}
        )
        hib_status = hib_meta.get("status")
        uncompleted_hibernate = last_hib_start is not None and (
            last_clean is None or float(last_hib_start["ts"]) > float(last_clean["ts"])
        )
        if (
            uncompleted_hibernate
            and last_hib_start is not None
            and hibernate_energy_path is not None
        ):
            krec = read_kernel_hibernate_record(hibernate_energy_path)
            if krec is not None:
                hib_ts = float(last_hib_start["ts"])
                prep_s = krec["prepare_wall_ns"] / 1_000_000_000.0
                poff_s = krec["poweroff_wall_ns"] / 1_000_000_000.0
                if hib_ts - 60.0 <= prep_s <= hib_ts + 300.0 and poff_s >= prep_s:
                    return False

        discharging = (
            hib_status == "Discharging"
            if (uncompleted_hibernate and isinstance(hib_status, str))
            else (last_sample is not None and last_sample["status"] == "Discharging")
        )
        if not discharging:
            return False

        if (
            not uncompleted_hibernate
            and last_clean is not None
            and last_sample is not None
            and float(last_clean["ts"]) >= float(last_sample["ts"]) - 120.0
        ):
            return False

        use_hib_telemetry = (
            uncompleted_hibernate
            and last_hib_start is not None
            and last_hib_start["energy_wh"] is not None
            and last_hib_start["full_wh"] is not None
            and (
                last_sample is None
                or float(last_hib_start["ts"]) >= float(last_sample["ts"])
            )
        )
        src = last_hib_start if use_hib_telemetry else last_sample
        if src is None:
            return False

        self.insert_event(
            ts=float(src["ts"]),
            boot_id=prev_boot,
            battery_id=battery_id,
            kind="unclean_cutoff",
            energy_wh=float(src["energy_wh"]),
            full_wh=float(src["full_wh"]),
            voltage_v=(
                float(src["voltage_v"]) if src["voltage_v"] is not None else None
            ),
            current_a=(
                float(src["current_a"]) if src["current_a"] is not None else None
            ),
            power_w=(float(src["power_w"]) if src["power_w"] is not None else None),
            meta={
                "detected_on_boot": current_boot_id,
                "during_hibernate": uncompleted_hibernate,
            },
        )
        return True

    def bootstrap_from_upower(
        self,
        sample: RawBatterySample,
        upower_dir: pathlib.Path = DEFAULT_UPOWER_DIR,
    ) -> int:
        """Import historical UPower charge/rate/voltage files once for a cold DB."""
        meta_key = f"upower_bootstrapped:{sample.battery_id}"
        if self.get_meta(meta_key) == "1":
            return 0
        if self.count_samples(sample.battery_id) >= 50:
            self.set_meta(meta_key, "1")
            return 0
        if not upower_dir.is_dir():
            return 0

        def find_best_file(kind: str) -> pathlib.Path | None:
            candidates = list(upower_dir.glob(f"history-{kind}-*.dat"))
            if not candidates:
                return None
            model = sample.model_name.lower()
            serial = sample.serial_number.lower()
            scored: list[tuple[int, int, pathlib.Path]] = []
            for p in candidates:
                name = p.name.lower()
                score = 0
                if model and model in name:
                    score += 2
                if serial and serial in name:
                    score += 2
                if score > 0:
                    try:
                        size = p.stat().st_size
                    except OSError:
                        size = 0
                    scored.append((score, size, p))
            if not scored:
                return None
            scored.sort(reverse=True)
            return scored[0][2]

        charge_f = find_best_file("charge")
        rate_f = find_best_file("rate")
        volt_f = find_best_file("voltage")
        if not (charge_f and rate_f and volt_f):
            self.set_meta(meta_key, "1")
            return 0

        def parse_dat(path: pathlib.Path) -> dict[int, tuple[float, str]]:
            out: dict[int, tuple[float, str]] = {}
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                return out
            for line in text.splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                try:
                    ts = int(parts[0])
                    val = float(parts[1])
                except ValueError:
                    continue
                out[ts] = (val, parts[2].lower())
            return out

        c_map = parse_dat(charge_f)
        r_map = parse_dat(rate_f)
        v_map = parse_dat(volt_f)
        common_ts = sorted(set(c_map) & set(r_map) & set(v_map))
        if not common_ts:
            self.set_meta(meta_key, "1")
            return 0

        status_map = {
            "discharging": "Discharging",
            "charging": "Charging",
            "fully-charged": "Full",
            "pending-charge": "Not charging",
        }
        rows_to_insert: list[tuple[Any, ...]] = []
        full_wh = sample.full_wh
        for ts in common_ts:
            pct, st_raw = c_map[ts]
            power_w, _ = r_map[ts]
            volt_v, _ = v_map[ts]
            status = status_map.get(st_raw)
            if status is None or volt_v <= 1.0:
                continue
            pct_clamped = max(0.0, min(100.0, pct))
            energy_wh = (pct_clamped / 100.0) * full_wh
            current_a = abs(power_w) / volt_v
            rows_to_insert.append(
                (
                    float(ts),
                    "upower-bootstrap",
                    sample.battery_id,
                    status,
                    energy_wh,
                    full_wh,
                    sample.design_wh,
                    volt_v,
                    current_a,
                    abs(power_w),
                    pct_clamped,
                    None,
                    None,
                    None,
                )
            )

        if rows_to_insert:
            self.conn.executemany(
                """
                INSERT INTO samples (
                    ts, boot_id, battery_id, status, energy_wh, full_wh, design_wh,
                    voltage_v, current_a, power_w, raw_pct, cpu_util, load_1m, temp_c
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
        self.set_meta(meta_key, "1")
        return len(rows_to_insert)


def fit_battery_model(
    store: BatteryHistoryStore,
    sample: RawBatterySample,
    *,
    now: float | None = None,
    lookback_days: int = DEFAULT_RETENTION_DAYS,
) -> LearnedBatteryModel:
    """Fit a recency-weighted physical & statistical profile for the battery."""
    ts_now = sample.ts if now is None else now
    since_ts = ts_now - lookback_days * 86400.0
    rows = store.fetch_samples(sample.battery_id, since_ts)
    events = store.fetch_events(sample.battery_id, since_ts=ts_now - 365 * 86400.0)

    observed_voltages = [
        float(r["voltage_v"])
        for r in rows
        if r["voltage_v"] is not None and float(r["voltage_v"]) > 1.0
    ]
    if sample.voltage_v is not None:
        observed_voltages.append(sample.voltage_v)
    max_obs_v = max(observed_voltages) if observed_voltages else None
    cell_count = infer_cell_count(sample.voltage_design_v, max_obs_v)

    # 1. Cutoff voltage V_cut: chemistry prior lifted by empirical unclean cutoffs.
    v_cut_prior = 3.00 * cell_count
    v_cut = v_cut_prior
    cutoff_events = [e for e in events if e["kind"] == "unclean_cutoff"]
    recent_cutoffs = [
        float(e["voltage_v"])
        for e in cutoff_events
        if e["voltage_v"] is not None
        and (ts_now - float(e["ts"])) <= 60 * 86400.0
        and 2.70 * cell_count <= float(e["voltage_v"]) <= 3.45 * cell_count
    ]
    if recent_cutoffs:
        v_cut = max(
            v_cut_prior, min(3.35 * cell_count, max(recent_cutoffs) + 0.03 * cell_count)
        )

    # 2. Deliverable full energy E_full_eff ("100% = charging current reaches 0").
    charge_complete_events = [e for e in events if e["kind"] == "charge_complete"]
    eff_full_wh: float | None = None
    full_items = [
        (float(e["energy_wh"]), _decay_weight(float(e["ts"]), ts_now))
        for e in charge_complete_events
        if e["energy_wh"] is not None and float(e["energy_wh"]) > 1.0
    ]
    if full_items:
        eff_full_wh = _weighted_median(full_items)

    # 3. Learned hibernate cost.
    # Require >= 10 s so historical sub-10 s aborted cycles recorded before
    # hibernate_abort existed do not pull the estimate downward. Exclude AC- or
    # S3-contaminated energy deltas unless captured by the kernel module.
    hib_events = [e for e in events if e["kind"] == "hibernate_complete"]
    hib_dur_items: list[tuple[float, float]] = []
    hib_wh_items: list[tuple[float, float]] = []
    last_hibernate: dict[str, Any] | None = None
    for e in hib_events:
        e_ts = float(e["ts"])
        e_w = _decay_weight(e_ts, ts_now)
        meta = json.loads(e["meta_json"]) if e["meta_json"] else {}
        dur = float(e["duration_s"]) if e["duration_s"] is not None else None
        en = float(e["energy_wh"]) if e["energy_wh"] is not None else None
        source = str(meta.get("energy_source") or "")
        sleep_unit = str(meta.get("sleep_unit") or "")
        if dur is not None and 10.0 <= dur <= 600.0:
            hib_dur_items.append((dur, e_w))
        energy_clean = (
            en is not None
            and 0.05 <= en <= 15.0
            and not source.startswith("excluded_")
            and (
                source.startswith("kernel_")
                or (
                    sleep_unit != "systemd-suspend-then-hibernate.service"
                    and (dur is None or dur >= 10.0)
                )
            )
        )
        if energy_clean and en is not None:
            hib_wh_items.append((en, e_w))
        last_hibernate = {
            "ts": round(e_ts, 3),
            "duration_s": round(dur, 2) if dur is not None else None,
            "energy_wh": round(en, 3) if en is not None else None,
            "energy_source": source or "legacy",
            "sleep_unit": sleep_unit or None,
            "ac_added_wh": meta.get("ac_added_wh"),
            "kernel_write_ms": meta.get("kernel_write_ms"),
            "kernel_prealloc_ms": meta.get("kernel_prealloc_ms"),
            "psys_total_wh": meta.get("psys_total_wh"),
            "bat_pre_poweroff_wh": meta.get("bat_pre_poweroff_wh"),
        }
    hibernate_duration_s = (
        _weighted_quantile(hib_dur_items, 0.85) if hib_dur_items else 60.0
    )
    hibernate_energy_wh = (
        _weighted_quantile(hib_wh_items, 0.85) if hib_wh_items else 0.8
    )

    # 4. Discharging samples: fit R_int(q), OCV(q), typical power, psys scale, and load->power model.
    discharge_bins: dict[int, list[tuple[float, float, float, float]]] = {}
    discharge_powers: list[tuple[float, float]] = []
    load_power_pts: list[tuple[float, float, float]] = []
    ac_psys_load_pts: list[tuple[float, float, float]] = []
    psys_scale_items: list[tuple[float, float]] = []
    discharge_count = 0
    discharge_scale_de = [0.0] * 10
    discharge_scale_pdt = [0.0] * 10
    prev_discharge: tuple[float, float, float, float] | None = None

    # Charging samples: fit P_chg(q), v_chg_max, and i_term_a.
    charge_bins: dict[int, list[tuple[float, float]]] = {}
    charge_voltages: list[tuple[float, float]] = []
    high_soc_charge_currents: list[tuple[float, float]] = []
    charge_count = 0
    charge_scale_de = [0.0] * 10
    charge_scale_pdt = [0.0] * 10
    prev_charge: tuple[float, float, float, float] | None = None

    for r in rows:
        st = r["status"]
        ts = float(r["ts"])
        w = _decay_weight(ts, ts_now)
        e_wh = float(r["energy_wh"])
        f_wh = float(r["full_wh"])
        v = float(r["voltage_v"]) if r["voltage_v"] is not None else None
        i_a = float(r["current_a"]) if r["current_a"] is not None else None
        p_w = float(r["power_w"]) if r["power_w"] is not None else None
        psys_w = float(r["psys_power_w"]) if r["psys_power_w"] is not None else None
        mains_flag = r["mains_online"]
        if f_wh <= 0:
            continue
        q = max(0.0, min(1.0, e_wh / f_wh))

        if st == "Discharging":
            prev_charge = None
            discharge_count += 1
            if p_w is not None and p_w > MIN_RATE_WATTS:
                discharge_powers.append((p_w, w))
                if r["cpu_util"] is not None and mains_flag != 1:
                    load_power_pts.append((float(r["cpu_util"]) / 100.0, p_w, w))
                if (
                    mains_flag != 1
                    and p_w >= 3.0
                    and psys_w is not None
                    and psys_w >= 1.0
                ):
                    ratio = p_w / psys_w
                    if 0.8 <= ratio <= 2.0:
                        psys_scale_items.append((ratio, w))
            if (
                mains_flag == 1
                and psys_w is not None
                and psys_w >= 1.0
                and r["cpu_util"] is not None
            ):
                ac_psys_load_pts.append((float(r["cpu_util"]) / 100.0, psys_w, w))
            if (
                v is not None
                and v > 2.0 * cell_count
                and i_a is not None
                and i_a >= 0.05
            ):
                b = min(9, int(q * 10))
                discharge_bins.setdefault(b, []).append((q, i_a, v, w))
            if p_w is not None and p_w >= 3.0:
                if prev_discharge is not None:
                    prev_ts, prev_e, prev_f, prev_p = prev_discharge
                    dt_s = ts - prev_ts
                    if 0.0 < dt_s <= 60.0 and abs(f_wh - prev_f) <= 0.5:
                        de_wh = prev_e - e_wh
                        if -0.1 <= de_wh <= 1.0:
                            pdt_wh = 0.5 * (prev_p + p_w) * dt_s / 3600.0
                            sb = min(9, int(max(0.0, min(0.999, prev_e / prev_f)) * 10))
                            discharge_scale_de[sb] += w * max(0.0, de_wh)
                            discharge_scale_pdt[sb] += w * pdt_wh
                prev_discharge = (ts, e_wh, f_wh, p_w)
            else:
                prev_discharge = None
        elif st == "Charging":
            prev_discharge = None
            charge_count += 1
            if psys_w is not None and psys_w >= 1.0 and r["cpu_util"] is not None:
                ac_psys_load_pts.append((float(r["cpu_util"]) / 100.0, psys_w, w))
            if v is not None and v > 2.0 * cell_count:
                charge_voltages.append((v, w))
            if p_w is not None and p_w > 0.3:
                cb = min(19, int(q * 20))
                charge_bins.setdefault(cb, []).append((p_w, w))
            if i_a is not None and i_a > 0.02 and q >= 0.90:
                high_soc_charge_currents.append((i_a, w))
            if p_w is not None and p_w >= 1.0:
                if prev_charge is not None:
                    prev_ts, prev_e, prev_f, prev_p = prev_charge
                    dt_s = ts - prev_ts
                    if 0.0 < dt_s <= 60.0 and abs(f_wh - prev_f) <= 0.5:
                        de_wh = e_wh - prev_e
                        if -0.05 <= de_wh <= 1.0:
                            pdt_wh = 0.5 * (prev_p + p_w) * dt_s / 3600.0
                            sb = min(9, int(max(0.0, min(0.999, prev_e / prev_f)) * 10))
                            charge_scale_de[sb] += w * max(0.0, de_wh)
                            charge_scale_pdt[sb] += w * pdt_wh
                prev_charge = (ts, e_wh, f_wh, p_w)
            else:
                prev_charge = None
        else:
            prev_discharge = None
            prev_charge = None
            if psys_w is not None and psys_w >= 1.0 and r["cpu_util"] is not None:
                ac_psys_load_pts.append((float(r["cpu_util"]) / 100.0, psys_w, w))

    # Fit R_int per 10% SoC bin using 2D weighted OLS (controlling for within-bin
    # OCV slope dOCV/dq) with fallback to 1D OLS when q and I are collinear.
    bin_r_raw: dict[int, tuple[float, float]] = {}
    r_estimates: list[tuple[float, float]] = []
    for b, pts in sorted(discharge_bins.items()):
        if len(pts) < 8:
            continue
        sum_w = sum(w for _, _, _, w in pts)
        if sum_w <= 0:
            continue
        mq = sum(q_pt * w for q_pt, _, _, w in pts) / sum_w
        mi = sum(i * w for _, i, _, w in pts) / sum_w
        mv = sum(v * w for _, _, v, w in pts) / sum_w
        sii = sum(w * (i - mi) ** 2 for _, i, _, w in pts)
        if sii <= 0.05:
            continue
        sqq = sum(w * (q_pt - mq) ** 2 for q_pt, _, _, w in pts)
        siq = sum(w * (i - mi) * (q_pt - mq) for q_pt, i, _, w in pts)
        siv = sum(w * (i - mi) * (v - mv) for _, i, v, w in pts)
        sqv = sum(w * (q_pt - mq) * (v - mv) for q_pt, _, v, w in pts)
        det = sii * sqq - siq * siq
        if sqq > 1e-6 and det > 0.05 * sii * sqq:
            r_bin = -(sqq * siv - siq * sqv) / det
            eff_sii = det / sqq
        else:
            r_bin = -siv / sii
            eff_sii = sii
        if 0.02 <= r_bin <= 2.5:
            bin_r_raw[b] = (r_bin, eff_sii)
            r_estimates.append((r_bin, eff_sii))

    if r_estimates:
        r_int_ohm = sum(r * wt for r, wt in r_estimates) / sum(
            wt for _, wt in r_estimates
        )
    else:
        r_int_ohm = 0.04 * cell_count

    # Shrink sparse bins slightly toward global r_int_ohm to damp noise.
    r_prior_sii = 1.0
    r_int_bins: list[list[float]] = [
        [
            round((b + 0.5) / 10.0, 3),
            round((wt * r_bin + r_prior_sii * r_int_ohm) / (wt + r_prior_sii), 4),
        ]
        for b, (r_bin, wt) in sorted(bin_r_raw.items())
    ]

    # Fit OCV(q) curve using learned R_int(q) across populated discharge bins.
    raw_ocv_pts: list[tuple[float, float]] = []
    for b in sorted(discharge_bins):
        pts = discharge_bins[b]
        if len(pts) < 5:
            continue
        sum_w = sum(w for _, _, _, w in pts)
        if sum_w <= 0:
            continue
        q_mid = (b + 0.5) / 10.0
        r_b = _r_int_at(r_int_bins, q_mid, r_int_ohm)
        ocv = sum(w * (v + i * r_b) for _, i, v, w in pts) / sum_w
        if v_cut < ocv <= 4.35 * cell_count:
            raw_ocv_pts.append((q_mid, ocv))

    if len(raw_ocv_pts) >= 3:
        v_ocv_full = max(raw_ocv_pts[-1][1] + 0.05, 4.15 * cell_count)
        curve: list[list[float]] = [[0.0, round(v_cut, 4)]]
        for q_pt, v_pt in raw_ocv_pts:
            if v_pt > curve[-1][1] + 0.015:
                curve.append([round(q_pt, 4), round(v_pt, 4)])
        if curve[-1][0] < 1.0:
            top_v = max(curve[-1][1] + 0.05, v_ocv_full)
            curve.append([1.0, round(top_v, 4)])
        v_ocv_full_v = curve[-1][1]
    else:
        curve = [
            [q_pt, round(max(v_cut if q_pt == 0.0 else 0.0, v_cell * cell_count), 4)]
            for q_pt, v_cell in DEFAULT_CELL_OCV_CURVE
        ]
        # Ensure strict monotonicity if v_cut was raised above default cell floor.
        for idx in range(1, len(curve)):
            if curve[idx][1] <= curve[idx - 1][1]:
                curve[idx][1] = round(curve[idx - 1][1] + 0.05, 4)
        v_ocv_full_v = curve[-1][1]

    # Charging voltage ceiling and termination current.
    if charge_voltages:
        v_chg_max_v = _weighted_quantile(charge_voltages, 0.95)
    else:
        v_chg_max_v = 4.30 * cell_count

    term_currents = [
        (float(e["current_a"]), _decay_weight(float(e["ts"]), ts_now))
        for e in charge_complete_events
        if e["current_a"] is not None and 0.02 <= float(e["current_a"]) <= 0.40
    ]
    if term_currents:
        i_term_a = max(0.05, min(0.30, _weighted_median(term_currents)))
    elif len(high_soc_charge_currents) >= 5:
        i_term_a = max(
            0.05, min(0.30, _weighted_quantile(high_soc_charge_currents, 0.10))
        )
    else:
        i_term_a = 0.15

    # Charging power bins P_chg(q) for CC-CV ETA integration.
    charge_power_bins: list[list[float]] = []
    for cb in sorted(charge_bins):
        pts = charge_bins[cb]
        if len(pts) >= 2:
            charge_power_bins.append(
                [round((cb + 0.5) / 20.0, 4), round(_weighted_median(pts), 3)]
            )

    # Empirical real-Wh-per-gauge-Wh calibration per SoC decile. Shrinks
    # smoothly toward 1.0 when bin history is sparse (cold start or ideal BMS).
    discharge_wh_scale_bins: list[list[float]] = []
    if sum(discharge_scale_de) >= 1.0:
        prior_wh = 1.5
        for sb in range(10):
            scale = (discharge_scale_pdt[sb] + prior_wh) / (
                discharge_scale_de[sb] + prior_wh
            )
            scale = max(0.5, min(2.0, scale))
            discharge_wh_scale_bins.append(
                [round((sb + 0.5) / 10.0, 4), round(scale, 4)]
            )

    nom_v_prior = sample.voltage_design_v or (3.85 * cell_count)
    chg_prior_ratio = (
        v_chg_max_v / nom_v_prior if v_chg_max_v > nom_v_prior > 0 else 1.12
    )
    charge_wh_scale_bins: list[list[float]] = []
    if sum(charge_scale_de) >= 1.0:
        prior_wh = 1.5
        for sb in range(10):
            scale = (charge_scale_pdt[sb] + prior_wh * chg_prior_ratio) / (
                charge_scale_de[sb] + prior_wh
            )
            scale = max(0.7, min(2.2, scale))
            charge_wh_scale_bins.append([round((sb + 0.5) / 10.0, 4), round(scale, 4)])

    psys_power_scale: float | None = None
    if len(psys_scale_items) >= 5:
        psys_power_scale = round(
            max(1.0, min(1.6, _weighted_median(psys_scale_items))), 4
        )
        store.set_meta(f"psys_power_scale:{sample.battery_id}", str(psys_power_scale))
    else:
        cached_scale = store.get_meta(f"psys_power_scale:{sample.battery_id}")
        if cached_scale is not None:
            try:
                psys_power_scale = round(max(1.0, min(1.6, float(cached_scale))), 4)
            except ValueError:
                psys_power_scale = None

    effective_psys_scale = (
        psys_power_scale if psys_power_scale is not None else DEFAULT_PSYS_POWER_SCALE
    )
    if ac_psys_load_pts and psys_power_scale is not None:
        for cpu_frac, psys_w, wt in ac_psys_load_pts:
            load_power_pts.append((cpu_frac, psys_w * effective_psys_scale, wt))

    # Typical discharging power and CPU-load -> power correlation.
    typical_power_w = _weighted_median(discharge_powers) if discharge_powers else 15.0
    load_intercept: float | None = None
    load_slope: float | None = None
    if len(load_power_pts) >= 20:
        sw = sum(w for _, _, w in load_power_pts)
        mx = sum(x * w for x, _, w in load_power_pts) / sw
        my = sum(y * w for _, y, w in load_power_pts) / sw
        sxx = sum(w * (x - mx) ** 2 for x, _, w in load_power_pts)
        sxy = sum(w * (x - mx) * (y - my) for x, y, w in load_power_pts)
        if sxx > 0.05:
            slope = max(0.0, sxy / sxx)
            intercept = max(1.0, my - slope * mx)
            load_intercept = round(intercept, 2)
            load_slope = round(slope, 2)

    if len(r_estimates) >= 3 and len(raw_ocv_pts) >= 4:
        confidence = "high"
    elif r_estimates or len(raw_ocv_pts) >= 2:
        confidence = "medium"
    else:
        confidence = "prior"

    return LearnedBatteryModel(
        battery_id=sample.battery_id,
        cell_count=cell_count,
        r_int_ohm=round(r_int_ohm, 4),
        v_cutoff_v=round(v_cut, 3),
        v_ocv_full_v=round(v_ocv_full_v, 3),
        v_chg_max_v=round(v_chg_max_v, 3),
        i_term_a=round(i_term_a, 3),
        effective_full_wh=round(eff_full_wh, 3) if eff_full_wh is not None else None,
        typical_power_w=round(typical_power_w, 2),
        hibernate_duration_s=round(hibernate_duration_s, 1),
        hibernate_energy_wh=round(hibernate_energy_wh, 2),
        ocv_curve=curve,
        charge_power_bins=charge_power_bins,
        discharge_wh_scale_bins=discharge_wh_scale_bins,
        charge_wh_scale_bins=charge_wh_scale_bins,
        load_power_intercept_w=load_intercept,
        load_power_cpu_slope_w=load_slope,
        sample_count=len(rows),
        discharge_sample_count=discharge_count,
        charge_sample_count=charge_count,
        cutoff_events=len(cutoff_events),
        charge_complete_events=len(charge_complete_events),
        confidence=confidence,
        r_int_bins=r_int_bins,
        psys_power_scale=psys_power_scale,
        last_hibernate=last_hibernate,
    )


def estimate_discharge_remaining_wh(
    q_cut: float,
    q_now: float,
    full_wh: float,
    scale_bins: list[list[float]],
) -> float:
    """Integrate learned real electrical Wh deliverable from q_now down to q_cut."""
    if full_wh <= 0.0 or q_now <= q_cut:
        return 0.0
    if len(scale_bins) != 10:
        return (q_now - q_cut) * full_wh
    total = 0.0
    for idx, (_q_mid, scale) in enumerate(scale_bins):
        lo = max(q_cut, idx / 10.0)
        hi = min(q_now, (idx + 1) / 10.0)
        if hi > lo:
            total += (hi - lo) * full_wh * float(scale)
    return max(0.0, total)


def estimate_charging_eta_seconds(
    *,
    energy_wh: float,
    full_wh: float,
    power_w: float | None,
    current_a: float | None,
    voltage_v: float | None,
    model: LearnedBatteryModel,
    v_nom: float | None = None,
    cv_history: list[tuple[float, float]] | None = None,
    charge_elapsed_s: float | None = None,
) -> float | None:
    """Estimate remaining seconds until charging current reaches 0 (100%).

    Combines learned per-SoC charging power bins (handling both CC and CV taper
    for the specific battery, accounting for the nominal-vs-charging voltage
    ratio) with live CV exponential current decay when active.
    """
    if full_wh <= 0:
        return 0.0
    remaining_wh = max(0.0, full_wh - energy_wh)
    if remaining_wh <= 0.05:
        if current_a is not None and current_a > CHARGE_ZERO_CURRENT_A:
            # Fuel gauge reached full_wh while CV trickle current is still flowing
            # (held at 99% until current_a <= CHARGE_ZERO_CURRENT_A). Estimate
            # remaining tail from live CV exponential decay instead of returning 0m.
            tau_s: float = 1200.0
            if cv_history and len(cv_history) >= 4:
                t0, i0 = cv_history[0]
                t1, i1 = cv_history[-1]
                dt = t1 - t0
                if dt >= 180.0 and i0 > i1 * 1.03 and i1 > 0.05:
                    tau_s = max(300.0, min(7200.0, dt / math.log(i0 / i1)))
            return max(60.0, tau_s * math.log(current_a / CHARGE_ZERO_CURRENT_A))
        return 0.0
    if power_w is None or power_w <= MIN_RATE_WATTS:
        return None

    q_now = max(0.0, min(1.0, energy_wh / full_wh))
    in_cv = (
        voltage_v is not None
        and model.v_chg_max_v > 0
        and voltage_v >= model.v_chg_max_v - 0.15 * model.cell_count
    )
    nom_v = v_nom if (v_nom is not None and v_nom > 0) else (3.85 * model.cell_count)
    # Fallback ratio when charging Wh-scale bins are not yet populated:
    # energy_wh uses nominal voltage (V_nom) while power_w uses V_chg > V_nom.
    default_chg_scale = (
        model.v_chg_max_v / nom_v if model.v_chg_max_v > nom_v > 0 else 1.0
    )

    # 1. Integrate learned charge_power_bins from q_now to 1.0, scaled to live charger.
    bins = list(model.charge_power_bins)
    if len(bins) >= 4:
        p_term = model.i_term_a * model.v_chg_max_v
        if bins[-1][0] < 1.0:
            bins.append([1.0, min(bins[-1][1], p_term)])

        def interp_chg_w(q: float) -> float:
            if q <= bins[0][0]:
                return bins[0][1]
            if q >= bins[-1][0]:
                return bins[-1][1]
            for (q0, p0), (q1, p1) in zip(bins, bins[1:]):
                if q0 <= q <= q1:
                    if q1 <= q0:
                        return p1
                    return p0 + (p1 - p0) * (q - q0) / (q1 - q0)
            return bins[-1][1]

        expected_now = interp_chg_w(q_now)
        max_bin_w = max(p for _, p in bins)
        # In CV taper, current is limited by cell resistance rather than charger wattage,
        # so do not rescale the learned CV curve on transient re-plug inrush.
        # During the first 30-60 s after plug-in, damp downward CC scaling so USB-PD
        # power negotiation does not spike ETA before full wattage settles.
        if in_cv or expected_now <= 0.5:
            cc_scale = 1.0
        else:
            raw_cc_scale = max(0.4, min(1.8, power_w / expected_now))
            if (
                raw_cc_scale < 1.0
                and charge_elapsed_s is not None
                and charge_elapsed_s < 60.0
            ):
                blend = max(0.0, min(1.0, (charge_elapsed_s - 30.0) / 30.0))
                cc_scale = 1.0 + blend * (raw_cc_scale - 1.0)
            else:
                cc_scale = raw_cc_scale

        def chg_wh_scale(q: float) -> float:
            if len(model.charge_wh_scale_bins) == 10:
                idx = min(9, int(max(0.0, min(0.999, q)) * 10))
                return float(model.charge_wh_scale_bins[idx][1])
            return default_chg_scale

        steps = 20
        dq = (1.0 - q_now) / steps
        if dq > 0:
            hours = 0.0
            for k in range(steps):
                q_mid = q_now + (k + 0.5) * dq
                base_w = interp_chg_w(q_mid)
                # Apply charger scaling only in the CC plateau; keep CV taper unscaled.
                bin_scale = cc_scale if base_w >= 0.85 * max_bin_w else 1.0
                p_eff_bin = max(p_term, base_w * bin_scale)
                hours += (dq * full_wh * chg_wh_scale(q_mid)) / p_eff_bin
            return max(0.0, hours * 3600.0)
    if in_cv and current_a is not None and current_a > model.i_term_a:
        tau_s: float | None = None
        if cv_history and len(cv_history) >= 4:
            t0, i0 = cv_history[0]
            t1, i1 = cv_history[-1]
            dt = t1 - t0
            if dt >= 180.0 and i0 > i1 * 1.03 and i1 > 0.05:
                tau_s = max(300.0, min(10800.0, dt / math.log(i0 / i1)))
        if tau_s is None:
            # Analytic CV time constant from instantaneous remaining_wh / power_w.
            tau_s = max(300.0, min(7200.0, (remaining_wh / power_w) * 3600.0))
        return max(0.0, tau_s * math.log(current_a / model.i_term_a))

    # 3. Cold-start CC + CV heuristic fallback (top 25% tapers ~1.8x slower than CC).
    cc_end = 0.75
    if q_now < cc_end:
        cc_wh = (cc_end - q_now) * full_wh
        cv_wh = (1.0 - cc_end) * full_wh
        return ((cc_wh / power_w) + (cv_wh / power_w) * 1.8) * 3600.0
    return (remaining_wh / power_w) * 1.8 * 3600.0


class BatteryStateEvaluator:
    """Maintains matched-lag smoothing and monotonic calibrated percentage."""

    def __init__(self) -> None:
        self._v_slow: float | None = None
        self._v_fast: float | None = None
        self._i_slow: float | None = None
        self._p_slow: float | None = None
        self._p_eta: float | None = None
        # Pair gauge readings with the integral of measured battery power (Wh).
        self._discharge_window: collections.deque[tuple[RawBatterySample, float]] = (
            collections.deque()
        )
        self._last_pct: float | None = None
        self._last_status: str | None = None
        self._last_ts: float | None = None
        self._last_energy_wh: float | None = None
        self._charge_anchor_energy_wh: float | None = None
        self._charge_anchor_pct: float | None = None
        self._charge_started_ts: float | None = None
        self._cv_history: collections.deque[tuple[float, float]] = collections.deque(
            maxlen=120
        )

    def seed_from_state_file(
        self, state_file: pathlib.Path, *, boot_id: str, now: float
    ) -> None:
        """Preserve continuity across daemon restarts within the same boot."""
        if not state_file.is_file():
            return
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict) or data.get("boot_id") != boot_id:
            return
        updated_at = data.get("updated_at")
        eff_pct = data.get("effective_percent")
        status = data.get("status")
        if (
            isinstance(updated_at, (int, float))
            and abs(now - float(updated_at)) <= 90.0
            and isinstance(eff_pct, (int, float))
            and isinstance(status, str)
        ):
            self._last_pct = max(0.0, min(100.0, float(eff_pct)))
            self._last_status = status
            self._last_ts = float(updated_at)
            energy_wh = data.get("energy_wh")
            if isinstance(energy_wh, (int, float)):
                self._last_energy_wh = float(energy_wh)
            anchor_e = data.get("charge_anchor_energy_wh")
            anchor_p = data.get("charge_anchor_pct")
            if isinstance(anchor_e, (int, float)) and isinstance(
                anchor_p, (int, float)
            ):
                self._charge_anchor_energy_wh = float(anchor_e)
                self._charge_anchor_pct = max(0.0, min(100.0, float(anchor_p)))
            eta_p = data.get("eta_power_w")
            if not isinstance(eta_p, (int, float)):
                eta_p = data.get("smoothed_power_w")
            if isinstance(eta_p, (int, float)) and float(eta_p) > MIN_RATE_WATTS:
                self._p_eta = float(eta_p)

    def reset_filters(self) -> None:
        self._charge_started_ts = None
        self._v_slow = None
        self._v_fast = None
        self._i_slow = None
        self._p_slow = None
        self._p_eta = None
        self._cv_history.clear()
        self._discharge_window.clear()

    def _recent_discharge_scale(self, sample: RawBatterySample) -> float | None:
        """Measure electrical Wh per gauge Wh during continuous unplugged use."""
        window = self._discharge_window
        if (
            sample.mains_online
            or sample.power_w is None
            or sample.power_w <= MIN_RATE_WATTS
        ):
            window.clear()
            return None

        total_wh = 0.0
        if window:
            prev, total_wh = window[-1]
            dt = sample.ts - prev.ts
            assert prev.power_w is not None
            delivered = (prev.power_w + sample.power_w) * 0.5 * dt / 3600.0
            drop = prev.energy_wh - sample.energy_wh
            # Reject gauge recalibration steps, not ordinary charge-counter ticks.
            if (
                not 0 < dt <= 60
                or sample.battery_id != prev.battery_id
                or abs(sample.full_wh - prev.full_wh) > 0.5
                or not 0 <= drop <= max(0.1, 3 * delivered)
            ):
                window.clear()
                total_wh = 0.0
            else:
                total_wh += delivered

        window.append((sample, total_wh))
        while sample.ts - window[0][0].ts > 120:
            window.popleft()
        first, start_wh = window[0]
        gauge_wh = first.energy_wh - sample.energy_wh
        if sample.ts - first.ts < 60 or gauge_wh < 0.25:
            return None
        return max(0.5, (total_wh - start_wh) / gauge_wh)

    def evaluate(
        self, sample: RawBatterySample, model: LearnedBatteryModel
    ) -> dict[str, Any]:
        gap = (sample.ts - self._last_ts) if self._last_ts is not None else 0.0
        prev_pct = self._last_pct
        prev_energy_wh = self._last_energy_wh
        prev_status = self._last_status
        if gap > 90.0:
            # Across sleep/hibernate or long pause, reset electrical filters.
            # When waking into Discharging, release the monotonic latch (the pack
            # may have been charged while off); when waking into Charging, retain
            # pre-sleep state so charging resumes continuously from prev_pct.
            self.reset_filters()
            if sample.status == "Discharging":
                self._last_pct = None
                self._charge_anchor_energy_wh = None
                self._charge_anchor_pct = None
        elif prev_status is not None and prev_status != sample.status:
            # Across plug/unplug transitions, reset electrical filters while keeping
            # _last_pct so unplugging never jumps up and plugging in stays continuous.
            self.reset_filters()

        dt = max(1.0, min(30.0, gap if gap > 0.0 else 5.0))
        # Match V and I smoothing (25 s) to SBS fuel-gauge current averaging so
        # brief CPU bursts do not produce lagged OCV dips.
        alpha_slow = 1.0 - math.exp(-dt / 25.0)
        alpha_fast = 1.0 - math.exp(-dt / 4.0)
        alpha_eta = 1.0 - math.exp(-dt / 180.0)

        min_valid_v = 2.0 * model.cell_count
        if sample.voltage_v is not None and sample.voltage_v >= min_valid_v:
            self._v_slow = (
                sample.voltage_v
                if self._v_slow is None
                else alpha_slow * sample.voltage_v + (1.0 - alpha_slow) * self._v_slow
            )
            self._v_fast = (
                sample.voltage_v
                if self._v_fast is None
                else alpha_fast * sample.voltage_v + (1.0 - alpha_fast) * self._v_fast
            )
        if sample.current_a is not None:
            self._i_slow = (
                sample.current_a
                if self._i_slow is None
                else alpha_slow * sample.current_a + (1.0 - alpha_slow) * self._i_slow
            )
        if sample.power_w is not None:
            self._p_slow = (
                sample.power_w
                if self._p_slow is None
                else alpha_slow * sample.power_w + (1.0 - alpha_slow) * self._p_slow
            )
            self._p_eta = (
                sample.power_w
                if self._p_eta is None
                else alpha_eta * sample.power_w + (1.0 - alpha_eta) * self._p_eta
            )

        v_eff = self._v_slow if self._v_slow is not None else sample.voltage_v
        i_eff = self._i_slow if self._i_slow is not None else sample.current_a
        p_eff = self._p_slow if self._p_slow is not None else sample.power_w
        p_eta = self._p_eta if self._p_eta is not None else p_eff

        # Determine effective full energy ("100% = charging current reaches 0").
        eff_full_wh = sample.full_wh
        if model.effective_full_wh is not None and model.effective_full_wh > 1.0:
            eff_full_wh = max(model.effective_full_wh, sample.energy_wh)
            if sample.full_wh > 1.0 and sample.full_wh < eff_full_wh:
                eff_full_wh = sample.full_wh

        v_nom = sample.voltage_design_v or (3.85 * model.cell_count)
        q_e = (
            max(0.0, min(1.0, sample.energy_wh / eff_full_wh))
            if eff_full_wh > 0
            else 0.0
        )
        i_ref = model.typical_power_w / v_nom if v_nom > 0 else 1.0
        # Reserve voltage-sag current and energy needed to survive a hibernate
        # write so 0% reflects the lowest safe hibernate entry, not idle cutoff.
        hib_power_w = model.typical_power_w
        if (
            model.load_power_intercept_w is not None
            and model.load_power_cpu_slope_w is not None
        ):
            hib_power_w = max(
                hib_power_w,
                model.load_power_intercept_w + model.load_power_cpu_slope_w,
            )
        if eff_full_wh > 0.0:
            hib_power_w = min(
                hib_power_w, max(model.typical_power_w, 0.9 * eff_full_wh)
            )
        i_hib = hib_power_w / v_nom if v_nom > 0.0 else i_ref
        i_baseline = max(i_ref, i_hib)
        est_hib_wh = (hib_power_w * model.hibernate_duration_s) / 3600.0
        hib_reserve_wh = max(model.hibernate_energy_wh, est_hib_wh)
        if eff_full_wh > 0.0:
            hib_reserve_wh = min(hib_reserve_wh, 0.15 * eff_full_wh)
        q_hib_reserve = hib_reserve_wh / eff_full_wh if eff_full_wh > 0.0 else 0.0

        time_to_empty_s: float | None = None
        time_to_full_s: float | None = None
        voltage_based_pct: float | None = None
        energy_based_pct: float = 0.0

        if sample.status == "Discharging":
            self._charge_anchor_energy_wh = None
            self._charge_anchor_pct = None
            # Anchor cutoff baseline at max(hibernate/typical, sustained) so
            # light idle never invents extra % over charging, while sustained
            # heavy load accelerates drain.
            i_load = (
                max(i_baseline, i_eff)
                if (i_eff is not None and i_eff > 0.05)
                else i_baseline
            )
            q_cut_v = min(
                0.95,
                _find_voltage_cutoff_soc(
                    model.ocv_curve,
                    model.r_int_bins,
                    model.r_int_ohm,
                    model.v_cutoff_v,
                    i_load,
                ),
            )
            q_cut = min(0.95, q_cut_v + q_hib_reserve)
            f_e = (
                0.0
                if q_cut >= 0.99
                else max(0.0, min(1.0, (q_e - q_cut) / (1.0 - q_cut)))
            )
            energy_based_pct = 100.0 * f_e

            # Terminal-voltage cutoff knee guard:
            # Cap the knee span at the model's loaded voltage at 10% effective
            # charge so ohmic IR sag on the flat mid-SoC plateau cannot trigger
            # a discontinuous <=10% drop, while genuine low-voltage collapse
            # maps smoothly to 0..10% and snaps to 0% at V_cut.
            psys_scale_now = (
                model.psys_power_scale
                if model.psys_power_scale is not None
                else DEFAULT_PSYS_POWER_SCALE
            )
            i_knee = (
                max(i_load, sample.current_a)
                if sample.current_a is not None
                else i_load
            )
            if (
                not sample.mains_online
                and sample.psys_power_w is not None
                and sample.voltage_v is not None
                and sample.voltage_v > 2.0 * model.cell_count
            ):
                i_psys = (sample.psys_power_w * psys_scale_now) / sample.voltage_v
                i_knee = max(i_knee, i_psys)

            q_10 = min(1.0, q_cut + 0.10 * (1.0 - q_cut))
            v_loaded_10 = _interp_curve(model.ocv_curve, q_10) - i_knee * _r_int_at(
                model.r_int_bins, q_10, model.r_int_ohm
            )
            v_knee_span = max(
                0.02 * model.cell_count,
                min(0.15 * model.cell_count, v_loaded_10 - model.v_cutoff_v),
            )
            min_valid_v = 2.0 * model.cell_count
            if (
                sample.voltage_v is not None
                and min_valid_v <= sample.voltage_v <= model.v_cutoff_v
            ):
                voltage_based_pct = 0.0
            elif (
                self._v_fast is not None
                and min_valid_v <= self._v_fast <= model.v_cutoff_v + v_knee_span
            ):
                voltage_based_pct = 10.0 * max(
                    0.0, (self._v_fast - model.v_cutoff_v) / v_knee_span
                )
            raw_eff = (
                min(energy_based_pct, voltage_based_pct)
                if voltage_based_pct is not None
                else energy_based_pct
            )
            # Strictly non-increasing while discharging (and never jumps up on unplug).
            effective_pct = (
                min(self._last_pct, raw_eff) if self._last_pct is not None else raw_eff
            )

            cutoff_wh = q_cut * eff_full_wh
            usable_full_wh = max(0.0, eff_full_wh - cutoff_wh)
            usable_wh = (effective_pct / 100.0) * usable_full_wh
            q_eff = q_cut + (effective_pct / 100.0) * (1.0 - q_cut)
            rem_electrical_wh = estimate_discharge_remaining_wh(
                q_cut, q_eff, eff_full_wh, model.discharge_wh_scale_bins
            )
            # A worn pack can lose gauge charge faster than its historical curve
            # predicts. Both estimates convert the same usable Wh, so never stack them.
            recent_scale = self._recent_discharge_scale(sample)
            if recent_scale is not None:
                rem_electrical_wh = min(rem_electrical_wh, usable_wh * recent_scale)
            if p_eta is not None and p_eta > MIN_RATE_WATTS:
                time_to_empty_s = max(0.0, (rem_electrical_wh / p_eta) * 3600.0)
        else:
            # Charging, Full, Not charging, or Unknown.
            q_cut_v = min(
                0.95,
                _find_voltage_cutoff_soc(
                    model.ocv_curve,
                    model.r_int_bins,
                    model.r_int_ohm,
                    model.v_cutoff_v,
                    i_baseline,
                ),
            )
            q_cut = min(0.95, q_cut_v + q_hib_reserve)
            cutoff_wh = q_cut * eff_full_wh
            usable_full_wh = max(0.0, eff_full_wh - cutoff_wh)

            charge_complete_now = (
                sample.status == "Full"
                or (
                    sample.status == "Not charging"
                    and eff_full_wh > 0
                    and sample.energy_wh >= 0.96 * eff_full_wh
                )
                or (
                    sample.status == "Charging"
                    and sample.current_a is not None
                    and sample.current_a <= CHARGE_ZERO_CURRENT_A
                    and sample.voltage_v is not None
                    and sample.voltage_v >= 0.98 * model.v_chg_max_v
                )
            )
            if charge_complete_now:
                self._charge_anchor_energy_wh = None
                self._charge_anchor_pct = None
                energy_based_pct = 100.0
                effective_pct = 100.0
                usable_wh = usable_full_wh
                time_to_full_s = 0.0
            else:
                f_e = (
                    0.0
                    if q_cut >= 0.99
                    else max(0.0, min(1.0, (q_e - q_cut) / (1.0 - q_cut)))
                )
                energy_based_pct = 100.0 * f_e
                # Preserve continuity when transitioning from a heavy-load or
                # voltage-knee-depressed discharge into charging (including across
                # sleep/hibernate): linearly ramp from (E_0, P_0) to (full, 100%).
                if (
                    self._charge_anchor_energy_wh is None
                    and prev_pct is not None
                    and prev_status == "Discharging"
                    and eff_full_wh > 0.0
                ):
                    anchor_e = (
                        prev_energy_wh
                        if prev_energy_wh is not None
                        else sample.energy_wh
                    )
                    q_anchor = max(0.0, min(1.0, anchor_e / eff_full_wh))
                    baseline_at_anchor = (
                        0.0
                        if q_cut >= 0.99
                        else 100.0
                        * max(0.0, min(1.0, (q_anchor - q_cut) / (1.0 - q_cut)))
                    )
                    if prev_pct < baseline_at_anchor - 1e-6:
                        self._charge_anchor_energy_wh = anchor_e
                        self._charge_anchor_pct = prev_pct

                if (
                    self._charge_anchor_energy_wh is not None
                    and self._charge_anchor_pct is not None
                    and eff_full_wh > self._charge_anchor_energy_wh + 1e-6
                ):
                    frac = max(
                        0.0,
                        min(
                            1.0,
                            (sample.energy_wh - self._charge_anchor_energy_wh)
                            / (eff_full_wh - self._charge_anchor_energy_wh),
                        ),
                    )
                    target_pct = (
                        self._charge_anchor_pct
                        + (100.0 - self._charge_anchor_pct) * frac
                    )
                else:
                    target_pct = energy_based_pct

                # Strictly non-decreasing while charging (and never drops on plug-in),
                # but stay below 100% while charging current is still flowing.
                effective_pct = (
                    max(self._last_pct, target_pct)
                    if self._last_pct is not None
                    else target_pct
                )
                if (
                    sample.status == "Charging"
                    and sample.current_a is not None
                    and sample.current_a > CHARGE_ZERO_CURRENT_A
                ):
                    effective_pct = min(99.4, effective_pct)
                usable_wh = (effective_pct / 100.0) * usable_full_wh
                if sample.status == "Charging":
                    if self._charge_started_ts is None:
                        self._charge_started_ts = sample.ts
                    charge_elapsed_s = max(0.0, sample.ts - self._charge_started_ts)
                    if (
                        sample.current_a is not None
                        and sample.voltage_v is not None
                        and sample.voltage_v
                        >= model.v_chg_max_v - 0.15 * model.cell_count
                    ):
                        if (
                            not self._cv_history
                            or sample.ts - self._cv_history[-1][0] >= 15.0
                        ):
                            self._cv_history.append((sample.ts, sample.current_a))
                    time_to_full_s = estimate_charging_eta_seconds(
                        energy_wh=sample.energy_wh,
                        full_wh=eff_full_wh,
                        power_w=p_eff,
                        current_a=i_eff,
                        voltage_v=v_eff,
                        model=model,
                        v_nom=v_nom,
                        cv_history=list(self._cv_history),
                        charge_elapsed_s=charge_elapsed_s,
                    )

        r_int_current_ohm = _r_int_at(model.r_int_bins, q_e, model.r_int_ohm)
        psys_scale = (
            model.psys_power_scale
            if model.psys_power_scale is not None
            else DEFAULT_PSYS_POWER_SCALE
        )
        system_power_w: float | None = (
            sample.psys_power_w * psys_scale
            if sample.psys_power_w is not None
            else None
        )
        ac_power_w: float | None = None
        if sample.mains_online and system_power_w is not None:
            if sample.status == "Charging" and sample.power_w is not None:
                ac_power_w = system_power_w + sample.power_w
            elif sample.status == "Discharging" and sample.power_w is not None:
                ac_power_w = max(0.0, system_power_w - sample.power_w)
            else:
                ac_power_w = system_power_w
        effective_pct = max(0.0, min(100.0, effective_pct))
        self._last_pct = effective_pct
        self._last_status = sample.status
        self._last_ts = sample.ts
        self._last_energy_wh = sample.energy_wh
        return {
            "schema_version": SCHEMA_VERSION,
            "updated_at": round(sample.ts, 3),
            "updated_at_iso": datetime.datetime.fromtimestamp(
                sample.ts, datetime.timezone.utc
            ).isoformat(),
            "boot_id": sample.boot_id,
            "battery_id": sample.battery_id,
            "device_name": sample.device_name,
            "status": sample.status,
            "mains_online": sample.mains_online,
            "capacity_level": sample.capacity_level,
            "effective_percent": round(effective_pct, 2),
            "effective_percent_int": int(round(effective_pct)),
            "energy_based_percent": round(energy_based_pct, 2),
            "voltage_based_percent": (
                round(voltage_based_pct, 2) if voltage_based_pct is not None else None
            ),
            "raw_percent": round(sample.raw_pct, 1),
            "energy_wh": round(sample.energy_wh, 3),
            "full_energy_wh": round(sample.full_wh, 3),
            "effective_full_wh": round(eff_full_wh, 3),
            "cutoff_energy_wh": round(cutoff_wh, 3),
            "usable_energy_wh": round(usable_wh, 3),
            "usable_full_wh": round(usable_full_wh, 3),
            "r_int_current_ohm": round(r_int_current_ohm, 4),
            "charge_anchor_energy_wh": (
                round(self._charge_anchor_energy_wh, 3)
                if self._charge_anchor_energy_wh is not None
                else None
            ),
            "charge_anchor_pct": (
                round(self._charge_anchor_pct, 2)
                if self._charge_anchor_pct is not None
                else None
            ),
            "voltage_v": round(sample.voltage_v, 4)
            if sample.voltage_v is not None
            else None,
            "smoothed_voltage_v": round(v_eff, 4) if v_eff is not None else None,
            "current_a": round(sample.current_a, 4)
            if sample.current_a is not None
            else None,
            "power_w": round(sample.power_w, 3) if sample.power_w is not None else None,
            "smoothed_power_w": round(p_eff, 3) if p_eff is not None else None,
            "eta_power_w": round(p_eta, 3) if p_eta is not None else None,
            "psys_power_w": (
                round(sample.psys_power_w, 3)
                if sample.psys_power_w is not None
                else None
            ),
            "system_power_w": (
                round(system_power_w, 3) if system_power_w is not None else None
            ),
            "ac_power_w": round(ac_power_w, 3) if ac_power_w is not None else None,
            "cpu_util": round(sample.cpu_util, 1)
            if sample.cpu_util is not None
            else None,
            "load_1m": round(sample.load_1m, 2) if sample.load_1m is not None else None,
            "temp_c": round(sample.temp_c, 1) if sample.temp_c is not None else None,
            "time_to_empty_s": (
                round(time_to_empty_s, 1) if time_to_empty_s is not None else None
            ),
            "time_to_full_s": (
                round(time_to_full_s, 1) if time_to_full_s is not None else None
            ),
            "model": asdict(model),
        }


def run_daemon(args: argparse.Namespace) -> int:
    state_dir = pathlib.Path(args.state_dir)
    runtime_dir = pathlib.Path(args.runtime_dir)
    power_root = pathlib.Path(args.power_supply_root)
    upower_dir = pathlib.Path(args.upower_dir)
    state_file = runtime_dir / "state.json"

    store = BatteryHistoryStore(state_dir / "history.db")
    evaluator = BatteryStateEvaluator()
    boot_id = read_boot_id()
    evaluator.seed_from_state_file(state_file, boot_id=boot_id, now=time.time())
    stop_requested = False

    def handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    prev_cpu = read_cpu_ticks()
    powercap_root = pathlib.Path(
        getattr(args, "powercap_root", str(DEFAULT_POWERCAP_ROOT))
    )
    psys_init = read_psys_energy_uj(powercap_root)
    prev_psys: tuple[float, int, int] | None = (
        (time.monotonic(), psys_init[0], psys_init[1])
        if psys_init is not None
        else None
    )
    last_db_write = 0.0
    last_fit = 0.0
    last_prune = 0.0
    model: LearnedBatteryModel | None = None
    boot_checked_ids: set[str] = set()
    recorded_charge_complete = False
    boot_id = read_boot_id()

    try:
        while not stop_requested:
            now = time.time()
            cur_cpu = read_cpu_ticks()
            cpu_util = compute_cpu_util(prev_cpu, cur_cpu)
            prev_cpu = cur_cpu

            cur_psys_raw = read_psys_energy_uj(powercap_root)
            cur_psys: tuple[float, int, int] | None = (
                (time.monotonic(), cur_psys_raw[0], cur_psys_raw[1])
                if cur_psys_raw is not None
                else None
            )
            psys_power_w = compute_psys_power_w(prev_psys, cur_psys)
            prev_psys = cur_psys

            bat_dir = find_battery_dir(power_root, args.battery)
            if bat_dir is None:
                time.sleep(15.0)
                continue

            sample = read_raw_sample(
                bat_dir,
                now=now,
                boot_id=boot_id,
                cpu_util=cpu_util,
                load_1m=read_load_1m(),
                psys_power_w=psys_power_w,
            )
            if sample is None:
                time.sleep(10.0)
                continue

            if sample.battery_id not in boot_checked_ids:
                boot_checked_ids.add(sample.battery_id)
                he_path = pathlib.Path(
                    getattr(
                        args,
                        "hibernate_energy_path",
                        str(DEFAULT_HIBERNATE_ENERGY_PATH),
                    )
                )
                if store.detect_previous_boot_cutoff(
                    sample.battery_id,
                    boot_id,
                    hibernate_energy_path=he_path,
                ):
                    print(
                        f"Detected unclean discharging cutoff from previous boot for {sample.battery_id}",
                        flush=True,
                    )
                imported = store.bootstrap_from_upower(sample, upower_dir)
                if imported > 0:
                    print(
                        f"Bootstrapped {imported} historical UPower samples for {sample.battery_id}",
                        flush=True,
                    )

            # Record charge termination once per charge cycle.
            if sample.status == "Discharging":
                recorded_charge_complete = False
            elif not recorded_charge_complete and model is not None:
                at_full = (
                    sample.status == "Full"
                    or (
                        sample.status == "Not charging"
                        and (
                            sample.raw_pct >= 75.0
                            or (
                                sample.voltage_v is not None
                                and sample.voltage_v >= 4.05 * model.cell_count
                            )
                        )
                    )
                    or (
                        sample.status == "Charging"
                        and sample.current_a is not None
                        and sample.current_a <= CHARGE_ZERO_CURRENT_A
                        and sample.voltage_v is not None
                        and sample.voltage_v >= 4.10 * model.cell_count
                    )
                )
                if at_full:
                    store.insert_event(
                        ts=now,
                        boot_id=boot_id,
                        battery_id=sample.battery_id,
                        kind="charge_complete",
                        energy_wh=sample.energy_wh,
                        full_wh=sample.full_wh,
                        voltage_v=sample.voltage_v,
                        current_a=sample.current_a,
                        power_w=sample.power_w,
                    )
                    recorded_charge_complete = True
                    last_fit = 0.0

            # Persist rolling sample periodically (faster while discharging/charging).
            db_interval = (
                args.db_sample_interval
                if sample.status in ("Discharging", "Charging")
                else max(60.0, args.db_sample_interval * 4.0)
            )
            if now - last_db_write >= db_interval:
                store.insert_sample(sample)
                last_db_write = now

            if now - last_prune >= 3600.0:
                store.prune(now, args.retention_days)
                last_prune = now

            if (
                model is None
                or model.battery_id != sample.battery_id
                or now - last_fit >= args.refit_interval
            ):
                model = fit_battery_model(
                    store, sample, now=now, lookback_days=args.retention_days
                )
                last_fit = now

            state = evaluator.evaluate(sample, model)
            _atomic_write_json(state_file, state)

            if args.once:
                break

            if sample.status == "Discharging" and state["effective_percent"] <= 15.0:
                sleep_s = 1.0
            elif sample.status in ("Discharging", "Charging"):
                sleep_s = float(args.poll_interval)
            else:
                sleep_s = max(10.0, float(args.poll_interval) * 3.0)

            deadline = time.time() + sleep_s
            while not stop_requested and time.time() < deadline:
                time.sleep(min(0.5, max(0.05, deadline - time.time())))
    finally:
        store.close()
    return 0


SLEEP_UNITS: tuple[str, ...] = (
    "systemd-hibernate.service",
    "systemd-suspend-then-hibernate.service",
    "systemd-hybrid-sleep.service",
    "systemd-suspend.service",
)


def inspect_systemd_sleep_outcome(
    start_mono_s: float | None,
    *,
    systemctl_bin: str = "systemctl",
) -> tuple[str, str | None]:
    """Classify the just-finished systemd sleep unit as complete or aborted."""
    try:
        proc = subprocess.run(
            [
                systemctl_bin,
                "show",
                "--property=Id",
                "--property=Result",
                "--property=ExecMainStatus",
                "--property=ExecMainExitTimestampMonotonic",
                *SLEEP_UNITS,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
    except (OSError, subprocess.SubprocessError):
        return ("hibernate_complete", None)

    if proc.returncode != 0 or not proc.stdout.strip():
        return ("hibernate_complete", None)

    best: tuple[int, str, str, int] | None = None
    min_exit_us = (
        int((start_mono_s - 2.0) * 1_000_000) if start_mono_s is not None else 1
    )

    for block in proc.stdout.strip().split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            fields[k.strip()] = v.strip()
        unit_id = fields.get("Id")
        if not unit_id:
            continue
        try:
            exit_us = int(fields.get("ExecMainExitTimestampMonotonic") or "0")
            status = int(fields.get("ExecMainStatus") or "0")
        except ValueError:
            continue
        if exit_us < min_exit_us:
            continue
        result = fields.get("Result") or ""
        if best is None or exit_us > best[0]:
            best = (exit_us, unit_id, result, status)

    if best is None:
        return ("hibernate_complete", None)

    _, unit_id, result, status = best
    succeeded = result == "success" and status == 0
    if unit_id == "systemd-suspend.service":
        return ("suspend_complete" if succeeded else "suspend_abort", unit_id)
    return ("hibernate_complete" if succeeded else "hibernate_abort", unit_id)


def cmd_record_event(args: argparse.Namespace) -> int:
    state_dir = pathlib.Path(args.state_dir)
    power_root = pathlib.Path(args.power_supply_root)
    bat_dir = find_battery_dir(power_root, args.battery)
    if bat_dir is None:
        return 0
    now = time.time()
    boot_id = read_boot_id()
    sample = read_raw_sample(bat_dir, now=now, boot_id=boot_id)
    if sample is None:
        return 0

    store = BatteryHistoryStore(state_dir / "history.db")
    try:
        kind = args.kind
        if kind == "hibernate-start":
            store.insert_event(
                ts=now,
                boot_id=boot_id,
                battery_id=sample.battery_id,
                kind="hibernate_start",
                energy_wh=sample.energy_wh,
                full_wh=sample.full_wh,
                voltage_v=sample.voltage_v,
                current_a=sample.current_a,
                power_w=sample.power_w,
                meta={
                    "monotonic_s": time.monotonic(),
                    "status": sample.status,
                    "mains_online": sample.mains_online,
                    "start_ts": now,
                },
            )
        elif kind == "hibernate-resume":
            starts = store.fetch_events(
                sample.battery_id, kind="hibernate_start", since_ts=now - 7 * 86400.0
            )
            duration_s: float | None = None
            raw_resume_delta_wh: float | None = None
            start_mono_s: float | None = None
            start_ts: float | None = None
            start_status: str | None = None
            start_mains: bool | None = None
            if starts:
                last = starts[-1]
                if last["boot_id"] == boot_id:
                    start_ts = float(last["ts"])
                    meta = json.loads(last["meta_json"]) if last["meta_json"] else {}
                    start_mono = meta.get("monotonic_s")
                    if isinstance(start_mono, (int, float)):
                        start_mono_s = float(start_mono)
                        elapsed = time.monotonic() - start_mono_s
                        if 2.0 <= elapsed <= 600.0:
                            duration_s = elapsed
                    if isinstance(meta.get("status"), str):
                        start_status = meta["status"]
                    if isinstance(meta.get("mains_online"), bool):
                        start_mains = meta["mains_online"]
                    if last["energy_wh"] is not None:
                        raw_resume_delta_wh = (
                            float(last["energy_wh"]) - sample.energy_wh
                        )

            sleep_outcome = getattr(args, "sleep_outcome", "auto")
            outcome_map = {
                "complete": "hibernate_complete",
                "abort": "hibernate_abort",
                "suspend-complete": "suspend_complete",
                "suspend-abort": "suspend_abort",
            }
            sleep_unit: str | None = None
            if sleep_outcome in outcome_map:
                event_kind = outcome_map[sleep_outcome]
            else:
                event_kind, sleep_unit = inspect_systemd_sleep_outcome(start_mono_s)

            wall_duration_s = (now - start_ts) if start_ts is not None else None
            energy_wh: float | None = None
            event_meta: dict[str, Any] = {
                "resume_status": sample.status,
                "resume_mains_online": sample.mains_online,
            }
            if sleep_unit:
                event_meta["sleep_unit"] = sleep_unit
            if wall_duration_s is not None:
                event_meta["wall_duration_s"] = round(wall_duration_s, 2)
            if raw_resume_delta_wh is not None:
                event_meta["raw_resume_delta_wh"] = round(raw_resume_delta_wh, 4)

            he_path = pathlib.Path(
                getattr(
                    args, "hibernate_energy_path", str(DEFAULT_HIBERNATE_ENERGY_PATH)
                )
            )
            krec = (
                read_kernel_hibernate_record(he_path)
                if event_kind == "hibernate_complete"
                else None
            )
            krec_matched = False
            if krec is not None:
                prep_s = krec["prepare_wall_ns"] / 1_000_000_000.0
                poff_s = krec["poweroff_wall_ns"] / 1_000_000_000.0
                if poff_s <= now + 60.0 and (
                    start_ts is None or prep_s >= start_ts - 60.0
                ):
                    krec_matched = True

            if krec_matched and krec is not None:
                cached_scale = store.get_meta(f"psys_power_scale:{sample.battery_id}")
                try:
                    psys_scale = (
                        max(1.0, min(1.6, float(cached_scale)))
                        if cached_scale is not None
                        else DEFAULT_PSYS_POWER_SCALE
                    )
                except ValueError:
                    psys_scale = DEFAULT_PSYS_POWER_SCALE

                total_s = krec["total_ms"] / 1000.0
                if 1.0 <= total_s <= 600.0:
                    duration_s = total_s

                psys_total_wh: float | None = None
                psys_write_wh: float | None = None
                if krec.get("psys_valid") == 1 and krec.get("psys_total_uj", 0) > 0:
                    psys_total_wh = (
                        krec["psys_total_uj"] / 3_600_000_000.0
                    ) * psys_scale
                    if krec.get("psys_write_uj", 0) > 0:
                        psys_write_wh = (
                            krec["psys_write_uj"] / 3_600_000_000.0
                        ) * psys_scale

                bat_pre_wh: float | None = None
                if krec.get("bat_valid") == 1:
                    bat_pre_wh = krec["bat_delta_uwh"] / 1_000_000.0

                ac_start = krec.get("ac_online_start") == 1
                ac_end = krec.get("ac_online_end") == 1
                st_start = str(krec.get("bat_start_status") or "Unknown")
                st_end = str(krec.get("bat_end_status") or "Unknown")
                ac_during = (
                    ac_start
                    or ac_end
                    or (st_start not in ("Discharging", "Unknown"))
                    or (st_end not in ("Discharging", "Unknown"))
                )

                ac_added_wh: float | None = None
                if ac_during:
                    if psys_total_wh is not None and psys_total_wh > 0.01:
                        energy_wh = psys_total_wh
                        energy_source = "kernel_psys_ac"
                        if bat_pre_wh is not None:
                            ac_added_wh = max(0.0, psys_total_wh - bat_pre_wh)
                    else:
                        energy_source = "excluded_ac_no_psys"
                else:
                    ac_added_wh = 0.0
                    valid_bat = bat_pre_wh is not None and bat_pre_wh > 0.01
                    valid_psys = psys_total_wh is not None and psys_total_wh > 0.01
                    if (
                        valid_bat
                        and valid_psys
                        and bat_pre_wh is not None
                        and psys_total_wh is not None
                    ):
                        energy_wh = max(bat_pre_wh, psys_total_wh)
                        energy_source = "kernel_battery_and_psys"
                    elif valid_bat and bat_pre_wh is not None:
                        energy_wh = bat_pre_wh
                        energy_source = "kernel_battery"
                    elif valid_psys and psys_total_wh is not None:
                        energy_wh = psys_total_wh
                        energy_source = "kernel_psys"
                    else:
                        energy_source = "excluded_kernel_empty"

                event_meta.update(
                    {
                        "energy_source": energy_source,
                        "kernel_source": krec.get("source"),
                        "kernel_total_ms": krec["total_ms"],
                        "kernel_prealloc_ms": krec["prealloc_ms"],
                        "kernel_write_ms": krec["write_ms"],
                        "ac_online_start": ac_start,
                        "ac_online_end": ac_end,
                        "psys_scale_used": round(psys_scale, 4),
                    }
                )
                if psys_total_wh is not None:
                    event_meta["psys_total_wh"] = round(psys_total_wh, 4)
                if psys_write_wh is not None:
                    event_meta["psys_write_wh"] = round(psys_write_wh, 4)
                if bat_pre_wh is not None:
                    event_meta["bat_pre_poweroff_wh"] = round(bat_pre_wh, 4)
                if ac_added_wh is not None:
                    event_meta["ac_added_wh"] = round(ac_added_wh, 4)
            elif event_kind == "hibernate_complete":
                ac_contaminated = (
                    (start_mains is True)
                    or sample.mains_online
                    or (start_status is not None and start_status != "Discharging")
                    or (sample.status != "Discharging")
                )
                if sleep_unit == "systemd-suspend-then-hibernate.service":
                    event_meta["energy_source"] = "excluded_suspend_then_hibernate"
                elif ac_contaminated:
                    event_meta["energy_source"] = "excluded_ac"
                elif wall_duration_s is not None and wall_duration_s > 1800.0:
                    event_meta["energy_source"] = "excluded_long_off"
                elif raw_resume_delta_wh is not None and raw_resume_delta_wh > 0.0:
                    energy_wh = raw_resume_delta_wh
                    event_meta["energy_source"] = "resume_battery_only"
                else:
                    event_meta["energy_source"] = "excluded_nonpositive"
            else:
                event_meta["energy_source"] = "excluded_abort"

            store.insert_event(
                ts=now,
                boot_id=boot_id,
                battery_id=sample.battery_id,
                kind=event_kind,
                energy_wh=energy_wh,
                full_wh=sample.full_wh,
                voltage_v=sample.voltage_v,
                duration_s=duration_s,
                meta=event_meta,
            )
        elif kind == "clean-shutdown":
            store.insert_event(
                ts=now,
                boot_id=boot_id,
                battery_id=sample.battery_id,
                kind="clean_shutdown",
                energy_wh=sample.energy_wh,
                full_wh=sample.full_wh,
                voltage_v=sample.voltage_v,
            )
    finally:
        store.close()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state_file = pathlib.Path(args.runtime_dir) / "state.json"
    if not state_file.is_file():
        print(f"No battery profile state at {state_file}", file=sys.stderr)
        return 1
    data = json.loads(state_file.read_text(encoding="utf-8"))
    if args.json:
        print(json.dumps(data, indent=2))
        return 0

    m = data.get("model") or {}
    print(f"Battery:        {data.get('battery_id')} ({data.get('device_name')})")
    print(f"Status:         {data.get('status')}")
    print(
        f"Effective:      {data.get('effective_percent')}% "
        f"(energy={data.get('energy_based_percent')}%, "
        f"voltage={data.get('voltage_based_percent')}%, "
        f"raw={data.get('raw_percent')}%)"
    )
    print(
        f"Energy:         {data.get('usable_energy_wh'):.2f} / "
        f"{data.get('usable_full_wh'):.2f} Wh usable "
        f"(raw {data.get('energy_wh'):.2f} / {data.get('effective_full_wh'):.2f} Wh, "
        f"cutoff {data.get('cutoff_energy_wh'):.2f} Wh)"
    )
    print(
        f"Electrical:     {data.get('voltage_v')} V | "
        f"{data.get('power_w')} W | {data.get('current_a')} A"
    )
    if data.get("system_power_w") is not None:
        ac_str = (
            f" | AC {data.get('ac_power_w')} W"
            if data.get("ac_power_w") is not None
            else ""
        )
        print(
            f"Platform load:  {data.get('system_power_w')} W "
            f"(psys {data.get('psys_power_w')} W{ac_str})"
        )
    now_ts = data.get("updated_at")
    base_ts = float(now_ts) if isinstance(now_ts, (int, float)) else time.time()
    if data.get("time_to_empty_s") is not None:
        eta_s = float(data["time_to_empty_s"])
        target = datetime.datetime.fromtimestamp(base_ts + eta_s).astimezone()
        print(
            f"Time to 0%:     {eta_s / 60.0:.1f} min (at {target.strftime('%H:%M %Z')})"
        )
    if data.get("time_to_full_s") is not None:
        eta_s = float(data["time_to_full_s"])
        target = datetime.datetime.fromtimestamp(base_ts + eta_s).astimezone()
        print(
            f"Time to 100%:   {eta_s / 60.0:.1f} min (at {target.strftime('%H:%M %Z')})"
        )
    r_now = data.get("r_int_current_ohm")
    r_now_suffix = f" (now {r_now} ohm)" if r_now is not None else ""
    print(
        f"Learned model:  {m.get('cell_count')}S, R_int={m.get('r_int_ohm')} ohm{r_now_suffix}, "
        f"V_cut={m.get('v_cutoff_v')} V, V_ocv_full={m.get('v_ocv_full_v')} V, "
        f"I_term={m.get('i_term_a')} A, samples={m.get('sample_count')} "
        f"({m.get('confidence')})"
    )
    r_bins = m.get("r_int_bins")
    if isinstance(r_bins, list) and r_bins:
        bin_str = ", ".join(
            f"{int(round(float(q) * 100))}%={float(r):.3f}" for q, r in r_bins
        )
        print(f"R_int(SoC):     {bin_str} ohm")
    last_hib = m.get("last_hibernate")
    if isinstance(last_hib, dict):
        parts: list[str] = []
        if last_hib.get("energy_wh") is not None:
            parts.append(f"{last_hib['energy_wh']} Wh")
        if last_hib.get("duration_s") is not None:
            parts.append(f"{last_hib['duration_s']} s")
        if last_hib.get("kernel_write_ms") is not None:
            parts.append(f"write {last_hib['kernel_write_ms']} ms")
        if last_hib.get("ac_added_wh") is not None:
            parts.append(f"AC +{last_hib['ac_added_wh']} Wh")
        if last_hib.get("energy_source"):
            parts.append(f"[{last_hib['energy_source']}]")
        if parts:
            print(f"Last hibernate: {' | '.join(parts)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="battery-profiler",
        description="Adaptive battery profiling daemon and calibrated percentage estimator.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_daemon = sub.add_parser(
        "daemon", help="Run the continuous battery profiler daemon."
    )
    p_daemon.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p_daemon.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR))
    p_daemon.add_argument("--power-supply-root", default=str(DEFAULT_POWER_SUPPLY_ROOT))
    p_daemon.add_argument("--powercap-root", default=str(DEFAULT_POWERCAP_ROOT))
    p_daemon.add_argument("--upower-dir", default=str(DEFAULT_UPOWER_DIR))
    p_daemon.add_argument("--battery", default=None)
    p_daemon.add_argument("--poll-interval", type=float, default=5.0)
    p_daemon.add_argument("--db-sample-interval", type=float, default=15.0)
    p_daemon.add_argument("--refit-interval", type=float, default=120.0)
    p_daemon.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)
    p_daemon.add_argument("--once", action="store_true")
    p_daemon.set_defaults(func=run_daemon)

    p_event = sub.add_parser(
        "record-event", help="Record a sleep or shutdown lifecycle event."
    )
    p_event.add_argument(
        "kind", choices=["hibernate-start", "hibernate-resume", "clean-shutdown"]
    )
    p_event.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p_event.add_argument("--power-supply-root", default=str(DEFAULT_POWER_SUPPLY_ROOT))
    p_event.add_argument("--battery", default=None)
    p_event.add_argument(
        "--hibernate-energy-path", default=str(DEFAULT_HIBERNATE_ENERGY_PATH)
    )
    p_event.add_argument(
        "--sleep-outcome",
        choices=["auto", "complete", "abort", "suspend-complete", "suspend-abort"],
        default="auto",
    )
    p_event.set_defaults(func=cmd_record_event)

    p_status = sub.add_parser(
        "status", help="Inspect current calibrated battery state."
    )
    p_status.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR))
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
