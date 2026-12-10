#!/usr/bin/env python3
"""Unit tests for speaker-forced, idempotent hibernate tone playback."""

from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import play_tone


def _internal_speaker_sink(
    *,
    name: str = "alsa_output.pci-0000_00_1f.3.analog-stereo",
    mute: bool = True,
    vol_left: int = 65536,
    vol_right: int = 65536,
    active_port: str = "analog-output-speaker",
    speaker_available: str = "availability unknown",
    headphones_available: str = "not available",
) -> dict[str, Any]:
    return {
        "index": 63,
        "name": name,
        "channel_map": "front-left,front-right",
        "mute": mute,
        "volume": {
            "front-left": {"value": vol_left, "value_percent": "100%"},
            "front-right": {"value": vol_right, "value_percent": "100%"},
        },
        "properties": {
            "device.form_factor": "internal",
            "device.api": "alsa",
            "device.bus": "pci",
        },
        "active_port": active_port,
        "ports": [
            {
                "name": "analog-output-speaker",
                "description": "Speakers",
                "type": "Speaker",
                "priority": 10000,
                "availability": speaker_available,
                "properties": {"port.type": "speaker"},
            },
            {
                "name": "analog-output-headphones",
                "description": "Headphones",
                "type": "Headphones",
                "priority": 9900,
                "availability": headphones_available,
                "properties": {"port.type": "headphones"},
            },
        ],
    }


def _bluetooth_sink() -> dict[str, Any]:
    return {
        "index": 91,
        "name": "bluez_output.A4_C1_39_44_21_E0.1",
        "channel_map": "front-left,front-right",
        "mute": False,
        "volume": {
            "front-left": {"value": 50000, "value_percent": "76%"},
            "front-right": {"value": 50000, "value_percent": "76%"},
        },
        "properties": {
            "device.form_factor": "headset",
            "device.api": "bluez5",
            "device.bus": "bluetooth",
        },
        "active_port": "headset-output",
        "ports": [
            {
                "name": "headset-output",
                "description": "Headset",
                "type": "Headset",
                "priority": 1000,
                "availability": "available",
            }
        ],
    }


def _hdmi_sink() -> dict[str, Any]:
    return {
        "index": 70,
        "name": "alsa_output.pci-0000_00_1f.3.hdmi-stereo",
        "channel_map": "front-left,front-right",
        "mute": False,
        "volume": {
            "front-left": {"value": 65536, "value_percent": "100%"},
            "front-right": {"value": 65536, "value_percent": "100%"},
        },
        "properties": {
            "device.form_factor": "internal",
            "device.api": "alsa",
            "device.bus": "pci",
        },
        "active_port": "hdmi-output-0",
        "ports": [
            {
                "name": "hdmi-output-0",
                "description": "HDMI / DisplayPort",
                "type": "HDMI",
                "priority": 5900,
                "availability": "available",
            }
        ],
    }


def _internal_card(*, active_profile: str = "output:hdmi-stereo") -> dict[str, Any]:
    return {
        "index": 52,
        "name": "alsa_card.pci-0000_00_1f.3",
        "active_profile": active_profile,
        "properties": {
            "device.form_factor": "internal",
            "device.api": "alsa",
        },
        "profiles": {
            "off": {"sinks": 0, "sources": 0, "priority": 0, "available": True},
            "output:analog-stereo+input:analog-stereo": {
                "sinks": 1,
                "sources": 1,
                "priority": 6565,
                "available": True,
            },
            "output:analog-stereo": {
                "sinks": 1,
                "sources": 0,
                "priority": 6500,
                "available": True,
            },
            "output:hdmi-stereo": {
                "sinks": 1,
                "sources": 0,
                "priority": 5900,
                "available": True,
            },
        },
        "ports": {
            "analog-output-speaker": {
                "type": "Speaker",
                "priority": 10000,
                "properties": {"port.type": "speaker"},
                "profiles": [
                    "output:analog-stereo",
                    "output:analog-stereo+input:analog-stereo",
                ],
            },
            "hdmi-output-0": {
                "type": "HDMI",
                "priority": 5900,
                "properties": {"port.type": "hdmi"},
                "profiles": ["output:hdmi-stereo"],
            },
        },
    }


