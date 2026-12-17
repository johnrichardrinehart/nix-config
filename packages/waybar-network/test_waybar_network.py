"""Tests for waybar-network Wi-Fi radio and network link formatting."""

from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest

import waybar_network as mod


SAMPLE_IW_INFO = """\
Interface wlp170s0
\tifindex 25
\twdev 0x500000001
\taddr f4:7b:09:9b:69:0f
\tssid HaileyBieber
\ttype managed
\twiphy 5
\tchannel 149 (5745 MHz), width: 80 MHz, center1: 5775 MHz
\ttxpower 22.00 dBm
"""

SAMPLE_IW_STATION = """\
Station 72:c5:99:f5:ac:5d (on wlp170s0)
\tinactive time:\t12 ms
\trx bytes:\t1157687991
\ttx packets:\t54464
\ttx retries:\t1312
\tsignal:  \t-58 [-58, -59] dBm
\tsignal avg:\t-59 dBm
\ttx bitrate:\t720.6 MBit/s 80MHz HE-MCS 7 HE-NSS 2 HE-GI 0 HE-DCM 0
\trx bitrate:\t864.8 MBit/s 80MHz HE-MCS 8 HE-NSS 2 HE-GI 0 HE-DCM 0
\texpected throughput:\t609.289Mbps
"""

SAMPLE_IW_STATION_IMBALANCED = """\
Station 72:c5:99:f5:ac:5d (on wlp170s0)
\tsignal:  \t-62 [-62, -92] dBm
\tsignal avg:\t-62 dBm
\ttx bitrate:\t453.7 MBit/s 80MHz HE-MCS 9 HE-NSS 1 HE-GI 1 HE-DCM 0
\trx bitrate:\t480.3 MBit/s 80MHz HE-MCS 9 HE-NSS 1 HE-GI 0 HE-DCM 0
\texpected throughput:\t392.734Mbps
"""


