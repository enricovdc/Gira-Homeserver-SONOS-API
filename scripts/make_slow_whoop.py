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

The sound is made at 22.05 kHz and written as MP3 (64 kbit/s mono at
44.1 kHz, the most common MP3 form; needs ffmpeg) when the output name
ends in .mp3, the default: 8 cycles (32 s) are 0.25 MB. The Admin takes
at most 1 MB per sound and 3 MB together, because it saves its whole
library again after every change, while every Sonos block waits: as a
WAV (16-bit mono) a sound can be at most 23 s. The Player block starts
the file again when it ends, so the alarm keeps sounding for as long as
the Alarm input is 1.

With --speech the file holds a few whoop cycles (--whoops, default 3)
followed by a spoken message from a recording, then 1 s of silence;
the Player repeats the whole file. The recording may be any WAV (8 to
32 bit, any rate, mono or stereo), or anything ffmpeg can read (MP3,
M4A from a phone) when ffmpeg is installed. Silence at its start and
end is cut off, and the words are brought up the way a public address
system does it (compressor, then a look-ahead limiter). Whoop and words
are balanced by loudness as the ear hears it (ITU-R BS.1770), the whoop
3 LU above the words (--whoop-db to change). Speech can never be as
dense as a square wave, so the whoop in this file is about 10 dB
quieter than in the whoop-only file: set the alarm volume higher for it,
until the words are clearly understood everywhere.

With --whoops 0 --chime the message gets a two-tone gong instead of
the whoop: for a test message, which must not sound like an alarm.
Give --speech twice for the message in a second language after the
first (Dutch, then English), 1.2 s apart.

Usage:  python3 scripts/make_slow_whoop.py [output.mp3] [--wave square|saw|sine] [--cycles N]
        python3 scripts/make_slow_whoop.py output.mp3 --speech message.wav [--whoops 3] [--whoop-db 3]
        python3 scripts/make_slow_whoop.py test.mp3 --speech test-message.wav --whoops 0 --chime
        python3 scripts/make_slow_whoop.py out.mp3 --speech message-nl.wav --speech message-en.wav
"""

import argparse
import math
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

RATE = 22050          # samples per second
F_LOW = 500.0         # Hz at the start of each rise
F_HIGH = 1200.0       # Hz at the end of each rise
RISE_S = 3.5          # seconds the tone rises
PAUSE_S = 0.5         # seconds of silence after each rise
LEVEL = 0.8           # peak level (-2 dBFS): loud, never clipped
FADE_S = 0.01         # 10 ms in and out, so the tone starts and ends without a click
MAX_BYTES = 1024 * 1024       # the Admin's limit per sound (MAX_SOUND_BYTES)
MP3_KBPS = 64         # MP3 bit rate: plenty for speech and alarm tones, mono
MP3_RATE = 44100      # MP3 sample rate: MPEG-1, which every player decodes
SPEECH_GAP_S = 0.6    # silence between the last whoop and the words
LIMIT_DB = 6.0        # the limiter takes at most this much off the highest speech peaks
WHOOP_DB = 3.0        # whoop this much louder than the words, in LU (it has to draw attention)
LOOP_GAP_S = 1.0      # silence after the words, before the file starts again
LANG_GAP_S = 1.2      # silence between the message in one language and the next
TOP_HZ = 10000.0      # no harmonic above this (Nyquist is 11025 Hz)
TAPER_HZ = 8000.0     # harmonics above this fade out towards TOP_HZ
WAVES = ("square", "saw", "sine")

DEFAULT_OUT = Path(__file__).resolve().parents[1] / "sounds" / "slow-whoop-nen2575.mp3"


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


def _sweep(wave_name="square"):
    """One rise as floats, peak 1.0, with its 10 ms fades."""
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
    peak = max(abs(v) for v in raw)
    return [v / peak for v in raw]


def _pcm(samples):
    return struct.pack("<%dh" % len(samples),
                       *[max(-32767, min(32767, int(round(32767 * v)))) for v in samples])


def one_cycle(wave_name="square"):
    """16-bit samples of one rise plus the pause after it."""
    out = [int(round(32767 * LEVEL * v)) for v in _sweep(wave_name)]
    out.extend([0] * int(round(PAUSE_S * RATE)))
    return out


def _write_frames(path, frames):
    """Write 16-bit RATE mono frames as WAV, or as MP3 when the name ends
    in .mp3. (path, bytes written); ValueError when the file would not
    fit the Admin's library (MAX_BYTES)."""
    path = Path(path)
    seconds = len(frames) / 2.0 / RATE
    mp3 = path.suffix.lower() == ".mp3"
    if not mp3 and len(frames) + 44 > MAX_BYTES:
        raise ValueError("%.1f s is too long for a WAV sound (at most %.0f s): write .mp3, shorten "
                         "the message or use fewer whoops" % (seconds, (MAX_BYTES - 44) / 2.0 / RATE))
    path.parent.mkdir(parents=True, exist_ok=True)
    if mp3:
        data = _encode_mp3(frames)
        if len(data) > MAX_BYTES:
            raise ValueError("%.1f s is too long for one sound (%d bytes as MP3, at most %d)"
                             % (seconds, len(data), MAX_BYTES))
        path.write_bytes(data)
        return path, len(data)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(frames)
    return path, len(frames) + 44


