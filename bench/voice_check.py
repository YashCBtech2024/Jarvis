"""Measure the installed speech recognition: python bench/voice_check.py [folder for samples and results]

Windows' own voices read known sentences, whisper.cpp turns them into text, and the words are compared. It reports the
word error rate, the time and the memory for each model, and whether the program opens a network connection. Computer
voices are clearer than people, so a person in a room will get somewhat worse results than these.
"""
from __future__ import annotations

import ctypes
import json
import re
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jarvis.imagegen.backend import gpu_used_mib, process_ram_mib  # noqa: E402
from jarvis.voice import engine  # noqa: E402
from jarvis.voice.recorder import wav  # noqa: E402

SENTENCES = ["Add a unit test for the login function.", "Why does the server return an error when the file is missing?",
             "Rename the variable total to sum and run the tests again.", "Calculate the bending stress of a steel beam that is two metres long.",
             "Please explain how this function works, step by step.",
             "Open the project map, find the files that changed today, and tell me which tests cover them. Then fix the first failing test."]
VOICES = ["Microsoft Zira Desktop", "Microsoft Hazel Desktop"]


def speak(folder: Path) -> list[tuple[Path, str]]:
    out, script = [], ["Add-Type -AssemblyName System.Speech", "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, 'Sixteen', 'Mono')"]
    for v, voice in enumerate(VOICES):
        for i, text in enumerate(SENTENCES):
            path = folder / f"{v}-{i}.wav"
            out.append((path, text))
            script.append(f"$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; $s.SelectVoice('{voice}'); "
                          f"$s.SetOutputToWaveFile('{path}', $f); $s.Speak('{text}'); $s.Dispose()")
    if not all(p.is_file() for p, _ in out):
        subprocess.run(["powershell", "-NoProfile", "-Command", "; ".join(script)], check=True, timeout=120)
    return out


NUMBERS = {"2": "two", "meters": "metres", "meter": "metre"}


def words(text: str) -> list[str]:
    return [NUMBERS.get(w, w) for w in re.findall(r"[\w']+", text.lower())]


def errors(said: list[str], heard: list[str]) -> int:
    row = list(range(len(heard) + 1))
    for i, a in enumerate(said, 1):
        last, row[0] = row[0], i
        for j, b in enumerate(heard, 1):
            last, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, last + (a != b))
    return row[-1]


def connections(pid: int) -> int:
    """TCP connections of a process, from Windows' own table."""
    size, api = ctypes.c_uint32(), ctypes.WinDLL("iphlpapi")
    api.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 5, 0)
    buf = ctypes.create_string_buffer(size.value + 4096)
    size.value = len(buf)
    if api.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 5, 0):
        return -1
    table = (ctypes.c_uint32 * (len(buf) // 4)).from_buffer(buf)
    return sum(table[1 + i * 6 + 5] == pid for i in range(table[0]))


def run(job: engine.Transcription, seen: dict) -> engine.Heard:
    done = threading.Event()

    def watch():
        while not done.wait(0.05):
            p = job._process
            if p and p.poll() is None:
                seen["ram"] = max(seen["ram"], process_ram_mib(p.pid) or 0)
                seen["net"] = max(seen["net"], connections(p.pid))
    t = threading.Thread(target=watch)
    t.start()
    try:
        return job.run()
    finally:
        done.set()
        t.join()


def main() -> int:
    folder = Path(sys.argv[1] if len(sys.argv) > 1 else ".pytest-tmp/voice-check").resolve()
    folder.mkdir(parents=True, exist_ok=True)
    state = engine.status()
    if not state["ready"]:
        print(state["error"])
        return 1
    samples, report = speak(folder), {}
    before = gpu_used_mib()
    for model in state["models"]:
        for language in ("auto", "en"):
            wrong = total = 0
            seconds, took, seen, rows = 0.0, 0.0, {"ram": 0, "net": 0}, []
            for path, text in samples:
                with wave.open(str(path)) as w:
                    length, pcm = w.getnframes() / w.getframerate(), w.readframes(w.getnframes())
                heard = run(engine.Transcription(wav(pcm), length, model=model["id"], language=language), seen)
                n = errors(words(text), words(heard.text))
                wrong, total, seconds, took = wrong + n, total + len(words(text)), seconds + length, took + heard.took
                rows.append({"file": path.name, "said": text, "heard": heard.text, "language": heard.language, "wrong": n, "took": heard.took})
            report[f"{model['id']} {language}"] = {"word_error_rate": round(wrong / total, 4), "words": total, "sound_s": round(seconds, 1), "took_s": round(took, 1),
                                                   "peak_ram_mib": seen["ram"], "tcp_connections": seen["net"], "rows": rows}
            print(f"{model['id']:24} {language:5} errors {wrong}/{total} words, {took / len(samples):.1f} s each for {seconds / len(samples):.1f} s of speech, "
                  f"{seen['ram']} MiB RAM, {seen['net']} connections", flush=True)
            for r in rows:
                if r["wrong"]:
                    print(f"    said  {r['said']}\n    heard {r['heard']}")
    quiet = engine.Transcription(wav(b"\0\0" * 48000), 3.0).run()
    report["silence"] = quiet.text
    report["gpu_mib"] = [before, gpu_used_mib()]
    print(f"three seconds of silence gives {quiet.text!r}; graphics memory {before} -> {report['gpu_mib'][1]} MiB")
    (folder / "result.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
