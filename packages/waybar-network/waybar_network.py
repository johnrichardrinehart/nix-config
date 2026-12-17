#!/usr/bin/env python3
"""Report active network and Wi-Fi radio details for Waybar."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import pathlib
import re
import signal
import subprocess
from dataclasses import dataclass, field
from typing import Any

WIFI_ICON = "\uf1eb"
ETHERNET_ICON = "\uf796"
DISCONNECTED_ICON = "\u26a0"

DISPLAY_MODES = ("summary", "radio", "link", "address")
CHAIN_IMBALANCE_WARNING_DB = 15

DEFAULT_IP_BIN = "ip"
DEFAULT_IW_BIN = "iw"

VIRTUAL_IFACE_PREFIXES = (
    "lo",
    "docker",
    "br-",
    "veth",
    "virbr",
    "tun",
    "tap",
    "wg",
    "tailscale",
    "nebula",
    "zt",
    "dummy",
    "sit",
    "gre",
    "ip6tnl",
    "p2p-",
)

_RE_SSID = re.compile(r"^\s*ssid\s+(.+)$")
_RE_CHANNEL = re.compile(
    r"^\s*channel\s+(\d+)\s+\((\d+)\s+MHz\)(?:,\s*width:\s*(\d+)\s+MHz)?(?:,\s*center1:\s*(\d+)\s+MHz)?"
)
_RE_TXPOWER = re.compile(r"^\s*txpower\s+([0-9]+(?:\.[0-9]+)?)\s+dBm")
_RE_STATION = re.compile(r"^Station\s+([0-9a-fA-F:]{17})\s+\(on\s+(\S+)\)")
_RE_SIGNAL = re.compile(r"^\s*signal:\s*(-?\d+)\s*(?:\[([^\]]+)\])?\s*dBm")
_RE_SIGNAL_AVG = re.compile(r"^\s*signal avg:\s*(-?\d+)\s*dBm")
_RE_BITRATE = re.compile(
    r"^\s*(rx|tx)\s+bitrate:\s*([0-9]+(?:\.[0-9]+)?)\s+MBit/s(.*)$"
)
_RE_EXPECTED_TP = re.compile(r"^\s*expected throughput:\s*([0-9]+(?:\.[0-9]+)?)\s*Mbps")
_RE_MCS = re.compile(r"\b(?:(EHT|HE|VHT)-)?MCS\s+(\d+)\b")
_RE_NSS = re.compile(r"\b(?:(?:EHT|HE|VHT)-)?NSS\s+(\d+)\b")


@dataclass(frozen=True)
class RateInfo:
    """Parsed RX or TX link rate details from `iw station dump`."""

    mbps: float
    mcs: int | None = None
    nss: int | None = None
    standard: str | None = None


@dataclass(frozen=True)
class WifiRadioInfo:
    """Wi-Fi radio and station metrics parsed from `iw`."""

    ssid: str | None = None
    bssid: str | None = None
    channel: int | None = None
    freq_mhz: int | None = None
    width_mhz: int | None = None
    txpower_dbm: float | None = None
    signal_dbm: int | None = None
    signal_avg_dbm: int | None = None
    signal_chains_dbm: tuple[int, ...] = ()
    rx_rate: RateInfo | None = None
    tx_rate: RateInfo | None = None
    expected_throughput_mbps: float | None = None


@dataclass(frozen=True)
class NetworkState:
    """Normalized active network state ready for Waybar JSON formatting."""

    kind: str  # "wifi", "ethernet", "linked", "disconnected"
    ifname: str | None = None
    ipv4_cidr: str | None = None
    ipv6_cidr: str | None = None
    gateway: str | None = None
    link_speed_mbps: int | None = None
    wifi: WifiRadioInfo | None = None
    extra_classes: tuple[str, ...] = field(default_factory=tuple)


def _run_command(cmd: list[str], *, timeout: float = 2.0) -> str | None:
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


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


def classify_band(freq_mhz: int | None) -> tuple[str | None, str | None]:
    """Return (long_band, short_band) for a Wi-Fi center frequency in MHz."""
    if freq_mhz is None or freq_mhz <= 0:
        return (None, None)
    if 2400 <= freq_mhz < 2500:
        return ("2.4 GHz", "2.4G")
    if 5000 <= freq_mhz < 5900:
        return ("5 GHz", "5G")
    if 5925 <= freq_mhz <= 7125:
        return ("6 GHz", "6G")
    return (f"{freq_mhz} MHz", f"{freq_mhz}M")


def signal_dbm_to_percent(dbm: int | None) -> int | None:
    """Convert RSSI in dBm to a 0..100 percentage (-100 dBm -> 0%, -50 dBm -> 100%)."""
    if dbm is None:
        return None
    return max(0, min(100, 2 * (dbm + 100)))


def chain_imbalance_db(chains: tuple[int, ...]) -> int | None:
    """Return max - min dB across antenna chains when at least two chains report."""
    if len(chains) < 2:
        return None
    return max(chains) - min(chains)


def parse_iw_info(text: str) -> dict[str, Any]:
    """Parse `iw dev <ifname> info` output."""
    result: dict[str, Any] = {
        "ssid": None,
        "channel": None,
        "freq_mhz": None,
        "width_mhz": None,
        "txpower_dbm": None,
    }
    for line in text.splitlines():
        if m := _RE_SSID.match(line):
            result["ssid"] = m.group(1).strip()
        elif m := _RE_CHANNEL.match(line):
            result["channel"] = int(m.group(1))
            result["freq_mhz"] = int(m.group(2))
            if m.group(3):
                result["width_mhz"] = int(m.group(3))
        elif m := _RE_TXPOWER.match(line):
            result["txpower_dbm"] = float(m.group(1))
    return result


def _parse_rate_suffix(mbps: float, suffix: str) -> RateInfo:
    mcs: int | None = None
    standard: str | None = None
    if m := _RE_MCS.search(suffix):
        standard = m.group(1) or "HT"
        mcs = int(m.group(2))
    nss: int | None = None
    if m := _RE_NSS.search(suffix):
        nss = int(m.group(1))
    return RateInfo(mbps=mbps, mcs=mcs, nss=nss, standard=standard)


def parse_iw_station_dump(text: str) -> dict[str, Any]:
    """Parse the first station block from `iw dev <ifname> station dump`."""
    result: dict[str, Any] = {
        "bssid": None,
        "signal_dbm": None,
        "signal_avg_dbm": None,
        "signal_chains_dbm": (),
        "rx_rate": None,
        "tx_rate": None,
        "expected_throughput_mbps": None,
    }
    seen_station = False
    for line in text.splitlines():
        if m := _RE_STATION.match(line):
            if seen_station:
                break
            seen_station = True
            result["bssid"] = m.group(1).lower()
            continue
        if m := _RE_SIGNAL.match(line):
            result["signal_dbm"] = int(m.group(1))
            chains_raw = m.group(2)
            if chains_raw:
                chains: list[int] = []
                for part in chains_raw.split(","):
                    part = part.strip()
                    try:
                        chains.append(int(part))
                    except ValueError:
                        pass
                result["signal_chains_dbm"] = tuple(chains)
        elif m := _RE_SIGNAL_AVG.match(line):
            result["signal_avg_dbm"] = int(m.group(1))
        elif m := _RE_BITRATE.match(line):
            direction = m.group(1)
            info = _parse_rate_suffix(float(m.group(2)), m.group(3))
            result[f"{direction}_rate"] = info
        elif m := _RE_EXPECTED_TP.match(line):
            result["expected_throughput_mbps"] = float(m.group(1))
    return result


def _is_virtual_iface(ifname: str) -> bool:
    return any(ifname == p or ifname.startswith(p) for p in VIRTUAL_IFACE_PREFIXES)


def _is_wifi_iface(ifname: str, sys_net_root: pathlib.Path) -> bool:
    iface_dir = sys_net_root / ifname
    return (iface_dir / "wireless").exists() or (iface_dir / "phy80211").exists()


def _extract_ip_cidrs(entry: dict[str, Any]) -> tuple[str | None, str | None]:
    ipv4: str | None = None
    ipv6: str | None = None
    for addr in entry.get("addr_info") or ():
        if not isinstance(addr, dict):
            continue
        scope = addr.get("scope")
        if scope not in ("global", "site"):
            continue
        family = addr.get("family")
        local = addr.get("local")
        prefixlen = addr.get("prefixlen")
        if not local or prefixlen is None:
            continue
        cidr = f"{local}/{prefixlen}"
        if family == "inet" and ipv4 is None:
            ipv4 = cidr
        elif family == "inet6" and ipv6 is None:
            ipv6 = cidr
    return ipv4, ipv6


def select_interface(
    addrs: list[dict[str, Any]],
    routes: list[dict[str, Any]],
    *,
    sys_net_root: pathlib.Path = pathlib.Path("/sys/class/net"),
    interface_pattern: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Choose the primary active interface entry and its default gateway, if any."""
    by_name: dict[str, dict[str, Any]] = {}
    for entry in addrs:
        if not isinstance(entry, dict):
            continue
        ifname = entry.get("ifname")
        if not isinstance(ifname, str) or not ifname:
            continue
        if interface_pattern is not None:
            if not fnmatch.fnmatch(ifname, interface_pattern):
                continue
        elif _is_virtual_iface(ifname):
            continue
        by_name[ifname] = entry

    if not by_name:
        return None, None

    def _is_up(entry: dict[str, Any]) -> bool:
        flags = entry.get("flags") or ()
        operstate = entry.get("operstate")
        return operstate == "UP" or ("UP" in flags and "LOWER_UP" in flags)

    # Prefer the lowest-metric default route pointing to a live interface.
    default_candidates: list[tuple[int, str, str | None]] = []
    for route in routes:
        if not isinstance(route, dict):
            continue
        if route.get("dst") != "default":
            continue
        dev = route.get("dev")
        if not isinstance(dev, str) or dev not in by_name:
            continue
        if not _is_up(by_name[dev]):
            continue
        metric_raw = route.get("metric")
        metric = int(metric_raw) if isinstance(metric_raw, int) else 0
        gw = route.get("gateway")
        default_candidates.append((metric, dev, gw if isinstance(gw, str) else None))

    if default_candidates:
        default_candidates.sort(key=lambda item: (item[0], item[1]))
        _, dev, gw = default_candidates[0]
        return by_name[dev], gw

    # Otherwise prefer an UP interface with a global IP, wired before Wi-Fi.
    up_with_ip: list[tuple[int, str]] = []
    up_linked: list[tuple[int, str]] = []
    for ifname, entry in by_name.items():
        if not _is_up(entry):
            continue
        is_wifi = 1 if _is_wifi_iface(ifname, sys_net_root) else 0
        ipv4, ipv6 = _extract_ip_cidrs(entry)
        if ipv4 or ipv6:
            up_with_ip.append((is_wifi, ifname))
        else:
            up_linked.append((is_wifi, ifname))

    if up_with_ip:
        up_with_ip.sort()
        return by_name[up_with_ip[0][1]], None
    if up_linked:
        up_linked.sort()
        return by_name[up_linked[0][1]], None
    return None, None