def _encode_mp3(frames):
    """MP3 bytes (MP3_KBPS, mono, MP3_RATE) of 16-bit RATE mono frames,
    by ffmpeg with LAME. The LAME header lets players drop the encoder's
    padding, so the length stays exact and the loop has no extra gap."""
    exe = shutil.which("ffmpeg")
    if not exe:
        raise ValueError("ffmpeg is needed to write MP3; install it, or write .wav")
    # To a file, not a pipe: ffmpeg writes the LAME header (encoder delay
    # and padding) at the end, by seeking back to the start of the file.
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.mp3"
        run = subprocess.run([exe, "-v", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "-",
                              "-map_metadata", "-1", "-ar", str(MP3_RATE), "-ac", "1",
                              "-codec:a", "libmp3lame", "-b:a", "%dk" % MP3_KBPS, str(out)],
                             input=frames, capture_output=True)
        if run.returncode != 0 or not out.exists():
            raise ValueError("ffmpeg could not write MP3: %s"
                             % run.stderr.decode("utf-8", "replace").strip()[-200:])
        return out.read_bytes()


def write(path, cycles=8, wave_name="square"):
    cycle = one_cycle(wave_name)
    return _write_frames(path, struct.pack("<%dh" % len(cycle), *cycle) * cycles)


# ----- spoken message ------------------------------------------------------

