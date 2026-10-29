"""Why won't it wake? Say "Oziel" a few times and see each stage's numbers.

    python -m oziel.wakecheck

Listens for 30 seconds (Oziel itself should be closed — it holds the mic
while asleep). For everything you say it prints how loud it was, how well
the word matched your takes and how much it sounded like you, against the
bars wake.py uses. Nothing is recorded to disk or sent anywhere.
"""
import time

import numpy as np
import sounddevice as sd

from oziel import voiceprint, wake

SECONDS = 30


def main():
    if not wake.enrolled():
        print("No wake word learned yet — say 'relearn my name' to Oziel first.")
        return
    vp = voiceprint.Voiceprint.load()
    det = wake.Detector(np.load(wake.TEMPLATES), threshold=9.0)  # never fires
    word_bar = wake.WORD_THRESHOLD
    print(f"Say 'Oziel' a few times, pausing between. Listening {SECONDS}s…")
    print(f"bars: loud {wake.SPEECH_RMS:.0f}, word {word_bar} "
          f"(or {wake.THRESHOLD} alone), voice {wake.VOICE_THRESHOLD}"
          + ("" if vp else "  [no voiceprint]"))
    burst, peak, quiet = [], 0.0, 0
    end = time.monotonic() + SECONDS
    with sd.RawInputStream(samplerate=wake.RATE, channels=1, dtype="int16",
                           blocksize=wake.HOP) as mic:
        while time.monotonic() < end:
            data, _ = mic.read(wake.HOP)
            pcm = np.frombuffer(bytes(data), np.int16)
            level = wake._rms(pcm)
            before = det.burst_best
            det.feed(pcm)
            if level > wake.SPEECH_RMS * 0.3:
                burst.append(pcm)
                peak, quiet = max(peak, level), 0
            elif burst:
                burst.append(pcm)
                quiet += 1
            if burst and quiet >= 8:        # ~0.6 s of quiet: that was one utterance
                word = max(before, det.burst_best)
                audio = np.concatenate(burst)[-int(1.6 * wake.RATE):]
                v = vp.score(audio) if vp else None
                if peak < wake.SPEECH_RMS:
                    verdict = "too quiet — the detector ignores this; move closer or raise mic level"
                elif word < word_bar:
                    verdict = "word didn't match your takes"
                else:
                    verdict = "would wake" if wake.accept(word, v) else "word ok, voice didn't match"
                print(f"  loud {peak:5.0f}  word {word:.3f}  voice "
                      f"{'-' if v is None else f'{v:.2f}'}  -> {verdict}")
                burst, peak, quiet = [], 0.0, 0
    print("Done. Paste these lines to Claude if it still won't wake.")


if __name__ == "__main__":
    main()