def read_network_state(
    *,
    ip_bin: str = DEFAULT_IP_BIN,
    iw_bin: str = DEFAULT_IW_BIN,
    sys_net_root: pathlib.Path = pathlib.Path("/sys/class/net"),
    interface_pattern: str | None = None,
) -> NetworkState:
    """Query Linux networking and Wi-Fi link state."""
    addr_raw = _run_command([ip_bin, "-j", "addr", "show"])
    route_raw = _run_command([ip_bin, "-j", "route", "show", "default"])
    try:
        addrs = json.loads(addr_raw) if addr_raw else []
    except json.JSONDecodeError:
        addrs = []
    try:
        routes = json.loads(route_raw) if route_raw else []
    except json.JSONDecodeError:
        routes = []

    if not isinstance(addrs, list):
        addrs = []
    if not isinstance(routes, list):
        routes = []

    entry, gateway = select_interface(
        addrs,
        routes,
        sys_net_root=sys_net_root,
        interface_pattern=interface_pattern,
    )
    if entry is None:
        return NetworkState(kind="disconnected")

    ifname = str(entry["ifname"])
    ipv4, ipv6 = _extract_ip_cidrs(entry)
    is_wifi = _is_wifi_iface(ifname, sys_net_root)

    if is_wifi:
        info_text = _run_command([iw_bin, "dev", ifname, "info"]) or ""
        sta_text = _run_command([iw_bin, "dev", ifname, "station", "dump"]) or ""
        info = parse_iw_info(info_text)
        sta = parse_iw_station_dump(sta_text)
        wifi = WifiRadioInfo(
            ssid=info["ssid"],
            bssid=sta["bssid"],
            channel=info["channel"],
            freq_mhz=info["freq_mhz"],
            width_mhz=info["width_mhz"],
            txpower_dbm=info["txpower_dbm"],
            signal_dbm=sta["signal_dbm"],
            signal_avg_dbm=sta["signal_avg_dbm"],
            signal_chains_dbm=sta["signal_chains_dbm"],
            rx_rate=sta["rx_rate"],
            tx_rate=sta["tx_rate"],
            expected_throughput_mbps=sta["expected_throughput_mbps"],
        )
        if wifi.ssid is None and wifi.bssid is None and ipv4 is None and ipv6 is None:
            return NetworkState(kind="disconnected", ifname=ifname)
        if ipv4 is None and ipv6 is None:
            return NetworkState(kind="linked", ifname=ifname, wifi=wifi)
        return NetworkState(
            kind="wifi",
            ifname=ifname,
            ipv4_cidr=ipv4,
            ipv6_cidr=ipv6,
            gateway=gateway,
            wifi=wifi,
        )

    speed = _read_int(sys_net_root / ifname / "speed")
    if speed is not None and speed <= 0:
        speed = None
    if ipv4 is None and ipv6 is None:
        return NetworkState(kind="linked", ifname=ifname, link_speed_mbps=speed)
    return NetworkState(
        kind="ethernet",
        ifname=ifname,
        ipv4_cidr=ipv4,
        ipv6_cidr=ipv6,
        gateway=gateway,
        link_speed_mbps=speed,
    )


