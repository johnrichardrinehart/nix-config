#!/usr/bin/env python3
"""Report battery-profiler calibrated percentage and CC-CV ETA for Waybar."""

from __future__ import annotations

import argparse
import datetime
import html
import os
import signal
import json
import pathlib
import time
from dataclasses import dataclass
from typing import Any

LEVEL_ICONS = ("\uf244", "\uf243", "\uf242", "\uf241", "\uf240")
CHARGING_ICON = "\uf5e7"
CHARGING_STRUCK_ICON = f"<s>{CHARGING_ICON}</s>"
MIN_RATE_WATTS = 0.5
DEFAULT_STATE_FILE = "/run/battery-profile/state.json"
MAX_STATE_AGE_SECONDS = 60.0
DISPLAY_MODES = ("percent", "time", "energy_voltage")


@dataclass(frozen=True)
class DisplayBatteryState:
    """Normalized battery snapshot ready for Waybar JSON formatting."""

    status: str
    effective_percent: int
    raw_percent: int
    usable_wh: float
    usable_full_wh: float
    cutoff_wh: float
    energy_wh: float
    full_wh: float
    voltage_v: float | None
    power_w: float | None
    current_a: float | None
    time_to_empty_s: float | None
    time_to_full_s: float | None
    model_summary: str | None = None
    mains_online: bool = False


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


