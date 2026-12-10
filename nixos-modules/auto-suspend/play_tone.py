#!/usr/bin/env python3
"""Play the hibernate alert tone on speakers with idempotent audio restoration."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator


@dataclass(frozen=True)
class PlaybackConfig:
    sound_file: str
    volume: float
    timeout_seconds: float
    force_speakers: bool
    unmute: bool
    sink_name: str | None
    port_name: str | None
    runtime_dir: Path
    pactl_bin: str
    pw_play_bin: str
    paplay_bin: str
    lock_file: Path | None = None
    profile_wait_seconds: float = 1.0
    profile_poll_interval: float = 0.05


def _clamp_volume(volume: float) -> float:
    return max(0.0, min(1.0, float(volume)))


def _run_cmd(
    args: list[str], *, timeout: float | None = 3.0
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(
            args=args, returncode=124, stdout="", stderr=str(exc)
        )


def _is_speaker_port_meta(name: str, meta: dict[str, Any]) -> bool:
    port_type = str(meta.get("type") or "").lower()
    props = meta.get("properties") or {}
    prop_type = str(props.get("port.type") or "").lower()
    return port_type == "speaker" or prop_type == "speaker" or "speaker" in name.lower()


def find_speaker_port(
    ports: list[dict[str, Any]], explicit_port: str | None = None
) -> str | None:
    """Return the best speaker port name from a sink's ports list."""
    if explicit_port:
        for port in ports:
            if port.get("name") == explicit_port:
                return explicit_port
        return None

    candidates: list[tuple[int, int, int, str]] = []
    for port in ports:
        name = str(port.get("name") or "")
        if not name or not _is_speaker_port_meta(name, port):
            continue
        availability = str(port.get("availability") or "").lower()
        is_available = 0 if availability == "not available" else 1
        props = port.get("properties") or {}
        exact_type = (
            1
            if str(port.get("type") or "").lower() == "speaker"
            or str(props.get("port.type") or "").lower() == "speaker"
            else 0
        )
        priority = int(port.get("priority") or 0)
        candidates.append((is_available, exact_type, priority, name))

    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][3]


def _is_internal_sink(sink: dict[str, Any]) -> bool:
    props = sink.get("properties") or {}
    return str(props.get("device.form_factor") or "").lower() == "internal"


def _is_alsa_sink(sink: dict[str, Any]) -> bool:
    props = sink.get("properties") or {}
    name = str(sink.get("name") or "")
    return str(props.get("device.api") or "").lower() == "alsa" or name.startswith(
        "alsa_output."
    )


def _is_pci_sink(sink: dict[str, Any]) -> bool:
    props = sink.get("properties") or {}
    name = str(sink.get("name") or "")
    return str(props.get("device.bus") or "").lower() == "pci" or ".pci-" in name


def select_speaker_sink(
    sinks: list[dict[str, Any]],
    *,
    explicit_sink: str | None = None,
    explicit_port: str | None = None,
    prefer_speaker_port: bool = True,
) -> tuple[dict[str, Any], str | None] | None:
    """Select the target sink and optional port name from `pactl list sinks`."""
    if explicit_sink:
        for sink in sinks:
            if sink.get("name") == explicit_sink:
                if explicit_port is not None:
                    port = find_speaker_port(sink.get("ports") or [], explicit_port)
                    return sink, port or explicit_port
                if prefer_speaker_port:
                    port = find_speaker_port(sink.get("ports") or [], None)
                    return sink, port
                return sink, None
        return None

    with_speaker_port: list[tuple[int, int, int, int, dict[str, Any], str]] = []
    for sink in sinks:
        ports = sink.get("ports") or []
        port_name = find_speaker_port(ports, explicit_port)
        if not port_name:
            continue
        port_priority = 0
        for port in ports:
            if port.get("name") == port_name:
                port_priority = int(port.get("priority") or 0)
                break
        with_speaker_port.append(
            (
                1 if _is_internal_sink(sink) else 0,
                1 if _is_alsa_sink(sink) else 0,
                1 if _is_pci_sink(sink) else 0,
                port_priority,
                sink,
                port_name,
            )
        )

    if with_speaker_port:
        with_speaker_port.sort(key=lambda item: item[:4], reverse=True)
        _, _, _, _, sink, port_name = with_speaker_port[0]
        return sink, port_name

    # Some internal ALSA codecs expose a single speaker sink without named ports.
    if explicit_port is None:
        portless_internal: list[tuple[int, int, dict[str, Any]]] = []
        for sink in sinks:
            name = str(sink.get("name") or "").lower()
            if not (_is_internal_sink(sink) and _is_alsa_sink(sink)):
                continue
            if "hdmi" in name or "iec958" in name:
                continue
            if sink.get("ports"):
                continue
            portless_internal.append(
                (1 if _is_pci_sink(sink) else 0, int(sink.get("index") or 0), sink)
            )
        if portless_internal:
            portless_internal.sort(key=lambda item: item[:2], reverse=True)
            return portless_internal[0][2], None

    return None


