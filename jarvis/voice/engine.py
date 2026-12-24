"""Speech to text with whisper.cpp, as a program of its own: offline, on the processor only, and gone after each use.

Nothing stays loaded between recordings, so voice input costs no memory while it is not used and never competes with
the language model for the graphics card. Files live in ml/voice (see VOICE.md); without them `status` says so.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..install import EXE, SETUP, install_root
from ..winjob import tie

LANGUAGES = {"auto": "Detect automatically", "en": "English", "hi": "Hindi", "mr": "Marathi", "bn": "Bengali", "gu": "Gujarati", "ta": "Tamil",
             "te": "Telugu", "kn": "Kannada", "ml": "Malayalam", "pa": "Punjabi", "ur": "Urdu", "ar": "Arabic", "zh": "Chinese", "nl": "Dutch",
             "fr": "French", "de": "German", "id": "Indonesian", "it": "Italian", "ja": "Japanese", "ko": "Korean", "pl": "Polish",
             "pt": "Portuguese", "ru": "Russian", "es": "Spanish", "tr": "Turkish", "uk": "Ukrainian", "vi": "Vietnamese"}
#: The default first. base answers in two to four seconds; small understands accents and other languages better, at
#: about three times the time (VOICE.md, "Measured").
MODELS = {"ggml-base-q5_1.bin": "Fast (base)", "ggml-small-q5_1.bin": "High accuracy (small), slower"}
VAD = "ggml-silero-v6.2.0.bin"
_NOISE = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|\u266a[^\u266a]*\u266a?")    # [BLANK_AUDIO], (coughs), *music*


class EngineError(Exception):
    pass


class Cancelled(EngineError):
    pass


@dataclass
class Heard:
    text: str
    language: str = ""
    took: float = 0.0


def folder() -> Path:
    return install_root() / "ml" / "voice"


def program() -> Path | None:
    return next(iter(sorted((folder() / "runtime").rglob(f"whisper-cli{EXE}"))), None) if (folder() / "runtime").is_dir() else None


def models() -> list[dict[str, str]]:
    found = {p.name for p in (folder() / "models").glob("ggml-*.bin") if "silero" not in p.name} if (folder() / "models").is_dir() else set()
    return [{"id": n, "name": MODELS.get(n, n)} for n in (*(m for m in MODELS if m in found), *sorted(found - set(MODELS)))]


def status() -> dict[str, Any]:
    exe, have = program(), models()
    missing = [what for what, there in (("no speech program", exe), ("no speech model", have)) if not there]
    return {"ready": not missing, "models": have, "languages": LANGUAGES,
            "error": f"Speech recognition is not installed yet ({' and '.join(missing)}). Run {SETUP} in the Jarvis folder "
                     "(from source: python -m installer) and choose Voice input." if missing else ""}


class Transcription:
    """One recording turned into text. `cancel` works from another thread, also before `run`."""

    def __init__(self, wav: bytes, seconds: float, *, model: str = "", language: str = "auto", threads: int = 0):
        self.wav, self.seconds = wav, seconds
        self.model, self.threads = model, threads or max(2, min(4, (os.cpu_count() or 4) // 2))
        self.language = language if language in LANGUAGES else "auto"
        self._process: subprocess.Popen | None = None
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()
        if self._process and self._process.poll() is None:
            self._process.kill()

    def command(self, sound: str) -> list[str]:
        state = status()
        if not state["ready"]:
            raise EngineError(state["error"])
        names = [m["id"] for m in state["models"]]
        store = folder() / "models"
        cmd = [str(program()), "-m", str(store / (self.model if self.model in names else names[0])), "-f", sound, "-l", self.language,
               "-t", str(self.threads), "-nt", "-ng"]
        if (store / VAD).is_file():                        # skips silence, in which the model would otherwise invent words
            cmd += ["--vad", "-vm", str(store / VAD)]
        return cmd

    def run(self) -> Heard:
        # whisper-cli 1.9.6 reads sound from its input but then writes no text. So the sound goes through a file in a new
        # folder in the user's own temporary folder, deleted as soon as the program has ended.
        began = time.monotonic()
        # whisper-cli cannot open a path with letters outside ASCII ("C:\\Users\\José"). Then the file lies beside the models, and
        # _start names both relative to them.
        plain = f"{tempfile.gettempdir()}{folder()}".isascii()
        place = tempfile.mkdtemp(prefix="jarvis-voice-", dir=None if plain else folder())
        try:
            sound = os.path.join(place, "speech.wav")
            with open(sound, "wb") as fh:
                fh.write(self.wav)
            out, log = self._start(sound)
        finally:
            shutil.rmtree(place, ignore_errors=True)
        if self._cancelled.is_set():
            raise Cancelled("cancelled")
        return self._read(out, log, began)

    def _start(self, sound: str) -> tuple[bytes, bytes]:
        flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
        cmd, where = self.command(sound), None
        if not all(part.isascii() for part in cmd[1:]):
            where = str(folder() / "models")
            cmd = [cmd[0], *(os.path.relpath(part, where) if os.path.isabs(part) else part for part in cmd[1:])]
        if self._cancelled.is_set():
            raise Cancelled("cancelled")
        try:
            self._process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags, cwd=where)
        except OSError as exc:
            raise EngineError(f"The speech program could not be started: {exc}") from None
        tie(self._process)
        try:
            return self._process.communicate(timeout=60 + 10 * self.seconds)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.communicate()
            raise EngineError("Speech recognition took too long and was stopped.") from None
        except OSError as exc:
            return b"", str(exc).encode()

    def _read(self, out: bytes, log: bytes, began: float) -> Heard:
        notes = log.decode("utf-8", errors="replace")
        if self._process.returncode:
            last = next((x.strip() for x in reversed(notes.splitlines()) if x.strip()), "no message")
            raise EngineError(f"Speech recognition failed (code {self._process.returncode}): {last[:200]}")
        found = re.search(r"auto-detected language: (\w+)", notes)
        return Heard(clean(out.decode("utf-8", errors="replace")), self.language if self.language != "auto" else found[1] if found else "",
                     round(time.monotonic() - began, 2))


def clean(text: str) -> str:
    """The words only: no sound descriptions, no line breaks between the model's segments."""
    return " ".join(_NOISE.sub(" ", text).split())
