#!/usr/bin/env python3
"""Speak an evacuation message with offline text to speech (Piper or Chatterbox).

Writes the spoken message alone, as a 16-bit mono WAV; put it behind
the slow whoop with make_slow_whoop.py --speech:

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

    # Dutch, then English (an English voice, e.g. en_GB-cori-high from
    # .../piper-voices/tree/main/en/en_GB/cori/high):
    python3 scripts/make_spoken_message.py --voice en_GB-cori-high.onnx --lang en message-en.wav
    python3 scripts/make_slow_whoop.py sounds/slow-whoop-nen2575-spoken-nl-en.wav \
        --speech message.wav --speech message-en.wav

Chatterbox Multilingual (Resemble AI, MIT licence; pip install
chatterbox-tts, a few GB with PyTorch, runs on a CPU in a few minutes)
is an alternative: Dutch and English with the same voice, --voice then
optional (a short recording of the voice to imitate). The files in
sounds/ are Piper, which sounded better: Chatterbox can leave breath-like
noise with a click after a short sentence, and now and then swallows or
doubles a syllable. Listen to each sentence, and give one that came out
wrong another seed (--seed 1,3,1 is one seed per sentence; a run with
the same seeds gives the same result):

    python3 scripts/make_spoken_message.py --engine chatterbox --voice pim.wav message.wav
    python3 scripts/make_spoken_message.py --engine chatterbox --voice pim.wav --lang en message-en.wav

The sentences are spoken one by one, with a pause between them: an alarm message has to be understood in a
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
# The same in English, for a second language after the Dutch.
MESSAGES_EN = {
    "alarm": ("Attention please. There is an emergency in the building. "
              "Leave the building immediately by the nearest emergency exit. "
              "Do not use the lifts. Follow the instructions of the emergency response team."),
    "drill": ("Attention please. This is a drill. "
              "Leave the building by the nearest emergency exit. "
              "Do not use the lifts. Follow the instructions of the emergency response team."),
    "test": ("Attention please. This is a test of the evacuation alarm. "
             "There is no emergency. No action is required."),
}
MESSAGES = {"nl": MESSAGES_NL, "en": MESSAGES_EN}
TEXT_NL = MESSAGES_NL["alarm"]
RATE = 22050
PAUSE_S = 0.45        # between sentences
LENGTH_SCALE = 1.12   # > 1 speaks slower (Piper)
# How Chatterbox should say what it reads wrongly as written.
SAY_CHATTERBOX = {"BHV": "B.H.V."}


def sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def speak(voice_path, text, length_scale=LENGTH_SCALE, pause_s=PAUSE_S):
    """16-bit samples of the message at RATE, spoken by Piper."""
    try:
        from piper_tts import PiperVoice, SynthesisConfig   # pip install piper-tts
    except ImportError:
        from piper import PiperVoice, SynthesisConfig       # before piper-tts 1.4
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


def seeds_for(seed, count):
    """One seed per sentence from "1" or "1,4,1": the last one repeats."""
    seeds = [int(x) for x in str(seed).split(",") if x.strip()] or [1]
    return (seeds + [seeds[-1]] * count)[:count]


def speak_chatterbox(text, lang="nl", voice_path=None, seed=1, pause_s=PAUSE_S):
    """(16-bit samples, rate) of the message, spoken by Chatterbox
    Multilingual; voice_path is a recording of the voice to imitate,
    seed one number or one per sentence ("1,4,1,1,2")."""
    import torch                                        # pip install chatterbox-tts
    from chatterbox.mtl_tts import ChatterboxMultilingualTTS
    model = ChatterboxMultilingualTTS.from_pretrained(device="cpu")
    if voice_path:
        model.prepare_conditionals(voice_path)
    rate = int(model.sr)
    out = []
    parts = sentences(text)
    for i, (sentence, sentence_seed) in enumerate(zip(parts, seeds_for(seed, len(parts)))):
        for word, spoken in SAY_CHATTERBOX.items():
            sentence = re.sub(r"\b%s\b" % re.escape(word), spoken, sentence)
        torch.manual_seed(sentence_seed)
        wav = model.generate(sentence, language_id=lang)
        vals = [float(v) for v in wav.reshape(-1).tolist()]
        said = _trim([int(max(-1.0, min(1.0, v)) * 32767) for v in vals], rate=rate)
        if i and said:
            out.extend([0] * int(pause_s * rate))
        out.extend(said)
    return out, rate


def _trim(samples, keep_s=0.03, rate=RATE):
    """Cut the voice's own silence before and after a sentence, so every
    pause between sentences is pause_s, whatever the voice adds."""
    if not samples:
        return samples
    floor = max(abs(v) for v in samples) * 0.01      # -40 dB
    loud = [i for i, v in enumerate(samples) if abs(v) > floor]
    if not loud:
        return []
    keep = int(keep_s * rate)
    return samples[max(0, loud[0] - keep):loud[-1] + keep]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out")
    ap.add_argument("--engine", choices=("piper", "chatterbox"), default="piper")
    ap.add_argument("--voice", help="Piper: the voice (.onnx, with its .onnx.json next to it); "
                                    "Chatterbox: a recording of the voice to imitate (optional)")
    ap.add_argument("--seed", default="1",
                    help="Chatterbox: the same seed gives the same result; one per sentence as 1,4,1 "
                         "to redo only the sentence that came out wrong")
    ap.add_argument("--message", choices=sorted(MESSAGES_NL), default="alarm",
                    help="which built-in message: alarm (default), drill or test")
    ap.add_argument("--lang", choices=sorted(MESSAGES), default="nl",
                    help="language of the built-in message: nl (default) or en")
    ap.add_argument("--text", help="your own text instead of a built-in message")
    ap.add_argument("--length-scale", type=float, default=LENGTH_SCALE,
                    help="speaking speed: > 1 slower, < 1 faster (default %.2f)" % LENGTH_SCALE)
    args = ap.parse_args()
    text = args.text or MESSAGES[args.lang][args.message]
    if args.engine == "chatterbox":
        samples, rate = speak_chatterbox(text, args.lang, args.voice, args.seed)
    else:
        if not args.voice:
            ap.error("--voice is needed for Piper")
        samples, rate = speak(args.voice, text, args.length_scale), RATE
    with wave.open(args.out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<%dh" % len(samples), *samples))
    print("{}: {:.1f} s".format(args.out, len(samples) / float(rate)))


if __name__ == "__main__":
    main()