def default_mode_file() -> pathlib.Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return pathlib.Path(runtime_dir) / "waybar-network-mode"
    return pathlib.Path(f"/tmp/waybar-network-mode-{os.getuid()}")


def default_pid_file() -> pathlib.Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return pathlib.Path(runtime_dir) / "waybar-network.pid"
    return pathlib.Path(f"/tmp/waybar-network-{os.getuid()}.pid")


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


def _format_rate_detail(rate: RateInfo) -> str:
    parts: list[str] = []
    if rate.mcs is not None:
        prefix = (
            f"{rate.standard}-MCS" if rate.standard and rate.standard != "HT" else "MCS"
        )
        parts.append(f"{prefix} {rate.mcs}")
    if rate.nss is not None:
        parts.append(f"{rate.nss}x{rate.nss}")
    if parts:
        return f"{rate.mbps:.1f} Mbps ({', '.join(parts)})"
    return f"{rate.mbps:.1f} Mbps"


def _format_wifi_pill(state: NetworkState, mode: str) -> str:
    wifi = state.wifi or WifiRadioInfo()
    long_band, short_band = classify_band(wifi.freq_mhz)
    sig_pct = signal_dbm_to_percent(wifi.signal_dbm)
    ip_addr = state.ipv4_cidr or state.ipv6_cidr or "No IP"

    if mode == "radio":
        parts: list[str] = []
        if long_band:
            parts.append(long_band)
        if wifi.channel is not None:
            if wifi.width_mhz is not None:
                parts.append(f"ch{wifi.channel}/{wifi.width_mhz}MHz")
            else:
                parts.append(f"ch{wifi.channel}")
        if wifi.signal_dbm is not None:
            imbalance = chain_imbalance_db(wifi.signal_chains_dbm)
            if imbalance is not None and imbalance >= CHAIN_IMBALANCE_WARNING_DB:
                chain_str = ",".join(str(c) for c in wifi.signal_chains_dbm)
                parts.append(f"{wifi.signal_dbm} [{chain_str}] dBm")
            else:
                parts.append(f"{wifi.signal_dbm} dBm")
        if parts:
            return f"{' '.join(parts)} {WIFI_ICON}"

    elif mode == "link":
        parts = []
        if wifi.rx_rate is not None and wifi.tx_rate is not None:
            parts.append(f"{round(wifi.rx_rate.mbps)}/{round(wifi.tx_rate.mbps)}M")
        elif wifi.rx_rate is not None:
            parts.append(f"{round(wifi.rx_rate.mbps)}M")
        elif wifi.tx_rate is not None:
            parts.append(f"{round(wifi.tx_rate.mbps)}M")

        primary_rate = wifi.rx_rate or wifi.tx_rate
        if primary_rate is not None and primary_rate.mcs is not None:
            parts.append(f"MCS{primary_rate.mcs}")

        rx_nss = wifi.rx_rate.nss if wifi.rx_rate else None
        tx_nss = wifi.tx_rate.nss if wifi.tx_rate else None
        if rx_nss is not None and tx_nss is not None:
            parts.append(f"{rx_nss}x{tx_nss}")
        elif rx_nss is not None:
            parts.append(f"{rx_nss}x{rx_nss}")
        elif tx_nss is not None:
            parts.append(f"{tx_nss}x{tx_nss}")

        if parts:
            return f"{' '.join(parts)} {WIFI_ICON}"

    elif mode == "address":
        return f"{state.ifname}: {ip_addr} {WIFI_ICON}"

    # Default "summary" mode (also fallback if radio/link metrics are missing).
    ssid = wifi.ssid or state.ifname or "Wi-Fi"
    summary_parts = [ssid]
    if short_band:
        summary_parts.append(short_band)
    if sig_pct is not None:
        summary_parts.append(f"({sig_pct}%)")
    return f"{' '.join(summary_parts)} {WIFI_ICON}"


