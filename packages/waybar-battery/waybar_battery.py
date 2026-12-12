#!/usr/bin/env python3
"""Report floor-calibrated laptop battery percentage for Waybar."""

from __future__ import annotations

import argparse
import json
import pathlib
from dataclasses import dataclass
from typing import Any

LEVEL_ICONS = ("\uf244", "\uf243", "\uf242", "\uf241", "\uf240")
CHARGING_ICON = "\uf5e7"
PLUGGED_ICON = "\uf1e6"
MIN_RATE_WATTS = 0.5


@dataclass(frozen=True)
class BatteryReading:
    """Raw measurements read from a sysfs power_supply battery directory."""

    name: str
    status: str
    energy_wh: float
    full_wh: float
    raw_percent: int
    voltage_v: float | None
    power_w: float | None
    current_a: float | None = None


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


def find_battery_dir(
    power_supply_root: pathlib.Path = pathlib.Path("/sys/class/power_supply"),
    battery_name: str | None = None,
) -> pathlib.Path | None:
    """Return the sysfs directory for the requested or auto-detected system battery."""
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


def read_battery(bat_dir: pathlib.Path) -> BatteryReading | None:
    """Read energy, capacity, voltage, and power from a sysfs battery directory."""
    status = _read_text(bat_dir / "status") or "Unknown"
    voltage_uv = _read_int(bat_dir / "voltage_now")
    voltage_v = (
        voltage_uv / 1_000_000.0 if voltage_uv is not None and voltage_uv > 0 else None
    )

    energy_now = _read_int(bat_dir / "energy_now")
    energy_full = _read_int(bat_dir / "energy_full")
    if energy_now is not None and energy_full is not None and energy_full > 0:
        energy_wh = max(0.0, energy_now / 1_000_000.0)
        full_wh = energy_full / 1_000_000.0
    else:
        charge_now = _read_int(bat_dir / "charge_now")
        charge_full = _read_int(bat_dir / "charge_full")
        if charge_now is None or charge_full is None or charge_full <= 0:
            return None
        v_nom_uv = _read_int(bat_dir / "voltage_min_design") or voltage_uv
        if v_nom_uv is None or v_nom_uv <= 0:
            return None
        v_nom = v_nom_uv / 1_000_000.0
        energy_wh = max(0.0, (charge_now / 1_000_000.0) * v_nom)
        full_wh = (charge_full / 1_000_000.0) * v_nom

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
    raw_capacity = _read_int(bat_dir / "capacity")
    if raw_capacity is None:
        raw_percent = max(0, min(100, round(100.0 * energy_wh / full_wh)))
    else:
        raw_percent = max(0, min(100, raw_capacity))

    return BatteryReading(
        name=bat_dir.name,
        status=status,
        energy_wh=energy_wh,
        full_wh=full_wh,
        raw_percent=raw_percent,
        voltage_v=voltage_v,
        power_w=power_w,
        current_a=current_a,
    )


def format_duration(hours: float) -> str:
    """Format a duration in hours as 'Xh YYm' or 'Ym'."""
    total_minutes = round(max(0.0, hours) * 60.0)
    if total_minutes <= 0:
        return "0m"
    whole_hours, minutes = divmod(total_minutes, 60)
    if whole_hours > 0:
        return f"{whole_hours}h {minutes:02d}m"
    return f"{minutes}m"