class FakeAudioEnv:
    """Stateful fake PipeWire/PulseAudio environment for TonePlayer tests."""

    def __init__(
        self,
        *,
        sinks: list[dict[str, Any]],
        cards: list[dict[str, Any]] | None = None,
        default_sink: str = "",
        port_states: dict[tuple[str, str], tuple[bool, int, int]] | None = None,
        analog_sink_on_profile: dict[str, Any] | None = None,
        pw_play_rc: int = 0,
        pw_play_raises: Exception | None = None,
    ) -> None:
        self.sinks = copy.deepcopy(sinks)
        self.cards = copy.deepcopy(cards or [])
        self.default_sink = default_sink or (sinks[0]["name"] if sinks else "")
        self.port_states = dict(port_states or {})
        self.analog_sink_on_profile = copy.deepcopy(analog_sink_on_profile)
        self.pw_play_rc = pw_play_rc
        self.pw_play_raises = pw_play_raises
        self.commands: list[list[str]] = []
        self.play_observations: list[dict[str, Any]] = []

    def _find_sink(self, name: str) -> dict[str, Any] | None:
        for sink in self.sinks:
            if sink["name"] == name:
                return sink
        return None

    def run_cmd(
        self, args: list[str], *, timeout: float | None = 3.0
    ) -> subprocess.CompletedProcess[str]:
        del timeout
        self.commands.append(list(args))
        exe = args[0]

        if exe == "pactl":
            if args[1:] == ["--format=json", "list", "sinks"]:
                return subprocess.CompletedProcess(args, 0, json.dumps(self.sinks), "")
            if args[1:] == ["--format=json", "list", "cards"]:
                return subprocess.CompletedProcess(args, 0, json.dumps(self.cards), "")
            if args[1:] == ["get-default-sink"]:
                return subprocess.CompletedProcess(
                    args, 0, self.default_sink + "\n", ""
                )
            if args[1] == "set-card-profile":
                card_name, profile = args[2], args[3]
                for card in self.cards:
                    if card["name"] == card_name:
                        card["active_profile"] = profile
                if "analog" in profile and self.analog_sink_on_profile is not None:
                    self.sinks = [copy.deepcopy(self.analog_sink_on_profile)]
                elif "hdmi" in profile:
                    self.sinks = [_hdmi_sink()]
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[1] == "set-sink-port":
                sink_name, port = args[2], args[3]
                sink = self._find_sink(sink_name)
                if sink is None:
                    return subprocess.CompletedProcess(args, 1, "", "no such sink")
                prev_port = sink.get("active_port")
                if prev_port:
                    vols = play_tone.extract_channel_volumes(sink)
                    self.port_states[(sink_name, prev_port)] = (
                        bool(sink["mute"]),
                        int(vols[0]),
                        int(vols[1]),
                    )
                sink["active_port"] = port
                if (sink_name, port) in self.port_states:
                    m, vl, vr = self.port_states[(sink_name, port)]
                    sink["mute"] = m
                    sink["volume"]["front-left"]["value"] = vl
                    sink["volume"]["front-right"]["value"] = vr
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[1] == "set-sink-mute":
                sink = self._find_sink(args[2])
                if sink is None:
                    return subprocess.CompletedProcess(args, 1, "", "no such sink")
                sink["mute"] = args[3] in ("1", "true", "yes")
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[1] == "set-sink-volume":
                sink = self._find_sink(args[2])
                if sink is None:
                    return subprocess.CompletedProcess(args, 1, "", "no such sink")
                raw_args = args[3:]
                if len(raw_args) == 1 and raw_args[0].endswith("%"):
                    pct = int(raw_args[0][:-1])
                    val = int(round(pct / 100.0 * 65536))
                    sink["volume"]["front-left"]["value"] = val
                    sink["volume"]["front-right"]["value"] = val
                elif len(raw_args) >= 2:
                    sink["volume"]["front-left"]["value"] = int(raw_args[0])
                    sink["volume"]["front-right"]["value"] = int(raw_args[1])
                else:
                    val = int(raw_args[0])
                    sink["volume"]["front-left"]["value"] = val
                    sink["volume"]["front-right"]["value"] = val
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 1, "", f"unsupported: {args}")

        if exe in ("pw-play", "paplay"):
            target = None
            for token in args[1:]:
                if token.startswith("--target="):
                    target = token.split("=", 1)[1]
                elif token.startswith("--device="):
                    target = token.split("=", 1)[1]
            sink = self._find_sink(target or self.default_sink)
            self.play_observations.append(
                {
                    "exe": exe,
                    "args": list(args),
                    "sink_state": copy.deepcopy(sink),
                }
            )
            if self.pw_play_raises is not None:
                raise self.pw_play_raises
            return subprocess.CompletedProcess(args, self.pw_play_rc, "", "")

        return subprocess.CompletedProcess(args, 1, "", f"unexpected exe: {exe}")