def _format_wifi_tooltip(state: NetworkState) -> str:
    wifi = state.wifi or WifiRadioInfo()
    long_band, _ = classify_band(wifi.freq_mhz)
    sig_pct = signal_dbm_to_percent(wifi.signal_dbm)
    ssid = wifi.ssid or "Wi-Fi"
    lines: list[str] = [f"{ssid} ({state.ifname})"]

    radio_parts: list[str] = []
    if long_band:
        radio_parts.append(f"Band: {long_band}")
    if wifi.channel is not None:
        ch_extra: list[str] = []
        if wifi.freq_mhz is not None:
            ch_extra.append(f"{wifi.freq_mhz} MHz")
        if wifi.width_mhz is not None:
            ch_extra.append(f"{wifi.width_mhz} MHz width")
        if ch_extra:
            radio_parts.append(f"Ch {wifi.channel} ({', '.join(ch_extra)})")
        else:
            radio_parts.append(f"Ch {wifi.channel}")
    if radio_parts:
        lines.append(" | ".join(radio_parts))

    sig_parts: list[str] = []
    if wifi.signal_dbm is not None:
        if sig_pct is not None:
            sig_parts.append(f"Signal: {wifi.signal_dbm} dBm ({sig_pct}%)")
        else:
            sig_parts.append(f"Signal: {wifi.signal_dbm} dBm")
    if wifi.signal_chains_dbm:
        chain_str = ", ".join(str(c) for c in wifi.signal_chains_dbm)
        sig_parts.append(f"Chains: [{chain_str}] dBm")
    if sig_parts:
        lines.append(" | ".join(sig_parts))

    imbalance = chain_imbalance_db(wifi.signal_chains_dbm)
    if imbalance is not None and imbalance >= CHAIN_IMBALANCE_WARNING_DB:
        lines.append(f"Warning: {imbalance} dB antenna chain imbalance")

    rate_parts: list[str] = []
    if wifi.rx_rate is not None:
        rate_parts.append(f"RX: {_format_rate_detail(wifi.rx_rate)}")
    if wifi.tx_rate is not None:
        rate_parts.append(f"TX: {_format_rate_detail(wifi.tx_rate)}")
    if rate_parts:
        lines.append(" | ".join(rate_parts))

    extra_parts: list[str] = []
    if wifi.expected_throughput_mbps is not None:
        extra_parts.append(
            f"Est. throughput: {round(wifi.expected_throughput_mbps)} Mbps"
        )
    if wifi.txpower_dbm is not None:
        extra_parts.append(f"TX power: {wifi.txpower_dbm:.1f} dBm")
    if extra_parts:
        lines.append(" | ".join(extra_parts))

    ip_addr = state.ipv4_cidr or state.ipv6_cidr
    if ip_addr and state.gateway:
        lines.append(f"IP: {ip_addr} via {state.gateway}")
    elif ip_addr:
        lines.append(f"IP: {ip_addr}")
    if wifi.bssid:
        lines.append(f"BSSID: {wifi.bssid}")
    return "\n".join(lines)