def select_level_icon(percent: int) -> str:
    """Pick the Waybar battery level glyph for a 0..100 percentage."""
    clamped = max(0, min(100, percent))
    index = min(len(LEVEL_ICONS) - 1, clamped * len(LEVEL_ICONS) // 101)
    return LEVEL_ICONS[index]


def format_waybar_payload(
    reading: BatteryReading | None,
    *,
    empty_energy_wh: float = 0.0,
    critical_voltage: float | None = None,
    warning_percent: int = 30,
    critical_percent: int = 15,
) -> dict[str, Any]:
    """Build the JSON object consumed by Waybar's custom module."""
    if reading is None:
        return {"text": "", "class": []}

    floor_wh = max(0.0, empty_energy_wh)
    usable_wh = max(0.0, reading.energy_wh - floor_wh)
    usable_full_wh = max(0.0, reading.full_wh - floor_wh)
    if usable_full_wh <= 0.0:
        percent = 0
    else:
        percent = max(0, min(100, round(100.0 * usable_wh / usable_full_wh)))

    status = reading.status
    voltage_critical = (
        status == "Discharging"
        and critical_voltage is not None
        and reading.voltage_v is not None
        and reading.voltage_v <= critical_voltage
    )

    if status == "Charging":
        icon = CHARGING_ICON
    elif status == "Not charging":
        icon = PLUGGED_ICON
    else:
        icon = select_level_icon(percent)

    classes: list[str] = []
    if status == "Charging":
        classes.append("charging")
    elif status == "Not charging":
        classes.append("plugged")
    elif status == "Full":
        classes.append("full")
    elif status == "Discharging":
        if percent <= critical_percent or voltage_critical:
            classes.append("critical")
        elif percent <= warning_percent:
            classes.append("warning")

    tooltip_lines = [
        f"Usable: {percent}% ({usable_wh:.1f} / {usable_full_wh:.1f} Wh above {floor_wh:.1f} Wh floor)",
        f"Raw: {reading.raw_percent}% ({reading.energy_wh:.1f} / {reading.full_wh:.1f} Wh)",
    ]

    metrics: list[str] = []
    if reading.voltage_v is not None:
        if voltage_critical and critical_voltage is not None:
            metrics.append(
                f"Voltage: {reading.voltage_v:.2f} V (critical <= {critical_voltage:g} V)"
            )
        else:
            metrics.append(f"Voltage: {reading.voltage_v:.2f} V")
    rate_label = (
        "Charging"
        if status == "Charging"
        else "Discharging"
        if status == "Discharging"
        else "Power"
    )
    current_a = reading.current_a
    if (
        current_a is None
        and reading.power_w is not None
        and reading.voltage_v is not None
        and reading.voltage_v > 0
    ):
        current_a = reading.power_w / reading.voltage_v
    if reading.power_w is not None:
        if current_a is not None:
            metrics.append(f"{rate_label}: {reading.power_w:.1f} W ({current_a:.2f} A)")
        else:
            metrics.append(f"{rate_label}: {reading.power_w:.1f} W")
    elif current_a is not None:
        metrics.append(f"{rate_label}: {current_a:.2f} A")
    if metrics:
        tooltip_lines.append(" | ".join(metrics))

    if reading.power_w is not None and reading.power_w > MIN_RATE_WATTS:
        if status == "Discharging":
            if usable_wh <= 0.0:
                tooltip_lines.append("Time to floor: 0m (at floor)")
            else:
                tooltip_lines.append(
                    f"Time to floor: {format_duration(usable_wh / reading.power_w)}"
                )
        elif status == "Charging":
            to_full_wh = max(0.0, reading.full_wh - reading.energy_wh)
            line = f"Time to full: {format_duration(to_full_wh / reading.power_w)}"
            if reading.energy_wh < floor_wh:
                to_floor = format_duration(
                    (floor_wh - reading.energy_wh) / reading.power_w
                )
                line += f" ({to_floor} to floor)"
            tooltip_lines.append(line)

    return {
        "text": f"{percent}% {icon}",
        "tooltip": "\n".join(tooltip_lines),
        "class": classes,
        "percentage": percent,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="waybar-battery",
        description="Report floor-calibrated laptop battery percentage for Waybar.",
    )
    parser.add_argument(
        "--battery",
        default=None,
        help="Power supply name under --power-supply-root (auto-detect when omitted).",
    )
    parser.add_argument(
        "--power-supply-root",
        default="/sys/class/power_supply",
        help="Sysfs power_supply directory.",
    )
    parser.add_argument(
        "--empty-energy-wh",
        type=float,
        default=0.0,
        help="Energy floor (Wh) reported as 0%% usable charge.",
    )
    parser.add_argument(
        "--critical-voltage",
        type=float,
        default=None,
        help="Discharging pack voltage (V) at or below which status becomes critical.",
    )
    parser.add_argument(
        "--warning-percent",
        type=int,
        default=30,
        help="Calibrated percentage at or below which warning state activates.",
    )
    parser.add_argument(
        "--critical-percent",
        type=int,
        default=15,
        help="Calibrated percentage at or below which critical state activates.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    bat_dir = find_battery_dir(pathlib.Path(args.power_supply_root), args.battery)
    reading = read_battery(bat_dir) if bat_dir is not None else None
    payload = format_waybar_payload(
        reading,
        empty_energy_wh=args.empty_energy_wh,
        critical_voltage=args.critical_voltage,
        warning_percent=args.warning_percent,
        critical_percent=args.critical_percent,
    )
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