class PlayToneTests(unittest.TestCase):
    def _make_config(
        self,
        tmp: Path,
        *,
        volume: float = 0.5,
        force_speakers: bool = True,
        unmute: bool = True,
        sink_name: str | None = None,
        port_name: str | None = None,
    ) -> play_tone.PlaybackConfig:
        sound = tmp / "goodbye.ogg"
        sound.write_bytes(b"OggSfake")
        runtime = tmp / "run"
        runtime.mkdir(exist_ok=True)
        return play_tone.PlaybackConfig(
            sound_file=str(sound),
            volume=volume,
            timeout_seconds=5.0,
            force_speakers=force_speakers,
            unmute=unmute,
            sink_name=sink_name,
            port_name=port_name,
            runtime_dir=runtime,
            pactl_bin="pactl",
            pw_play_bin="pw-play",
            paplay_bin="paplay",
            lock_file=runtime / "tone.lock",
        )

    def test_muted_high_volume_speakers_unmutes_without_pop_and_restores(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(Path(td), volume=0.5)
            sink = _internal_speaker_sink(mute=True, vol_left=65536, vol_right=60000)
            env = FakeAudioEnv(sinks=[sink])
            player = play_tone.TonePlayer(
                cfg,
                run_cmd=env.run_cmd,
                sleep_fn=lambda _: None,
                is_socket_fn=lambda _: True,
            )

            self.assertTrue(player.play())
            self.assertEqual(len(env.play_observations), 1)
            obs = env.play_observations[0]
            self.assertEqual(obs["exe"], "pw-play")
            self.assertIn("--volume=1.000", obs["args"])
            self.assertIn(f"--target={sink['name']}", obs["args"])
            self.assertFalse(obs["sink_state"]["mute"])
            self.assertEqual(obs["sink_state"]["volume"]["front-left"]["value"], 32768)

            # Volume set before unmute, and mute restored before volume restore.
            vol_set_idx = env.commands.index(
                ["pactl", "set-sink-volume", sink["name"], "50%"]
            )
            unmute_idx = env.commands.index(
                ["pactl", "set-sink-mute", sink["name"], "0"]
            )
            play_idx = next(i for i, c in enumerate(env.commands) if c[0] == "pw-play")
            remute_idx = env.commands.index(
                ["pactl", "set-sink-mute", sink["name"], "1"]
            )
            vol_restore_idx = env.commands.index(
                ["pactl", "set-sink-volume", sink["name"], "65536", "60000"]
            )
            self.assertLess(vol_set_idx, unmute_idx)
            self.assertLess(unmute_idx, play_idx)
            self.assertLess(play_idx, remute_idx)
            self.assertLess(remute_idx, vol_restore_idx)

            # Final state matches exact pre-call state (idempotent across calls).
            self.assertTrue(env.sinks[0]["mute"])
            self.assertEqual(env.sinks[0]["volume"]["front-left"]["value"], 65536)
            self.assertEqual(env.sinks[0]["volume"]["front-right"]["value"], 60000)

            # Second invocation produces the exact same audible state and final restore.
            self.assertTrue(player.play())
            self.assertEqual(len(env.play_observations), 2)
            self.assertTrue(env.sinks[0]["mute"])
            self.assertEqual(env.sinks[0]["volume"]["front-left"]["value"], 65536)
            self.assertEqual(env.sinks[0]["volume"]["front-right"]["value"], 60000)

    def test_bluetooth_default_sink_routes_directly_to_internal_speakers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(Path(td), volume=0.5)
            bt = _bluetooth_sink()
            spk = _internal_speaker_sink(mute=True, vol_left=20000, vol_right=20000)
            env = FakeAudioEnv(sinks=[bt, spk], default_sink=bt["name"])
            player = play_tone.TonePlayer(
                cfg,
                run_cmd=env.run_cmd,
                sleep_fn=lambda _: None,
                is_socket_fn=lambda _: True,
            )

            self.assertTrue(player.play())
            obs = env.play_observations[0]
            self.assertIn(f"--target={spk['name']}", obs["args"])
            self.assertFalse(obs["sink_state"]["mute"])
            # Bluetooth sink was never modified; internal speakers restored.
            self.assertEqual(
                env._find_sink(bt["name"])["volume"]["front-left"]["value"], 50000
            )
            self.assertTrue(env._find_sink(spk["name"])["mute"])
            self.assertEqual(
                env._find_sink(spk["name"])["volume"]["front-left"]["value"], 20000
            )

    def test_wired_headphones_port_switches_to_speakers_and_restores_both_routes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(Path(td), volume=0.3)
            spk = _internal_speaker_sink(
                mute=False,
                vol_left=40000,
                vol_right=40000,
                active_port="analog-output-headphones",
                headphones_available="available",
            )
            env = FakeAudioEnv(
                sinks=[spk],
                port_states={
                    (spk["name"], "analog-output-speaker"): (True, 10000, 10000)
                },
            )
            player = play_tone.TonePlayer(
                cfg,
                run_cmd=env.run_cmd,
                sleep_fn=lambda _: None,
                is_socket_fn=lambda _: True,
            )

            self.assertTrue(player.play())
            obs = env.play_observations[0]
            self.assertEqual(obs["sink_state"]["active_port"], "analog-output-speaker")
            self.assertFalse(obs["sink_state"]["mute"])
            self.assertEqual(
                obs["sink_state"]["volume"]["front-left"]["value"], round(0.3 * 65536)
            )

            # Restored headphones port and speaker route's original muted/10000 state.
            self.assertEqual(env.sinks[0]["active_port"], "analog-output-headphones")
            self.assertFalse(env.sinks[0]["mute"])
            self.assertEqual(env.sinks[0]["volume"]["front-left"]["value"], 40000)
            self.assertEqual(
                env.port_states[(spk["name"], "analog-output-speaker")],
                (True, 10000, 10000),
            )

    def test_hdmi_card_profile_temporarily_switches_to_analog_and_restores(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(Path(td), volume=0.8)
            analog = _internal_speaker_sink(mute=True, vol_left=46396, vol_right=46396)
            env = FakeAudioEnv(
                sinks=[_hdmi_sink()],
                cards=[_internal_card(active_profile="output:hdmi-stereo")],
                analog_sink_on_profile=analog,
            )
            player = play_tone.TonePlayer(
                cfg,
                run_cmd=env.run_cmd,
                sleep_fn=lambda _: None,
                is_socket_fn=lambda _: True,
            )

            self.assertTrue(player.play())
            obs = env.play_observations[0]
            self.assertEqual(obs["sink_state"]["name"], analog["name"])
            self.assertEqual(
                obs["sink_state"]["volume"]["front-left"]["value"], round(0.8 * 65536)
            )
            self.assertEqual(env.cards[0]["active_profile"], "output:hdmi-stereo")

    def test_restores_audio_state_even_when_playback_interrupts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(Path(td), volume=0.5)
            spk = _internal_speaker_sink(mute=True, vol_left=46396, vol_right=46396)
            env = FakeAudioEnv(sinks=[spk], pw_play_raises=SystemExit(143))
            player = play_tone.TonePlayer(
                cfg,
                run_cmd=env.run_cmd,
                sleep_fn=lambda _: None,
                is_socket_fn=lambda _: True,
            )

            with self.assertRaises(SystemExit):
                player.play()
            self.assertTrue(env.sinks[0]["mute"])
            self.assertEqual(env.sinks[0]["volume"]["front-left"]["value"], 46396)

    def test_no_unmute_preserves_sink_volume_and_uses_stream_volume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(
                Path(td), volume=0.5, force_speakers=True, unmute=False
            )
            spk = _internal_speaker_sink(mute=True, vol_left=46396, vol_right=46396)
            env = FakeAudioEnv(sinks=[spk])
            player = play_tone.TonePlayer(
                cfg,
                run_cmd=env.run_cmd,
                sleep_fn=lambda _: None,
                is_socket_fn=lambda _: True,
            )

            self.assertTrue(player.play())
            obs = env.play_observations[0]
            self.assertIn("--volume=0.500", obs["args"])
            self.assertIn(f"--target={spk['name']}", obs["args"])
            self.assertTrue(env.sinks[0]["mute"])
            self.assertFalse(any(cmd[1:2] == ["set-sink-mute"] for cmd in env.commands))
            self.assertFalse(
                any(cmd[1:2] == ["set-sink-volume"] for cmd in env.commands)
            )

    def test_pipewire_without_pulse_socket_falls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(Path(td), volume=0.5)
            env = FakeAudioEnv(sinks=[])
            player = play_tone.TonePlayer(
                cfg,
                run_cmd=env.run_cmd,
                sleep_fn=lambda _: None,
                is_socket_fn=lambda p: p.name == "pipewire-0",
            )

            self.assertTrue(player.play())
            self.assertEqual(len(env.play_observations), 1)
            self.assertIn("--volume=0.500", env.play_observations[0]["args"])
            self.assertFalse(any(cmd[0] == "pactl" for cmd in env.commands))


if __name__ == "__main__":
    unittest.main()