def is_mains_online(
    power_supply_root: pathlib.Path = pathlib.Path("/sys/class/power_supply"),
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


def read_profiler_state(
    state_file: pathlib.Path,
    *,
    now: float | None = None,
    max_age_seconds: float = MAX_STATE_AGE_SECONDS,
) -> DisplayBatteryState | None:
    """Read fresh calibrated state published by battery-profiler."""
    if not state_file.is_file():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    updated_at = data.get("updated_at")
    if not isinstance(updated_at, (int, float)):
        return None
    ts_now = time.time() if now is None else now
    if abs(ts_now - float(updated_at)) > max_age_seconds:
        return None

    eff_pct = data.get("effective_percent")
    if not isinstance(eff_pct, (int, float)):
        return None
    raw_pct = data.get("raw_percent")
    energy_wh = float(data.get("energy_wh") or 0.0)
    full_wh = float(data.get("effective_full_wh") or data.get("full_energy_wh") or 0.0)
    cutoff_wh = float(data.get("cutoff_energy_wh") or 0.0)
    usable_wh = float(data.get("usable_energy_wh") or 0.0)
    usable_full_wh = float(data.get("usable_full_wh") or 0.0)

    voltage_v = data.get("voltage_v")
    power_w = data.get("power_w")
    current_a = data.get("current_a")
    tte = data.get("time_to_empty_s")
    ttf = data.get("time_to_full_s")

    model = data.get("model")
    model_summary: str | None = None
    if isinstance(model, dict):
        cells = model.get("cell_count")
        r_int = model.get("r_int_ohm")
        v_cut = model.get("v_cutoff_v")
        conf = model.get("confidence")
        parts: list[str] = []
        if isinstance(cells, int):
            parts.append(f"{cells}S")
        if isinstance(r_int, (int, float)):
            parts.append(f"R_int {float(r_int):.2f} \u03a9")
        if isinstance(v_cut, (int, float)):
            parts.append(f"V_cut {float(v_cut):.1f} V")
        if parts:
            suffix = f" ({conf})" if conf else ""
            model_summary = f"Profile: {' | '.join(parts)}{suffix}"

    raw_mains = data.get("mains_online")
    mains_online = raw_mains if isinstance(raw_mains, bool) else False

    return DisplayBatteryState(
        status=str(data.get("status") or "Unknown"),
        effective_percent=max(0, min(100, int(round(float(eff_pct))))),
        raw_percent=max(
            0,
            min(
                100,
                int(round(float(raw_pct)))
                if isinstance(raw_pct, (int, float))
                else int(round(float(eff_pct))),
            ),
        ),
        usable_wh=usable_wh,
        usable_full_wh=usable_full_wh,
        cutoff_wh=cutoff_wh,
        energy_wh=energy_wh,
        full_wh=full_wh,
        voltage_v=float(voltage_v) if isinstance(voltage_v, (int, float)) else None,
        power_w=float(power_w) if isinstance(power_w, (int, float)) else None,
        current_a=float(current_a) if isinstance(current_a, (int, float)) else None,
        time_to_empty_s=float(tte) if isinstance(tte, (int, float)) else None,
        time_to_full_s=float(ttf) if isinstance(ttf, (int, float)) else None,
        model_summary=model_summary,
        mains_online=mains_online,
    )


def read_sysfs_fallback(bat_dir: pathlib.Path) -> DisplayBatteryState | None:
    """Fallback direct sysfs reading when battery-profiler state is absent."""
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
    raw_percent = (
        max(0, min(100, raw_capacity))
        if raw_capacity is not None
        else max(0, min(100, round(100.0 * energy_wh / full_wh)))
    )

    tte: float | None = None
    ttf: float | None = None
    if power_w is not None and power_w > MIN_RATE_WATTS:
        if status == "Discharging":
            tte = max(0.0, (energy_wh / power_w) * 3600.0)
        elif status == "Charging":
            ttf = max(0.0, (max(0.0, full_wh - energy_wh) / power_w) * 3600.0)

    return DisplayBatteryState(
        status=status,
        effective_percent=raw_percent,
        raw_percent=raw_percent,
        usable_wh=energy_wh,
        usable_full_wh=full_wh,
        cutoff_wh=0.0,
        energy_wh=energy_wh,
        full_wh=full_wh,
        voltage_v=voltage_v,
        power_w=power_w,
        current_a=current_a,
        time_to_empty_s=tte,
        time_to_full_s=ttf,
        model_summary=None,
        mains_online=is_mains_online(bat_dir.parent),
    )


def format_duration_seconds(seconds: float) -> str:
    """Format a duration in seconds as 'Xh YYm' or 'Ym'."""
    total_minutes = round(max(0.0, seconds) / 60.0)
    if total_minutes <= 0:
        return "0m"
    whole_hours, minutes = divmod(total_minutes, 60)
    if whole_hours > 0:
        return f"{whole_hours}h {minutes:02d}m"
    return f"{minutes}m"


def format_local_clock(seconds_from_now: float, *, now: float | None = None) -> str:
    """Format the local clock time (HH:MM) after adding seconds_from_now."""
    base = time.time() if now is None else now
    target = datetime.datetime.fromtimestamp(
        base + max(0.0, seconds_from_now)
    ).astimezone()
    return target.strftime("%H:%M")


def default_mode_file() -> pathlib.Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return pathlib.Path(runtime_dir) / "waybar-battery-mode"
    return pathlib.Path(f"/tmp/waybar-battery-mode-{os.getuid()}")


def default_pid_file() -> pathlib.Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return pathlib.Path(runtime_dir) / "waybar-battery.pid"
    return pathlib.Path(f"/tmp/waybar-battery-{os.getuid()}.pid")


def read_display_mode(mode_file: pathlib.Path) -> str:
    try:
        raw = mode_file.read_text(encoding="utf-8").strip()
    except OSError:
        return DISPLAY_MODES[0]
    return raw if raw in DISPLAY_MODES else DISPLAY_MODES[0]


def write_display_mode(mode_file: pathlib.Path, mode: str) -> None:
    mode_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = mode_file.with_suffix(".tmp")
    tmp.write_text(f"{mode}\n", encoding="utf-8")
    tmp.replace(mode_file)


def cycle_display_mode(mode_file: pathlib.Path) -> str:
    current = read_display_mode(mode_file)
    next_mode = DISPLAY_MODES[(DISPLAY_MODES.index(current) + 1) % len(DISPLAY_MODES)]
    write_display_mode(mode_file, next_mode)
    return next_mode


def write_pid_file(pid_file: pathlib.Path) -> None:
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = pid_file.with_suffix(".tmp")
    tmp.write_text(f"{os.getpid()}\n", encoding="utf-8")
    tmp.replace(pid_file)


def cleanup_pid_file(pid_file: pathlib.Path) -> None:
    try:
        if pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
            pid_file.unlink(missing_ok=True)
    except OSError:
        pass


def select_level_icon(percent: int) -> str:
    """Pick the Waybar battery level glyph for a 0..100 percentage."""
    clamped = max(0, min(100, percent))
    index = min(len(LEVEL_ICONS) - 1, clamped * len(LEVEL_ICONS) // 101)
    return LEVEL_ICONS[index]


def format_waybar_payload(
    state: DisplayBatteryState | None,
    *,
    warning_percent: int = 30,
    critical_percent: int = 15,
    mode: str = "percent",
    now: float | None = None,
) -> dict[str, Any]:
    """Build the JSON object consumed by Waybar's custom/battery module."""
    if state is None:
        return {"text": "", "class": []}

    percent = max(0, min(100, state.effective_percent))
    status = state.status
    mains_online = state.mains_online
    plugged_discharging = status == "Discharging" and mains_online
    plugged_idle = status == "Not charging" or (
        status not in ("Charging", "Discharging", "Full") and mains_online
    )

    if status == "Charging":
        icon = CHARGING_ICON
    elif plugged_discharging or plugged_idle:
        icon = CHARGING_STRUCK_ICON
    else:
        icon = select_level_icon(percent)

    classes: list[str] = []
    if status == "Charging":
        classes.append("charging")
    elif plugged_discharging:
        classes.append("plugged-discharging")
        if percent <= critical_percent:
            classes.append("critical")
        elif percent <= warning_percent:
            classes.append("warning")
    elif plugged_idle:
        classes.append("plugged")
    elif status == "Full":
        classes.append("full")
    elif status == "Discharging":
        if percent <= critical_percent:
            classes.append("critical")
        elif percent <= warning_percent:
            classes.append("warning")

    raw_energy_d = round(state.energy_wh, 1)
    raw_full_d = round(state.full_wh, 1)
    cutoff_d = round(state.cutoff_wh, 1)
    usable_full_d = max(0.0, round(raw_full_d - cutoff_d, 1))
    energy_minus_cutoff = max(0.0, state.energy_wh - state.cutoff_wh)
    if abs(state.usable_wh - energy_minus_cutoff) < 0.06:
        usable_d = max(0.0, min(usable_full_d, round(raw_energy_d - cutoff_d, 1)))
    else:
        usable_d = max(0.0, min(usable_full_d, round(state.usable_wh, 1)))

    tooltip_lines: list[str] = []
    if cutoff_d > 0.0:
        tooltip_lines.append(
            f"Usable: {percent}% ({usable_d:.1f} / {usable_full_d:.1f} Wh "
            f"above {cutoff_d:.1f} Wh cutoff)"
        )
    else:
        tooltip_lines.append(
            f"Usable: {percent}% ({usable_d:.1f} / {usable_full_d:.1f} Wh)"
        )
    tooltip_lines.append(
        f"Raw: {state.raw_percent}% ({raw_energy_d:.1f} / {raw_full_d:.1f} Wh)"
    )

    metrics: list[str] = []
    if state.voltage_v is not None:
        metrics.append(f"Voltage: {state.voltage_v:.2f} V")
    rate_label = (
        "Charging"
        if status == "Charging"
        else "Plugged in, discharging"
        if plugged_discharging
        else "Plugged in, not charging"
        if plugged_idle
        else "Discharging"
        if status == "Discharging"
        else "Power"
    )
    current_a = state.current_a
    if (
        current_a is None
        and state.power_w is not None
        and state.voltage_v is not None
        and state.voltage_v > 0
    ):
        current_a = state.power_w / state.voltage_v
    if state.power_w is not None:
        if current_a is not None:
            metrics.append(f"{rate_label}: {state.power_w:.1f} W ({current_a:.2f} A)")
        else:
            metrics.append(f"{rate_label}: {state.power_w:.1f} W")
    elif current_a is not None:
        metrics.append(f"{rate_label}: {current_a:.2f} A")
    elif plugged_discharging or plugged_idle:
        metrics.append(rate_label)
    if metrics:
        tooltip_lines.append(" | ".join(metrics))

    eta_pill: str | None = None
    if status == "Discharging" and state.time_to_empty_s is not None:
        if state.time_to_empty_s <= 0.0:
            tooltip_lines.append("Time to 0%: 0m (cutoff imminent)")
            eta_pill = "0m"
        else:
            dur = format_duration_seconds(state.time_to_empty_s)
            clock = format_local_clock(state.time_to_empty_s, now=now)
            tooltip_lines.append(f"Time to 0%: {dur} (at {clock})")
            eta_pill = f"{dur} ({clock})"
    elif status == "Charging" and state.time_to_full_s is not None:
        if state.time_to_full_s <= 0.0:
            tooltip_lines.append("Time to 100%: 0m")
            eta_pill = "0m"
        else:
            dur = format_duration_seconds(state.time_to_full_s)
            clock = format_local_clock(state.time_to_full_s, now=now)
            tooltip_lines.append(f"Time to 100%: {dur} (at {clock})")
            eta_pill = f"{dur} ({clock})"

    if state.model_summary:
        tooltip_lines.append(state.model_summary)

    if mode == "time":
        if eta_pill is not None:
            label = eta_pill
        elif status == "Full":
            label = "Full"
        else:
            label = f"{percent}%"
    elif mode == "energy_voltage":
        if state.voltage_v is not None:
            label = f"{usable_d:.1f} Wh / {state.voltage_v:.1f} V"
        else:
            label = f"{usable_d:.1f} Wh"
    else:
        label = f"{percent}%"

    pill_text = f"{html.escape(label, quote=False)} {icon}"

    return {
        "text": pill_text,
        "tooltip": html.escape("\n".join(tooltip_lines), quote=False),
        "class": classes,
        "percentage": percent,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="waybar-battery",
        description="Report battery-profiler calibrated percentage and ETA for Waybar.",
    )
    parser.add_argument(
        "--state-file",
        default=DEFAULT_STATE_FILE,
        help="Runtime state JSON published by battery-profiler.",
    )
    parser.add_argument(
        "--battery",
        default=None,
        help="Power supply name for sysfs fallback (auto-detect when omitted).",
    )
    parser.add_argument(
        "--power-supply-root",
        default="/sys/class/power_supply",
        help="Sysfs power_supply directory for fallback.",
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
    parser.add_argument(
        "--mode-file",
        default=None,
        help="Path storing the active Waybar pill display mode.",
    )
    parser.add_argument(
        "--pid-file",
        default=None,
        help="Path storing the running --watch PID for instant SIGUSR1 mode cycling.",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Run persistently, streaming JSON lines every --interval seconds and immediately on SIGUSR1.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Seconds between updates in --watch mode.",
    )
    parser.add_argument(
        "--cycle-mode",
        action="store_true",
        help="Advance the pill display mode (percent -> time -> energy_voltage) and exit.",
    )
    return parser


def render_once(
    args: argparse.Namespace,
    *,
    mode: str,
) -> dict[str, Any]:
    state = read_profiler_state(pathlib.Path(args.state_file))
    if state is None:
        bat_dir = find_battery_dir(pathlib.Path(args.power_supply_root), args.battery)
        state = read_sysfs_fallback(bat_dir) if bat_dir is not None else None
    return format_waybar_payload(
        state,
        warning_percent=args.warning_percent,
        critical_percent=args.critical_percent,
        mode=mode,
    )


def run_watch(
    args: argparse.Namespace,
    *,
    mode_file: pathlib.Path,
    pid_file: pathlib.Path,
) -> int:
    wait_sigs = {signal.SIGUSR1, signal.SIGTERM, signal.SIGINT}
    signal.pthread_sigmask(signal.SIG_BLOCK, wait_sigs)
    write_pid_file(pid_file)
    mode = read_display_mode(mode_file)
    interval = max(0.2, float(args.interval))
    try:
        while True:
            payload = render_once(args, mode=mode)
            try:
                print(json.dumps(payload, ensure_ascii=False), flush=True)
            except BrokenPipeError:
                return 0
            sig = signal.sigtimedwait(wait_sigs, interval)
            if sig is None:
                mode = read_display_mode(mode_file)
            elif sig.si_signo == signal.SIGUSR1:
                mode = DISPLAY_MODES[
                    (DISPLAY_MODES.index(mode) + 1) % len(DISPLAY_MODES)
                ]
                write_display_mode(mode_file, mode)
            else:
                return 0
    finally:
        cleanup_pid_file(pid_file)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, wait_sigs)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    mode_file = pathlib.Path(args.mode_file) if args.mode_file else default_mode_file()
    if args.cycle_mode:
        cycle_display_mode(mode_file)
        return 0
    if args.watch:
        pid_file = pathlib.Path(args.pid_file) if args.pid_file else default_pid_file()
        return run_watch(args, mode_file=mode_file, pid_file=pid_file)
    payload = render_once(args, mode=read_display_mode(mode_file))
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
