#!/usr/bin/env python3
"""Speak an evacuation message with a Piper voice (offline text to speech).

Writes the spoken message alone, as a 16-bit mono WAV at 22.05 kHz; put
it behind the slow whoop with make_slow_whoop.py --speech:

    pip install piper-tts
    # voice: nl_NL-pim-medium.onnx + .onnx.json from
    # https://huggingface.co/rhasspy/piper-voices/tree/main/nl/nl_NL/pim/medium
    python3 scripts/make_spoken_message.py --voice nl_NL-pim-medium.onnx message.wav
    python3 scripts/make_slow_whoop.py sounds/slow-whoop-nen2575-spoken-nl.wav --speech message.wav

    # Evacuation drill and test message:
    python3 scripts/make_spoken_message.py --voice nl_NL-pim-medium.onnx --message drill drill.wav
    python3 scripts/make_slow_whoop.py sounds/slow-whoop-nen2575-drill-nl.wav --speech drill.wav
    python3 scripts/make_spoken_message.py --voice nl_NL-pim-medium.onnx --message test test.wav
    python3 scripts/make_slow_whoop.py sounds/test-message-nl.wav --speech test.wav --whoops 0 --chime

The sentences are spoken one by one, a little slower than normal, with
a pause between them: an alarm message has to be understood in a
hall, a stairwell or a corridor full of people. Adapt the text to the
building (assembly point, "follow the teachers"), keep it short.
Have the text checked against your evacuation plan and NEN 2575.
"""

import argparse
import re
import struct
import wave

# Common Dutch wording; NEN 2575 prescribes no fixed text. Agree the
# final text with the evacuation plan (BHV, installer).
MESSAGES_NL = {
    "alarm": ("Attentie, attentie. Er is een noodsituatie in het gebouw. "
              "Verlaat het gebouw onmiddellijk via de dichtstbijzijnde nooduitgang. "
              "Gebruik geen lift. Volg de aanwijzingen van de BHV op."),
    "drill": ("Attentie, attentie. Dit is een oefening. "
              "Verlaat het gebouw via de dichtstbijzijnde nooduitgang. "
              "Gebruik geen lift. Volg de aanwijzingen van de BHV op."),
    "test": ("Attentie. Dit is een test van het ontruimingsalarm. "
             "Er is geen noodsituatie. U hoeft niets te doen."),
}
TEXT_NL = MESSAGES_NL["alarm"]
RATE = 22050
PAUSE_S = 0.45        # between sentences
LENGTH_SCALE = 1.12   # > 1 speaks slower


def sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def speak(voice_path, text, length_scale=LENGTH_SCALE, pause_s=PAUSE_S):
    """16-bit samples of the message at RATE."""
    from piper import PiperVoice, SynthesisConfig   # pip install piper-tts
    voice = PiperVoice.load(voice_path)
    rate = voice.config.sample_rate
    if rate != RATE:
        raise ValueError("use a voice at %d Hz (this one is %d Hz)" % (RATE, rate))
    cfg = SynthesisConfig(length_scale=length_scale, normalize_audio=True)
    out = []
    for i, sentence in enumerate(sentences(text)):
        said = []
        for chunk in voice.synthesize(sentence, syn_config=cfg):
            data = chunk.audio_int16_bytes
            said.extend(struct.unpack("<%dh" % (len(data) // 2), data))
        said = _trim(said)
        if i and said:
            out.extend([0] * int(pause_s * RATE))
        out.extend(said)
    return out


def _trim(samples, keep_s=0.03):
    """Cut the voice's own silence before and after a sentence, so every
    pause between sentences is pause_s, whatever the voice adds."""
    if not samples:
        return samples
    floor = max(abs(v) for v in samples) * 0.01      # -40 dB
    loud = [i for i, v in enumerate(samples) if abs(v) > floor]
    if not loud:
        return []
    keep = int(keep_s * RATE)
    return samples[max(0, loud[0] - keep):loud[-1] + keep]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out")
    ap.add_argument("--voice", required=True, help="Piper voice (.onnx, with its .onnx.json next to it)")
    ap.add_argument("--message", choices=sorted(MESSAGES_NL), default="alarm",
                    help="which built-in Dutch message: alarm (default), drill or test")
    ap.add_argument("--text", help="your own text instead of a built-in message")
    ap.add_argument("--length-scale", type=float, default=LENGTH_SCALE,
                    help="speaking speed: > 1 slower, < 1 faster (default %.2f)" % LENGTH_SCALE)
    args = ap.parse_args()
    samples = speak(args.voice, args.text or MESSAGES_NL[args.message], args.length_scale)
    with wave.open(args.out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(struct.pack("<%dh" % len(samples), *samples))
    print("{}: {:.1f} s".format(args.out, len(samples) / float(RATE)))


if __name__ == "__main__":
    main()
