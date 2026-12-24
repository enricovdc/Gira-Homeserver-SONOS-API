#!/usr/bin/env python3
"""Write the slow whoop alarm sound for the Sonos Admin's Sounds library.

The Dutch evacuation tone (NEN 2575): a tone that rises from 500 Hz to
1200 Hz in 3.5 s, then 0.5 s of silence, repeated. Most sounder tables
(Eaton, Siemens, Auer) give these values; a few give a 3 s rise. Check
the current NEN text if the exact timing matters for your project.

Waveform: electronic sounders drive their piezo or speaker with a
square wave, and its odd harmonics give the piercing, buzzing sound
people know from a real alarm. That is the default here ("square").
"sine" is the pure tone (soft and flat); "saw" adds the even harmonics
too, which sounds more like a siren horn. The harmonics are added one
by one up to 10 kHz and faded out above 8 kHz (a band-limited wave), so
the sweep stays clean and nothing folds back into audible noise.

The file is a plain 16-bit mono WAV at 22.05 kHz: every Sonos speaker
plays it, and 8 cycles (32 s) stay well under the Admin's 2 MB limit
per sound. The Player block starts the file again when it ends, so the
alarm keeps sounding for as long as the Alarm input is 1.

Usage:  python3 scripts/make_slow_whoop.py [output.wav] [--wave square|saw|sine] [--cycles N]
"""

import argparse
import math
import struct
import wave
from pathlib import Path

RATE = 22050          # samples per second
F_LOW = 500.0         # Hz at the start of each rise
F_HIGH = 1200.0       # Hz at the end of each rise
RISE_S = 3.5          # seconds the tone rises
PAUSE_S = 0.5         # seconds of silence after each rise
LEVEL = 0.8           # peak level (-2 dBFS): loud, never clipped
FADE_S = 0.01         # 10 ms in and out, so the tone starts and ends without a click
TOP_HZ = 10000.0      # no harmonic above this (Nyquist is 11025 Hz)
TAPER_HZ = 8000.0     # harmonics above this fade out towards TOP_HZ
WAVES = ("square", "saw", "sine")

DEFAULT_OUT = Path(__file__).resolve().parents[1] / "sounds" / "slow-whoop-nen2575.wav"


def _harmonics(wave_name):
    """(number, amplitude) of each harmonic of the waveform."""
    top = int(TOP_HZ // F_LOW)
    if wave_name == "sine":
        return [(1, 1.0)]
    if wave_name == "square":
        return [(k, 1.0 / k) for k in range(1, top + 1, 2)]
    if wave_name == "saw":
        return [(k, (1.0 if k % 2 else -1.0) / k) for k in range(1, top + 1)]
    raise ValueError("wave must be one of " + ", ".join(WAVES))


def _taper(freq):
    """Gain of a harmonic at freq: 1 up to TAPER_HZ, a smooth fade to 0
    at TOP_HZ, so a harmonic that moves past the top fades instead of
    dropping out with a click."""
    if freq <= TAPER_HZ:
        return 1.0
    if freq >= TOP_HZ:
        return 0.0
    x = (freq - TAPER_HZ) / (TOP_HZ - TAPER_HZ)
    return 0.5 * (1.0 + math.cos(math.pi * x))


def one_cycle(wave_name="square"):
    """16-bit samples of one rise plus the pause after it."""
    harmonics = _harmonics(wave_name)
    n_rise = int(round(RISE_S * RATE))
    n_fade = int(round(FADE_S * RATE))
    sweep = (F_HIGH - F_LOW) / RISE_S       # Hz per second
    raw = []
    for i in range(n_rise):
        t = i / RATE
        # Phase of a linear sweep: 2*pi * (f0*t + sweep*t^2/2); the
        # frequency right now is f0 + sweep*t.
        phase = 2.0 * math.pi * (F_LOW * t + 0.5 * sweep * t * t)
        freq = F_LOW + sweep * t
        v = 0.0
        for k, amp in harmonics:
            g = _taper(k * freq)
            if g:
                v += amp * g * math.sin(k * phase)
        raw.append(v * min(1.0, i / n_fade, (n_rise - 1 - i) / n_fade))
    scale = 32767 * LEVEL / max(abs(v) for v in raw)
    out = [int(round(v * scale)) for v in raw]
    out.extend([0] * int(round(PAUSE_S * RATE)))
    return out


def write(path, cycles=8, wave_name="square"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cycle = one_cycle(wave_name)
    frames = struct.pack("<%dh" % len(cycle), *cycle) * cycles
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(frames)
    return path, len(frames) + 44


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out", nargs="?", default=str(DEFAULT_OUT))
    ap.add_argument("--wave", choices=WAVES, default="square",
                    help="square (electronic sounder, default), saw (siren horn) or sine (pure tone)")
    ap.add_argument("--cycles", type=int, default=8,
                    help="number of 4-second cycles in the file (default 8)")
    args = ap.parse_args()
    cycles = max(1, args.cycles)
    path, size = write(args.out, cycles, args.wave)
    print("{}: {} bytes, {:.1f} s, {}".format(path, size, cycles * (RISE_S + PAUSE_S), args.wave))


if __name__ == "__main__":
    main()