class WaybarNetworkTest(unittest.TestCase):
    def test_classify_band(self) -> None:
        self.assertEqual(mod.classify_band(2437), ("2.4 GHz", "2.4G"))
        self.assertEqual(mod.classify_band(5745), ("5 GHz", "5G"))
        self.assertEqual(mod.classify_band(6135), ("6 GHz", "6G"))
        self.assertEqual(mod.classify_band(None), (None, None))

    def test_parse_iw_info_and_station(self) -> None:
        info = mod.parse_iw_info(SAMPLE_IW_INFO)
        self.assertEqual(info["ssid"], "HaileyBieber")
        self.assertEqual(info["channel"], 149)
        self.assertEqual(info["freq_mhz"], 5745)
        self.assertEqual(info["width_mhz"], 80)
        self.assertEqual(info["txpower_dbm"], 22.0)

        sta = mod.parse_iw_station_dump(SAMPLE_IW_STATION)
        self.assertEqual(sta["bssid"], "72:c5:99:f5:ac:5d")
        self.assertEqual(sta["signal_dbm"], -58)
        self.assertEqual(sta["signal_chains_dbm"], (-58, -59))
        self.assertEqual(sta["rx_rate"], mod.RateInfo(864.8, 8, 2, "HE"))
        self.assertEqual(sta["tx_rate"], mod.RateInfo(720.6, 7, 2, "HE"))
        self.assertAlmostEqual(sta["expected_throughput_mbps"], 609.289)

    def test_parse_ssid_with_spaces(self) -> None:
        info = mod.parse_iw_info(
            "\tssid The Chum Bucket\n\tchannel 6 (2437 MHz), width: 20 MHz\n"
        )
        self.assertEqual(info["ssid"], "The Chum Bucket")
        self.assertEqual(info["channel"], 6)
        self.assertEqual(info["freq_mhz"], 2437)
        self.assertEqual(info["width_mhz"], 20)

    def test_wifi_modes_and_tooltip(self) -> None:
        wifi = mod.WifiRadioInfo(
            ssid="HaileyBieber",
            bssid="72:c5:99:f5:ac:5d",
            channel=149,
            freq_mhz=5745,
            width_mhz=80,
            txpower_dbm=22.0,
            signal_dbm=-58,
            signal_avg_dbm=-59,
            signal_chains_dbm=(-58, -59),
            rx_rate=mod.RateInfo(864.8, 8, 2, "HE"),
            tx_rate=mod.RateInfo(720.6, 7, 2, "HE"),
            expected_throughput_mbps=609.289,
        )
        state = mod.NetworkState(
            kind="wifi",
            ifname="wlp170s0",
            ipv4_cidr="192.168.50.21/24",
            gateway="192.168.50.1",
            wifi=wifi,
        )

        summary = mod.format_waybar_payload(state, mode="summary")
        self.assertEqual(summary["text"], f"HaileyBieber 5G (84%) {mod.WIFI_ICON}")
        self.assertEqual(summary["class"], ["wifi"])
        self.assertEqual(summary["percentage"], 84)
        self.assertIn(
            "Band: 5 GHz | Ch 149 (5745 MHz, 80 MHz width)", summary["tooltip"]
        )
        self.assertIn(
            "Signal: -58 dBm (84%) | Chains: [-58, -59] dBm", summary["tooltip"]
        )
        self.assertIn("RX: 864.8 Mbps (HE-MCS 8, 2x2)", summary["tooltip"])
        self.assertIn("IP: 192.168.50.21/24 via 192.168.50.1", summary["tooltip"])

        radio = mod.format_waybar_payload(state, mode="radio")
        self.assertEqual(radio["text"], f"5 GHz ch149/80MHz -58 dBm {mod.WIFI_ICON}")

        link = mod.format_waybar_payload(state, mode="link")
        self.assertEqual(link["text"], f"865/721M MCS8 2x2 {mod.WIFI_ICON}")

        address = mod.format_waybar_payload(state, mode="address")
        self.assertEqual(address["text"], f"wlp170s0: 192.168.50.21/24 {mod.WIFI_ICON}")

    def test_antenna_chain_imbalance_warning(self) -> None:
        sta = mod.parse_iw_station_dump(SAMPLE_IW_STATION_IMBALANCED)
        wifi = mod.WifiRadioInfo(
            ssid="HaileyBieber",
            bssid=sta["bssid"],
            channel=48,
            freq_mhz=5240,
            width_mhz=80,
            signal_dbm=sta["signal_dbm"],
            signal_chains_dbm=sta["signal_chains_dbm"],
            rx_rate=sta["rx_rate"],
            tx_rate=sta["tx_rate"],
        )
        state = mod.NetworkState(
            kind="wifi", ifname="wlp170s0", ipv4_cidr="192.168.50.102/24", wifi=wifi
        )
        radio = mod.format_waybar_payload(state, mode="radio")
        self.assertEqual(radio["class"], ["wifi", "warning"])
        self.assertEqual(
            radio["text"], f"5 GHz ch48/80MHz -62 [-62,-92] dBm {mod.WIFI_ICON}"
        )
        self.assertIn("Warning: 30 dB antenna chain imbalance", radio["tooltip"])

        link = mod.format_waybar_payload(state, mode="link")
        self.assertEqual(link["text"], f"480/454M MCS9 1x1 {mod.WIFI_ICON}")

    def test_select_interface_prefers_lowest_metric_default_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_net = pathlib.Path(tmp)
            (sys_net / "wlp170s0" / "wireless").mkdir(parents=True)
            (sys_net / "enp0s20").mkdir(parents=True)
            addrs = [
                {
                    "ifname": "nebula.mycelium",
                    "operstate": "UNKNOWN",
                    "flags": ["UP", "LOWER_UP"],
                    "addr_info": [
                        {
                            "family": "inet",
                            "local": "10.77.0.2",
                            "prefixlen": 24,
                            "scope": "global",
                        }
                    ],
                },
                {
                    "ifname": "wlp170s0",
                    "operstate": "UP",
                    "flags": ["UP", "LOWER_UP"],
                    "addr_info": [
                        {
                            "family": "inet",
                            "local": "192.168.50.21",
                            "prefixlen": 24,
                            "scope": "global",
                        }
                    ],
                },
                {
                    "ifname": "enp0s20",
                    "operstate": "UP",
                    "flags": ["UP", "LOWER_UP"],
                    "addr_info": [
                        {
                            "family": "inet",
                            "local": "192.168.50.10",
                            "prefixlen": 24,
                            "scope": "global",
                        }
                    ],
                },
            ]
            routes = [
                {
                    "dst": "default",
                    "gateway": "192.168.50.1",
                    "dev": "wlp170s0",
                    "metric": 325,
                },
                {
                    "dst": "default",
                    "gateway": "192.168.50.1",
                    "dev": "enp0s20",
                    "metric": 200,
                },
            ]
            entry, gw = mod.select_interface(addrs, routes, sys_net_root=sys_net)
            assert entry is not None
            self.assertEqual(entry["ifname"], "enp0s20")
            self.assertEqual(gw, "192.168.50.1")

            entry_pat, _ = mod.select_interface(
                addrs, routes, sys_net_root=sys_net, interface_pattern="wlp*"
            )
            assert entry_pat is not None
            self.assertEqual(entry_pat["ifname"], "wlp170s0")

    def test_ethernet_and_disconnected_payloads(self) -> None:
        eth = mod.NetworkState(
            kind="ethernet",
            ifname="enp0s20",
            ipv4_cidr="192.168.50.10/24",
            gateway="192.168.50.1",
            link_speed_mbps=2500,
        )
        self.assertEqual(
            mod.format_waybar_payload(eth, mode="summary")["text"],
            f"192.168.50.10/24 {mod.ETHERNET_ICON}",
        )
        self.assertEqual(
            mod.format_waybar_payload(eth, mode="radio")["text"],
            f"enp0s20 2500M {mod.ETHERNET_ICON}",
        )
        self.assertEqual(
            mod.format_waybar_payload(eth, mode="address")["text"],
            f"enp0s20: 192.168.50.10/24 {mod.ETHERNET_ICON}",
        )

        disc = mod.format_waybar_payload(mod.NetworkState(kind="disconnected"))
        self.assertEqual(disc["text"], f"Disconnected {mod.DISCONNECTED_ICON}")
        self.assertEqual(disc["class"], ["disconnected"])

    def test_watch_mode_cycles_instantly_on_sigusr1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sys_net = root / "sys_net"
            (sys_net / "wlp170s0" / "wireless").mkdir(parents=True)
            mode_file = root / "mode"
            pid_file = root / "waybar-network.pid"

            fake_ip = root / "ip"
            fake_ip.write_text(
                "#!/bin/sh\n"
                'if [ "$2" = "route" ]; then\n'
                '  echo \'[{"dst":"default","gateway":"192.168.50.1","dev":"wlp170s0","metric":300}]\'\n'
                "else\n"
                '  echo \'[{"ifname":"wlp170s0","operstate":"UP","flags":["UP","LOWER_UP"],"addr_info":[{"family":"inet","local":"192.168.50.21","prefixlen":24,"scope":"global"}]}]\'\n'
                "fi\n",
                encoding="utf-8",
            )
            fake_ip.chmod(0o755)

            fake_iw = root / "iw"
            fake_iw.write_text(
                "#!/bin/sh\n"
                'if [ "$3" = "info" ]; then\n'
                f"  cat <<'EOF'\n{SAMPLE_IW_INFO}EOF\n"
                "else\n"
                f"  cat <<'EOF'\n{SAMPLE_IW_STATION}EOF\n"
                "fi\n",
                encoding="utf-8",
            )
            fake_iw.chmod(0o755)

            script = pathlib.Path(mod.__file__).resolve()
            with subprocess.Popen(
                [
                    sys.executable,
                    str(script),
                    "--watch",
                    "--interval",
                    "30",
                    "--ip-bin",
                    str(fake_ip),
                    "--iw-bin",
                    str(fake_iw),
                    "--sys-net-root",
                    str(sys_net),
                    "--interface-pattern",
                    "wlp*",
                    "--mode-file",
                    str(mode_file),
                    "--pid-file",
                    str(pid_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                try:
                    assert proc.stdout is not None
                    line1 = json.loads(proc.stdout.readline())
                    self.assertIn("HaileyBieber", line1["text"])

                    deadline = time.monotonic() + 2.0
                    while not pid_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    pid = int(pid_file.read_text(encoding="utf-8").strip())
                    self.assertEqual(pid, proc.pid)

                    os.kill(pid, signal.SIGUSR1)
                    line2 = json.loads(proc.stdout.readline())
                    self.assertIn("5 GHz ch149/80MHz -58 dBm", line2["text"])

                    os.kill(pid, signal.SIGUSR1)
                    line3 = json.loads(proc.stdout.readline())
                    self.assertIn("865/721M MCS8 2x2", line3["text"])

                    os.kill(pid, signal.SIGUSR1)
                    line4 = json.loads(proc.stdout.readline())
                    self.assertIn("wlp170s0: 192.168.50.21/24", line4["text"])

                    os.kill(pid, signal.SIGUSR1)
                    line5 = json.loads(proc.stdout.readline())
                    self.assertIn("HaileyBieber 5G (84%)", line5["text"])
                finally:
                    proc.terminate()
                    proc.wait(timeout=5)
            self.assertFalse(pid_file.exists())


if __name__ == "__main__":
    unittest.main()