def select_speaker_card_profile(
    cards: list[dict[str, Any]], *, explicit_port: str | None = None
) -> tuple[str, str | None, str] | None:
    """Find an audio card profile that exposes an internal speaker port.

    Returns `(card_name, current_active_profile, target_profile)` when a card
    can be switched to expose speakers.
    """
    candidates: list[tuple[int, int, int, int, int, str, str | None, str]] = []
    for card in cards:
        card_name = str(card.get("name") or "")
        if not card_name:
            continue
        props = card.get("properties") or {}
        is_internal = (
            1 if str(props.get("device.form_factor") or "").lower() == "internal" else 0
        )
        is_alsa = (
            1
            if str(props.get("device.api") or "").lower() == "alsa"
            or card_name.startswith("alsa_card.")
            else 0
        )
        active_profile = card.get("active_profile")
        active_has_input = bool(active_profile and "input:" in str(active_profile))
        profiles_map = card.get("profiles") or {}
        ports_map = card.get("ports") or {}

        for port_name, port_meta in ports_map.items():
            if explicit_port is not None:
                if port_name != explicit_port:
                    continue
            elif not _is_speaker_port_meta(port_name, port_meta):
                continue

            port_priority = int(port_meta.get("priority") or 0)
            for profile_name in port_meta.get("profiles") or []:
                profile_meta = profiles_map.get(profile_name) or {}
                if profile_meta.get("available") is False:
                    continue
                if int(profile_meta.get("sinks") or 1) <= 0:
                    continue
                keeps_input = (
                    1
                    if active_has_input and int(profile_meta.get("sources") or 0) > 0
                    else 0
                )
                profile_priority = int(profile_meta.get("priority") or 0)
                candidates.append(
                    (
                        is_internal,
                        is_alsa,
                        keeps_input,
                        port_priority,
                        profile_priority,
                        card_name,
                        str(active_profile) if active_profile else None,
                        str(profile_name),
                    )
                )

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[:5], reverse=True)
    _, _, _, _, _, card_name, active_profile, target_profile = candidates[0]
    return card_name, active_profile, target_profile


def extract_channel_volumes(sink: dict[str, Any]) -> list[str]:
    """Extract raw per-channel PulseAudio volume integers in channel_map order."""
    vol_map = sink.get("volume") or {}
    if not isinstance(vol_map, dict) or not vol_map:
        return []

    channel_map = [
        ch.strip() for ch in str(sink.get("channel_map") or "").split(",") if ch.strip()
    ]
    ordered_keys = [ch for ch in channel_map if ch in vol_map]
    if not ordered_keys:
        ordered_keys = list(vol_map.keys())

    values: list[str] = []
    for key in ordered_keys:
        entry = vol_map.get(key)
        if isinstance(entry, dict) and entry.get("value") is not None:
            values.append(str(int(entry["value"])))
    return values


@contextlib.contextmanager
def _exclusive_lock(lock_file: Path | None) -> Iterator[None]:
    if lock_file is None:
        yield
        return
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_file.open("a+", encoding="utf-8")
    except OSError:
        yield
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