def format_waybar_payload(
    state: NetworkState,
    *,
    mode: str = "summary",
) -> dict[str, Any]:
    """Build the JSON object consumed by Waybar's custom/network module."""
    if state.kind == "disconnected":
        return {
            "text": f"Disconnected {DISCONNECTED_ICON}",
            "tooltip": "No active network connection",
            "class": ["disconnected"],
        }

    if state.kind == "linked":
        icon = WIFI_ICON if state.wifi is not None else ETHERNET_ICON
        tooltip = (
            _format_wifi_tooltip(state)
            if state.wifi is not None
            else f"{state.ifname} (linked, no IP)"
        )
        return {
            "text": f"{state.ifname} (No IP) {icon}",
            "tooltip": tooltip,
            "class": ["linked"],
        }

    if state.kind == "ethernet":
        ip_addr = state.ipv4_cidr or state.ipv6_cidr or "No IP"
        if mode == "address":
            text = f"{state.ifname}: {ip_addr} {ETHERNET_ICON}"
        elif mode in ("radio", "link") and state.link_speed_mbps is not None:
            text = f"{state.ifname} {state.link_speed_mbps}M {ETHERNET_ICON}"
        else:
            text = f"{ip_addr} {ETHERNET_ICON}"

        header = f"{state.ifname} (Ethernet"
        if state.link_speed_mbps is not None:
            header += f", {state.link_speed_mbps} Mbps"
        header += ")"
        tooltip_lines = [header]
        if state.gateway:
            tooltip_lines.append(f"IP: {ip_addr} via {state.gateway}")
        else:
            tooltip_lines.append(f"IP: {ip_addr}")
        return {
            "text": text,
            "tooltip": "\n".join(tooltip_lines),
            "class": ["ethernet"],
        }

    # Wi-Fi connected.
    wifi = state.wifi or WifiRadioInfo()
    classes = ["wifi"]
    imbalance = chain_imbalance_db(wifi.signal_chains_dbm)
    if imbalance is not None and imbalance >= CHAIN_IMBALANCE_WARNING_DB:
        classes.append("warning")

    payload: dict[str, Any] = {
        "text": _format_wifi_pill(state, mode),
        "tooltip": _format_wifi_tooltip(state),
        "class": classes,
    }
    sig_pct = signal_dbm_to_percent(wifi.signal_dbm)
    if sig_pct is not None:
        payload["percentage"] = sig_pct
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="waybar-network",
        description="Report active network and Wi-Fi radio details for Waybar.",
    )
    parser.add_argument(
        "--interface-pattern",
        default=None,
        help="Optional glob pattern to filter network interfaces (e.g. wlp*).",
    )
    parser.add_argument(
        "--ip-bin",
        default=DEFAULT_IP_BIN,
        help="Path to the ip binary.",
    )
    parser.add_argument(
        "--iw-bin",
        default=DEFAULT_IW_BIN,
        help="Path to the iw binary.",
    )
    parser.add_argument(
        "--sys-net-root",
        default="/sys/class/net",
        help="Sysfs network class directory.",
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
        help="Advance the pill display mode (summary -> radio -> link -> address) and exit.",
    )
    return parser


def render_once(args: argparse.Namespace, *, mode: str) -> dict[str, Any]:
    state = read_network_state(
        ip_bin=args.ip_bin,
        iw_bin=args.iw_bin,
        sys_net_root=pathlib.Path(args.sys_net_root),
        interface_pattern=args.interface_pattern,
    )
    return format_waybar_payload(state, mode=mode)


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
