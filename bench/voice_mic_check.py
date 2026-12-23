"""Speech through the real microphone: python bench/voice_mic_check.py [--read] ["microphone name"]

Windows reads known sentences aloud through the speakers while Jarvis's own recorder listens, or with --read a person
reads them; then each installed model turns the same recording into text. Nothing is saved. The room, the speakers and the microphone are all in the path, so
this is closer to real use than voice_check.py, but a computer voice is still not a person. Takes about a minute.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from voice_check import errors, words  # noqa: E402

from jarvis.voice import engine, recorder  # noqa: E402

SENTENCES = ["Add a unit test for the login function.", "Why does the server return an error when the file is missing?",
             "Calculate the bending stress of a steel beam that is two metres long."]


def say(text: str) -> None:
    subprocess.run(["powershell", "-NoProfile", "-Command", "Add-Type -AssemblyName System.Speech; "
                    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; $s.SelectVoice('Microsoft Zira Desktop'); "
                    f"$s.Speak('{text}'); $s.Dispose()"], check=True, timeout=60)


def main() -> int:
    person = "--read" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--read"]
    device = args[0] if args else ""
    if not engine.status()["ready"]:
        print(engine.status()["error"])
        return 1
    print(f"microphone: {device or 'Windows default'}; devices: {recorder.check()['devices']}")
    total = {m["id"]: [0, 0, 0.0] for m in engine.models()}
    takes = []
    for i, text in enumerate(SENTENCES, 1):
        rec = recorder.Recorder(device, max_seconds=30)
        if person:
            input(f"\nSentence {i} of {len(SENTENCES)}. Press Enter, then read it at a normal pace:")
            rec.start()
            print(f"\n    >>> {text}\n\nRecording 10 seconds ...", flush=True)
            time.sleep(10)
            print("done.", flush=True)
        else:
            rec.start()
            time.sleep(0.4)
            say(text)
            time.sleep(0.6)
        seconds, peak = rec.seconds, rec.peak
        takes.append((text, rec.stop(), seconds, peak))
    if person:
        print("\nThank you. Turning the three recordings into text with each model ...", flush=True)
    for text, pcm, seconds, peak in takes:
        print(f"\nsaid    {text}  ({seconds:.1f} s recorded, loudest {peak:.3f})")
        for m in engine.models():
            heard = engine.Transcription(recorder.wav(pcm), seconds, model=m["id"], language="en").run()
            n = errors(words(text), words(heard.text))
            total[m["id"]][0] += n
            total[m["id"]][1] += len(words(text))
            total[m["id"]][2] += heard.took
            print(f"{m['name']:30} {heard.took:5.1f} s  {n} wrong  {heard.text}")
    print()
    for mid, (wrong, count, took) in total.items():
        print(f"{mid:24} {wrong}/{count} words wrong, {took / len(SENTENCES):.1f} s per sentence")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
