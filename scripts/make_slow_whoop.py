#!/usr/bin/env python3
"""Write the slow whoop alarm sound for the Sonos Admin's Sounds library.

The Dutch evacuation tone (NEN 2575): a tone that rises from 500 Hz to
1200 Hz in 3.5 s, then 0.5 s of silence, repeated. Most sounder tables
(Eaton, Siemens, Auer) give these values; a few give a 3 s rise. Check
the current NEN text if the exact timing matters for your project.

The file is a plain 16-bit mono WAV at 22.05 kHz: every Sonos speaker
plays it, and 8 cycles (32 s) stay well under the Admin's 2 MB limit
per sound. The Player block starts the file again when it ends, so the
alarm keeps sounding for as long as the Alarm input is 1.

Usage:  python3 scripts/make_slow_whoop.py [output.wav] [--cycles N]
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

DEFAULT_OUT = Path(__file__).resolve().parents[1] / "sounds" / "slow-whoop-nen2575.wav"


def one_cycle():
    """16-bit samples of one rise plus the pause after it."""
    n_rise = int(round(RISE_S * RATE))
    n_fade = int(round(FADE_S * RATE))
    sweep = (F_HIGH - F_LOW) / RISE_S       # Hz per second
    out = []
    for i in range(n_rise):
        t = i / RATE
        # Phase of a linear sweep: 2*pi * (f0*t + sweep*t^2/2).
        phase = 2.0 * math.pi * (F_LOW * t + 0.5 * sweep * t * t)
        gain = LEVEL * min(1.0, i / n_fade, (n_rise - 1 - i) / n_fade)
        out.append(int(round(32767 * gain * math.sin(phase))))
    out.extend([0] * int(round(PAUSE_S * RATE)))
    return out


def write(path, cycles):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cycle = one_cycle()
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
    ap.add_argument("--cycles", type=int, default=8,
                    help="number of 4-second cycles in the file (default 8)")
    args = ap.parse_args()
    path, size = write(args.out, max(1, args.cycles))
    print("{}: {} bytes, {:.1f} s".format(path, size, max(1, args.cycles) * (RISE_S + PAUSE_S)))


if __name__ == "__main__":
    main()
