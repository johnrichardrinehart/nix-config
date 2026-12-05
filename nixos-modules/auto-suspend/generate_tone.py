#!/usr/bin/env python3
"""Synthesize a clean PCM WAV notification/hibernate tone from a JSON spec."""

from __future__ import annotations

import json
import math
import struct
import sys
import wave
from pathlib import Path
from typing import Any


def synthesize_samples(
    notes: list[dict[str, Any]],
    sample_rate_hz: int = 48000,
    fade_in_ms: float = 35.0,
    fade_out_ms: float = 140.0,
    peak_amplitude: float = 0.88,
) -> list[int]:
    """Generate 16-bit signed PCM mono samples for a sequence of tone notes or glides.

    Each note supports:
      - frequencyHz: starting frequency in Hz (required, > 0)
      - endFrequencyHz: optional ending frequency in Hz for a smooth logarithmic glide
      - durationMs: note duration in milliseconds (required, > 0)
      - gapMs: trailing silence in milliseconds (default 0)
      - purrHz: optional amplitude-modulation rate in Hz for a purring texture (default 0)
      - purrDepth: modulation depth in [0.0, 1.0] (default 0)
    """
    if sample_rate_hz <= 0:
        raise ValueError("sample_rate_hz must be positive")
    if not notes:
        raise ValueError("notes must not be empty")

    samples: list[int] = []
    max_int16 = 32767
    fade_in_max = max(1, int(round(sample_rate_hz * fade_in_ms / 1000.0)))
    fade_out_max = max(1, int(round(sample_rate_hz * fade_out_ms / 1000.0)))

    for note in notes:
        f_start = float(note["frequencyHz"])
        f_end_raw = note.get("endFrequencyHz")
        f_end = float(f_end_raw) if f_end_raw is not None else f_start
        duration_ms = float(note["durationMs"])
        gap_ms = float(note.get("gapMs", 0.0))
        purr_hz = float(note.get("purrHz") or 0.0)
        purr_depth = float(note.get("purrDepth") or 0.0)

        if f_start <= 0 or f_end <= 0:
            raise ValueError(
                f"note frequencies must be positive, got {f_start} -> {f_end}"
            )
        if duration_ms <= 0:
            raise ValueError(f"note durationMs must be positive, got {duration_ms}")
        if gap_ms < 0:
            raise ValueError(f"note gapMs must be non-negative, got {gap_ms}")
        if purr_hz < 0 or not (0.0 <= purr_depth <= 1.0):
            raise ValueError(
                f"invalid purr parameters: purrHz={purr_hz}, purrDepth={purr_depth}"
            )

        num_samples = max(1, int(round(sample_rate_hz * duration_ms / 1000.0)))
        fade_in_len = min(fade_in_max, num_samples // 2)
        fade_out_len = min(fade_out_max, num_samples // 2)

        phase = 0.0
        purr_phase = 0.0
        for i in range(num_samples):
            frac = i / max(1, num_samples - 1)
            # Smooth logarithmic pitch glide so frequency descent sounds musical.
            inst_freq = f_start * ((f_end / f_start) ** frac)
            phase += 2.0 * math.pi * inst_freq / sample_rate_hz

            # Warm bass-friendly harmonic blend (helps small laptop speakers
            # convey low fundamentals via missing-fundamental perception).
            raw = (
                0.62 * math.sin(phase)
                + 0.26 * math.sin(2.0 * phase)
                + 0.09 * math.sin(3.0 * phase)
                + 0.03 * math.sin(4.0 * phase)
            )

            # Optional purr amplitude modulation, gently slowing with a downward glide.
            mod = 1.0
            if purr_hz > 0 and purr_depth > 0:
                inst_purr = (
                    purr_hz * (1.0 - 0.30 * frac) if f_end < f_start else purr_hz
                )
                purr_phase += 2.0 * math.pi * inst_purr / sample_rate_hz
                mod = (1.0 - purr_depth) + purr_depth * (
                    0.5 * (1.0 + math.sin(purr_phase))
                )

            env = 1.0
            if fade_in_len > 0 and i < fade_in_len:
                env *= 0.5 * (1.0 - math.cos(math.pi * i / fade_in_len))
            if fade_out_len > 0 and i >= num_samples - fade_out_len:
                rem = num_samples - 1 - i
                env *= 0.5 * (1.0 - math.cos(math.pi * rem / fade_out_len))

            value = max(-1.0, min(1.0, raw * mod * env * peak_amplitude))
            samples.append(int(round(value * max_int16)))

        gap_samples = int(round(sample_rate_hz * gap_ms / 1000.0))
        if gap_samples > 0:
            samples.extend([0] * gap_samples)

    return samples


def write_wav(path: Path, samples: list[int], sample_rate_hz: int = 48000) -> None:
    """Write 16-bit signed mono PCM samples to a WAV file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate_hz)
        wav.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(f"usage: {argv[0]} <spec.json> <output.wav>", file=sys.stderr)
        return 2

    spec = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    sample_rate_hz = int(spec.get("sampleRateHz", 48000))
    notes = spec["notes"]
    samples = synthesize_samples(notes=notes, sample_rate_hz=sample_rate_hz)
    write_wav(Path(argv[2]), samples=samples, sample_rate_hz=sample_rate_hz)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