class TonePlayer:
    """Coordinate speaker routing, unmute/volume override, playback, and restore."""

    def __init__(
        self,
        config: PlaybackConfig,
        *,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] = _run_cmd,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        is_socket_fn: Callable[[Path], bool] | None = None,
    ) -> None:
        self.config = config
        self.run_cmd = run_cmd
        self.sleep_fn = sleep_fn
        self.monotonic_fn = monotonic_fn
        self.is_socket_fn = is_socket_fn or Path.is_socket

    def _pactl_json(self, *args: str) -> Any | None:
        proc = self.run_cmd(
            [self.config.pactl_bin, "--format=json", *args], timeout=3.0
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None

    def _pactl(self, *args: str) -> bool:
        proc = self.run_cmd([self.config.pactl_bin, *args], timeout=3.0)
        return proc.returncode == 0

    def _get_default_sink_name(self) -> str | None:
        proc = self.run_cmd([self.config.pactl_bin, "get-default-sink"], timeout=3.0)
        if proc.returncode != 0:
            return None
        name = proc.stdout.strip()
        return name or None

    def _find_sink_by_name(self, sink_name: str) -> dict[str, Any] | None:
        sinks = self._pactl_json("list", "sinks")
        if not isinstance(sinks, list):
            return None
        for sink in sinks:
            if sink.get("name") == sink_name:
                return sink
        return None

    def _play_stream(self, *, target_sink: str | None, stream_volume: float) -> bool:
        has_pw = self.is_socket_fn(self.config.runtime_dir / "pipewire-0")
        has_pulse = self.is_socket_fn(self.config.runtime_dir / "pulse" / "native")
        vol = _clamp_volume(stream_volume)

        if has_pw:
            cmd = [
                self.config.pw_play_bin,
                "--media-role=Notification",
                f"--volume={vol:.3f}",
            ]
            if target_sink:
                cmd.append(f"--target={target_sink}")
            cmd.append(self.config.sound_file)
            proc = self.run_cmd(cmd, timeout=self.config.timeout_seconds)
            if proc.returncode == 0:
                return True

        if has_pulse:
            pulse_vol = int(round(vol * 65536))
            cmd = [
                self.config.paplay_bin,
                f"--volume={pulse_vol}",
            ]
            if target_sink:
                cmd.append(f"--device={target_sink}")
            cmd.append(self.config.sound_file)
            proc = self.run_cmd(cmd, timeout=self.config.timeout_seconds)
            return proc.returncode == 0

        return False

    def play(self) -> bool:
        volume = _clamp_volume(self.config.volume)
        if not self.config.sound_file or volume <= 0.0:
            return True
        if not Path(self.config.sound_file).is_file():
            return False

        has_pw = self.is_socket_fn(self.config.runtime_dir / "pipewire-0")
        has_pulse = self.is_socket_fn(self.config.runtime_dir / "pulse" / "native")
        if not has_pw and not has_pulse:
            return False

        need_pactl = has_pulse and (
            self.config.force_speakers
            or self.config.unmute
            or self.config.sink_name is not None
            or self.config.port_name is not None
        )
        if not need_pactl:
            return self._play_stream(
                target_sink=self.config.sink_name, stream_volume=volume
            )

        with _exclusive_lock(self.config.lock_file):
            return self._play_with_pactl(volume)

    def _play_with_pactl(self, volume: float) -> bool:
        saved_card_profile: tuple[str, str] | None = None
        saved_port: tuple[str, str] | None = None
        saved_mute: tuple[str, bool] | None = None
        saved_volumes: tuple[str, list[str]] | None = None

        try:
            sinks = self._pactl_json("list", "sinks")
            if not isinstance(sinks, list):
                return self._play_stream(
                    target_sink=self.config.sink_name, stream_volume=volume
                )

            target_sink: dict[str, Any] | None = None
            target_port: str | None = None

            if self.config.force_speakers or self.config.sink_name is not None:
                found = select_speaker_sink(
                    sinks,
                    explicit_sink=self.config.sink_name,
                    explicit_port=self.config.port_name,
                    prefer_speaker_port=self.config.force_speakers,
                )
                if found is not None:
                    target_sink, target_port = found
                elif self.config.force_speakers and self.config.sink_name is None:
                    cards = self._pactl_json("list", "cards")
                    if isinstance(cards, list):
                        card_choice = select_speaker_card_profile(
                            cards, explicit_port=self.config.port_name
                        )
                        if card_choice is not None:
                            card_name, prev_profile, next_profile = card_choice
                            if prev_profile != next_profile and self._pactl(
                                "set-card-profile", card_name, next_profile
                            ):
                                if prev_profile is not None:
                                    saved_card_profile = (card_name, prev_profile)
                                deadline = (
                                    self.monotonic_fn()
                                    + self.config.profile_wait_seconds
                                )
                                while True:
                                    refreshed = self._pactl_json("list", "sinks")
                                    if isinstance(refreshed, list):
                                        sinks = refreshed
                                        found = select_speaker_sink(
                                            refreshed,
                                            explicit_port=self.config.port_name,
                                            prefer_speaker_port=True,
                                        )
                                        if found is not None:
                                            target_sink, target_port = found
                                            break
                                    if self.monotonic_fn() >= deadline:
                                        break
                                    self.sleep_fn(self.config.profile_poll_interval)

            if target_sink is None:
                default_name = self._get_default_sink_name()
                if default_name:
                    for sink in sinks:
                        if sink.get("name") == default_name:
                            target_sink = sink
                            if self.config.port_name:
                                target_port = find_speaker_port(
                                    sink.get("ports") or [], self.config.port_name
                                )
                            break

            if target_sink is None:
                return self._play_stream(
                    target_sink=self.config.sink_name, stream_volume=volume
                )

            sink_name = str(target_sink["name"])

            # Switch port first so volume/mute snapshots capture the speaker route.
            prev_port = target_sink.get("active_port")
            if target_port and target_port != prev_port:
                if self._pactl("set-sink-port", sink_name, target_port):
                    if prev_port:
                        saved_port = (sink_name, str(prev_port))
                    refreshed_sink = self._find_sink_by_name(sink_name)
                    if refreshed_sink is not None:
                        target_sink = refreshed_sink

            stream_volume = volume
            if self.config.unmute:
                prev_mute = bool(target_sink.get("mute"))
                prev_vols = extract_channel_volumes(target_sink)
                target_pct = f"{round(volume * 100)}%"

                # Set target volume before unmuting to avoid a loud pop when
                # unmuting a sink that was muted at high volume.
                vol_set = self._pactl("set-sink-volume", sink_name, target_pct)
                if vol_set and prev_vols:
                    saved_volumes = (sink_name, prev_vols)
                if self._pactl("set-sink-mute", sink_name, "0"):
                    saved_mute = (sink_name, prev_mute)
                stream_volume = 1.0 if vol_set else volume

            return self._play_stream(target_sink=sink_name, stream_volume=stream_volume)
        finally:
            # Restore in reverse order; if originally muted, mute before
            # restoring volume so a muted high-volume sink never pops.
            if saved_mute is not None and saved_mute[1]:
                self._pactl("set-sink-mute", saved_mute[0], "1")
            if saved_volumes is not None:
                self._pactl("set-sink-volume", saved_volumes[0], *saved_volumes[1])
            if saved_mute is not None and not saved_mute[1]:
                self._pactl("set-sink-mute", saved_mute[0], "0")
            if saved_port is not None:
                self._pactl("set-sink-port", saved_port[0], saved_port[1])
            if saved_card_profile is not None:
                self._pactl(
                    "set-card-profile", saved_card_profile[0], saved_card_profile[1]
                )


def _install_signal_handlers() -> None:
    def _handle_signal(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Play the auto-suspend tone on speakers and restore audio state."
    )
    parser.add_argument("sound_file", help="Path to the audio file to play.")
    parser.add_argument(
        "--volume",
        type=float,
        default=0.5,
        help="Target playback volume in [0.0, 1.0] (default: 0.5).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="Maximum playback duration in seconds (default: 5.0).",
    )
    parser.add_argument(
        "--force-speakers",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Route playback to the built-in speakers sink/port (default: true).",
    )
    parser.add_argument(
        "--unmute",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Unmute and set target sink volume before playing, then restore (default: true).",
    )
    parser.add_argument(
        "--sink", default=None, help="Explicit PipeWire/PulseAudio sink name."
    )
    parser.add_argument("--port", default=None, help="Explicit sink port name.")
    parser.add_argument(
        "--runtime-dir",
        default=os.environ.get("XDG_RUNTIME_DIR", ""),
        help="User runtime directory containing PipeWire/PulseAudio sockets.",
    )
    parser.add_argument("--pactl", default="pactl", help="Path to pactl binary.")
    parser.add_argument("--pw-play", default="pw-play", help="Path to pw-play binary.")
    parser.add_argument("--paplay", default="paplay", help="Path to paplay binary.")
    parser.add_argument("--lock-file", default=None, help="Lock file path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _install_signal_handlers()
    args = parse_args(argv)
    if not args.runtime_dir:
        return 0

    runtime_dir = Path(args.runtime_dir)
    lock_file = (
        Path(args.lock_file)
        if args.lock_file
        else runtime_dir / "auto-suspend-play-tone.lock"
    )
    config = PlaybackConfig(
        sound_file=args.sound_file,
        volume=args.volume,
        timeout_seconds=args.timeout,
        force_speakers=args.force_speakers,
        unmute=args.unmute,
        sink_name=args.sink or None,
        port_name=args.port or None,
        runtime_dir=runtime_dir,
        pactl_bin=args.pactl,
        pw_play_bin=args.pw_play,
        paplay_bin=args.paplay,
        lock_file=lock_file,
    )
    TonePlayer(config).play()
    return 0


if __name__ == "__main__":
    sys.exit(main())