def _read_wav(path):
    """(rate, mono floats -1..1) of a PCM WAV file, any width / channels."""
    with wave.open(str(path), "rb") as w:
        ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        data = w.readframes(n)
    if width == 1:
        vals = [(b - 128) / 128.0 for b in data]
    elif width == 2:
        vals = [v / 32768.0 for v in struct.unpack("<%dh" % (len(data) // 2), data)]
    elif width == 3:
        vals = [int.from_bytes(data[i:i + 3], "little", signed=True) / 8388608.0
                for i in range(0, len(data) - 2, 3)]
    elif width == 4:
        vals = [v / 2147483648.0 for v in struct.unpack("<%di" % (len(data) // 4), data)]
    else:
        raise ValueError("unsupported sample width: %d bytes" % width)
    if ch > 1:
        vals = [sum(vals[i:i + ch]) / ch for i in range(0, len(vals) - ch + 1, ch)]
    return rate, vals


def _read_ffmpeg(path):
    """Any format ffmpeg reads, decoded to RATE mono floats."""
    exe = shutil.which("ffmpeg")
    if not exe:
        raise ValueError("%s is not a PCM WAV file; save it as WAV, or install ffmpeg" % path)
    run = subprocess.run([exe, "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(RATE),
                          "-f", "s16le", "-"], capture_output=True)
    if run.returncode != 0:
        raise ValueError("ffmpeg could not read %s: %s" % (
            path, run.stderr.decode("utf-8", "replace").strip()[-200:]))
    out = run.stdout
    return RATE, [v / 32768.0 for v in struct.unpack("<%dh" % (len(out) // 2), out)]


def _resample(vals, rate):
    """Band-limited resampling to RATE (windowed sinc, 16 zero crossings
    each side): slow in pure Python, but only run once per message."""
    if rate == RATE:
        return list(vals)
    ratio = RATE / rate
    cut = min(1.0, ratio) * 0.95            # low-pass below the new Nyquist
    half = int(math.ceil(8 / cut))          # taps each side, in input samples
    n_out = int(len(vals) * ratio)
    out = []
    for j in range(n_out):
        x = j / ratio
        c = int(x)
        acc = 0.0
        for n in range(max(0, c - half + 1), min(len(vals), c + half + 1)):
            d = x - n
            if d == 0:
                h = cut
            else:
                a = math.pi * d * cut
                h = cut * math.sin(a) / a
            h *= 0.5 + 0.5 * math.cos(math.pi * d / (half + 1))   # Hann window
            acc += vals[n] * h
        out.append(acc)
    return out


def read_speech(path):
    """The recording as RATE mono floats."""
    try:
        rate, vals = _read_wav(path)
    except (wave.Error, EOFError):
        rate, vals = _read_ffmpeg(path)
    return _resample(vals, rate)


def _compress(vals, thr=0.1, ratio=3.0):
    """Even out loud and quiet words: an RMS detector (10 ms attack,
    150 ms release) and 3:1 above thr."""
    att = 1 - math.exp(-1 / (0.010 * RATE))
    rel = 1 - math.exp(-1 / (0.150 * RATE))
    env, out = 0.0, []
    for v in vals:
        e2 = v * v
        env += (e2 - env) * (att if e2 > env else rel)
        lvl = math.sqrt(env)
        out.append(v * ((thr / lvl) ** (1 - 1 / ratio) if lvl > thr else 1.0))
    return out


def _limit(vals, ceiling, look_s=0.005, release_s=0.06):
    """Look-ahead peak limiter: no sample above ceiling, and the gain
    moves smoothly (it starts going down look_s before a peak and comes
    back over release_s), so the limiting is not heard as distortion."""
    n, look = len(vals), max(1, int(look_s * RATE))
    need = [min(1.0, ceiling / abs(v)) if v else 1.0 for v in vals]
    # Lowest gain needed within the next `look` samples (sliding minimum).
    from collections import deque
    win, ahead = deque(), [1.0] * n
    for j in range(n + look):
        if j < n:
            while win and need[win[-1]] >= need[j]:
                win.pop()
            win.append(j)
        i = j - look
        if i >= 0:
            while win[0] < i:
                win.popleft()
            ahead[i] = need[win[0]]
    # Down at once, back up slowly.
    rel = 1 - math.exp(-1 / (release_s * RATE))
    g, held = 1.0, []
    for a in ahead:
        g = a if a < g else g + (a - g) * rel
        held.append(g)
    # Average over the look-ahead: the gain glides down, and is still
    # low enough at every peak (each value averaged is).
    out, acc = [], 0.0
    for i in range(n):
        acc += held[i]
        if i >= look:
            acc -= held[i - look]
        out.append(vals[i] * (acc / min(i + 1, look)))
    return out


def level_speech(vals):
    """Trim the silence at both ends, then bring the words up the way a
    public address system does: a compressor evens out loud and quiet
    words, and the speech is raised until a look-ahead limiter takes up
    to LIMIT_DB off its highest peaks (more would be heard as
    distortion). Peak LEVEL."""
    if not vals:
        raise ValueError("the recording is empty")
    mean = sum(vals) / len(vals)
    vals = [v - mean for v in vals]
    peak = max(abs(v) for v in vals) or 1.0
    floor = peak * 10 ** (-40 / 20.0)
    loud = [i for i, v in enumerate(vals) if abs(v) > floor]
    if not loud:
        raise ValueError("the recording is silent")
    keep = int(0.05 * RATE)
    vals = _compress([v / peak for v in vals[max(0, loud[0] - keep):loud[-1] + keep]])
    gain = LEVEL * 10 ** (LIMIT_DB / 20.0) / (max(abs(v) for v in vals) or 1.0)
    return _limit([v * gain for v in vals], LEVEL)


def _biquad(vals, b0, b1, b2, a1, a2):
    out, x1, x2, y1, y2 = [], 0.0, 0.0, 0.0, 0.0
    for x in vals:
        y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1, y2, y1 = x1, x, y1, y
        out.append(y)
    return out


def loudness(vals):
    """Loudness in LUFS after ITU-R BS.1770: K-weighting (a high shelf
    for the head, a high-pass), 400 ms blocks, gated at -70 LUFS and
    10 LU below the average, so pauses do not count."""
    # Stage 1: high shelf +4 dB above ~1.7 kHz.
    k = math.tan(math.pi * 1681.974450955533 / RATE)
    q, vh = 0.7071752369554196, 10 ** (3.999843853973347 / 20.0)
    vb = vh ** 0.4996667741545416
    a0 = 1 + k / q + k * k
    vals = _biquad(vals, (vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0,
                   (vh - vb * k / q + k * k) / a0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0)
    # Stage 2: high-pass at ~38 Hz.
    k = math.tan(math.pi * 38.13547087602444 / RATE)
    q = 0.5003270373238773
    a0 = 1 + k / q + k * k
    vals = _biquad(vals, 1.0, -2.0, 1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0)
    n, hop = int(0.4 * RATE), int(0.1 * RATE)
    blocks = [sum(v * v for v in vals[i:i + n]) / n for i in range(0, len(vals) - n + 1, hop)]
    lufs = [(-0.691 + 10 * math.log10(z)) if z > 0 else -200.0 for z in blocks]
    gated = [z for z, l in zip(blocks, lufs) if l > -70]
    if not gated:
        return -200.0
    rel = -0.691 + 10 * math.log10(sum(gated) / len(gated)) - 10
    gated = [z for z, l in zip(blocks, lufs) if l > max(-70, rel)]
    return -0.691 + 10 * math.log10(sum(gated) / len(gated))


def chime():
    """A two-tone gong (G5 then E5, "ding-dong") as floats, peak 1: the
    friendly attention signal before an announcement that is not an
    alarm, such as a test message."""
    out = [0.0] * int(1.9 * RATE)
    for start, freq in ((0.0, 783.99), (0.55, 659.25)):
        n0 = int(start * RATE)
        for i in range(int(1.35 * RATE)):
            t = i / RATE
            env = min(1.0, t / 0.004) * math.exp(-t / 0.45)
            # A struck bar: the fundamental, a soft octave and a faint
            # inharmonic partial that dies away first.
            v = (math.sin(2 * math.pi * freq * t)
                 + 0.35 * math.sin(2 * math.pi * 2 * freq * t) * math.exp(-t / 0.25)
                 + 0.12 * math.sin(2 * math.pi * 2.76 * freq * t) * math.exp(-t / 0.12))
            out[n0 + i] += env * v
    peak = max(abs(v) for v in out)
    return [v / peak for v in out]


def write_with_speech(path, speech, whoops=3, wave_name="square", whoop_db=WHOOP_DB,
                      with_chime=False):
    """Whoop cycles (or none), a gong (with_chime), the spoken message,
    a pause: one WAV or MP3 file. speech is a file path or RATE mono floats, or
    a list of those: the same message in several languages, one after
    the other, LANG_GAP_S apart. The whoop gets the loudness of the
    words (BS.1770) plus whoop_db, at most the whoop-only level; the
    gong the loudness of the words."""
    if isinstance(speech, (str, Path)) or (speech and not isinstance(speech[0], (str, Path, list))):
        speech = [speech]
    if not speech:
        raise ValueError("no recording given")
    words = []
    for one in speech:
        if words:
            words += [0.0] * int(round(LANG_GAP_S * RATE))
        words += level_speech(read_speech(one) if isinstance(one, (str, Path)) else one)
    target = loudness(words)
    parts = []
    if whoops > 0:
        sweep = _sweep(wave_name)
        gain = min(LEVEL, 10 ** ((target + whoop_db - loudness(sweep)) / 20.0))
        parts += ([v * gain for v in sweep] + [0.0] * int(round(PAUSE_S * RATE))) * whoops
    if with_chime:
        gong = chime()
        gain = min(LEVEL, 10 ** ((target - loudness(gong)) / 20.0))
        parts += [v * gain for v in gong]
    if parts:
        parts += [0.0] * int(round(SPEECH_GAP_S * RATE))
    parts += words + [0.0] * int(round(LOOP_GAP_S * RATE))
    return _write_frames(path, _pcm(parts))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out", nargs="?", default=str(DEFAULT_OUT))
    ap.add_argument("--wave", choices=WAVES, default="square",
                    help="square (electronic sounder, default), saw (siren horn) or sine (pure tone)")
    ap.add_argument("--cycles", type=int, default=8,
                    help="number of 4-second cycles in the file (default 8)")
    ap.add_argument("--speech", metavar="FILE", action="append",
                    help="recording of a spoken message to put after the whoops; "
                         "give it twice for a second language after the first")
    ap.add_argument("--whoops", type=int, default=3,
                    help="with --speech: whoop cycles before the message (default 3, 0 = none)")
    ap.add_argument("--chime", action="store_true",
                    help="with --speech: a gong before the message (for a test message: --whoops 0 --chime)")
    ap.add_argument("--whoop-db", type=float, default=WHOOP_DB,
                    help="with --speech: whoop louder (+) or quieter (-) than the words, "
                         "in LU (default %+.0f)" % WHOOP_DB)
    args = ap.parse_args()
    try:
        if args.speech:
            path, size = write_with_speech(args.out, args.speech, max(0, args.whoops),
                                           args.wave, args.whoop_db, args.chime)
        else:
            path, size = write(args.out, max(1, args.cycles), args.wave)
    except ValueError as exc:
        ap.exit(1, "error: %s\n" % exc)
    what = [args.wave] if not args.speech or args.whoops > 0 else []
    what += ["chime"] if args.speech and args.chime else []
    what += ["speech"] if args.speech else []
    print("{}: {} bytes, {}".format(path, size, " + ".join(what)))


if __name__ == "__main__":
    main()
