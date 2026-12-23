"""Voice input for the window: idle, recording, transcribing. One recording at a time, held only in memory.

Speech recognition knows nothing of the language model: this returns text, and what happens with it is decided in the
window. Speaking (text to speech) can be added beside `Transcription` without touching this flow.
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable

from . import engine, recorder
from .recorder import MicError

ABANDONED = 75                           # seconds without a sign from the window, after which the microphone is closed
QUIET = 0.004                            # loudest sample below this: the microphone delivered nothing to speak of
SHORTEST = 0.3


class Voice:
    def __init__(self, setting: Callable[[str], Any], *, open_recorder: Callable[..., Any] = recorder.Recorder,
                 transcription: Callable[..., Any] = engine.Transcription, abandoned: float = ABANDONED):
        self.setting, self.open_recorder, self.transcription, self.abandoned = setting, open_recorder, transcription, abandoned
        self._lock = threading.RLock()
        self._id, self._state = "", "idle"
        self._rec: Any = None
        self._job: Any = None
        self._seen = 0.0

    def about(self) -> dict[str, Any]:
        """Microphones, engine and settings. Asks Windows, so it is for the settings window, not for every tick."""
        return {"ok": True, "enabled": bool(self.setting("voice_enabled")), "state": self._state, "microphone": recorder.check(),
                "engine": engine.status(), "settings": {k: self.setting(f"voice_{k}") for k in ("language", "model", "device", "max_seconds")}}

    def tick(self, rec_id: str) -> dict[str, Any]:
        """State and loudness, asked for several times a second while the window shows a recording."""
        with self._lock:
            if rec_id != self._id:
                return {"ok": True, "state": "idle"}
            self._seen = time.monotonic()
            r = self._rec
            return {"ok": True, "state": self._state, **({"seconds": round(r.seconds, 1), "level": round(r.level, 3), "peak": round(r.peak, 3),
                                                          "full": r.full, "error": r.error} if r else {})}

    def start(self) -> dict[str, Any]:
        if not self.setting("voice_enabled"):
            return {"ok": False, "kind": "off", "error": "Voice input is switched off in the settings."}
        ready = engine.status()
        if not ready["ready"]:
            return {"ok": False, "kind": "engine", "error": ready["error"]}
        with self._lock:
            if self._state != "idle":
                return {"ok": False, "kind": "busy", "error": "A recording is already running."}
            limit = max(5, min(1800, float(self.setting("voice_max_seconds") or 300)))
            rec = self.open_recorder(str(self.setting("voice_device") or ""), limit)
            try:
                rec.start()
            except MicError as exc:
                return {"ok": False, "kind": exc.kind, "error": str(exc)}
            self._id, self._state, self._rec, self._seen = uuid.uuid4().hex[:12], "recording", rec, time.monotonic()
            threading.Thread(target=self._watch, args=(self._id,), name="jarvis-mic-watch", daemon=True).start()
            return {"ok": True, "id": self._id, "max_seconds": limit}

    def stop(self, rec_id: str) -> dict[str, Any]:
        """End the recording and return what was said. Takes as long as the recognition does."""
        with self._lock:
            if rec_id != self._id or self._state != "recording":
                return {"ok": False, "kind": "gone", "error": "There is no recording to finish."}
            rec, self._state = self._rec, "transcribing"
        try:
            pcm = rec.stop()
            seconds = len(pcm) / 2 / recorder.RATE
            if rec.error and seconds < 1:
                return {"ok": False, "kind": "failed", "error": rec.error}
            if seconds < SHORTEST:
                return {"ok": False, "kind": "short", "error": "The recording was too short."}
            if rec.peak < QUIET:
                return {"ok": False, "kind": "silent", "error": "The microphone recorded only silence. Is it muted, or is another one the right one? "
                                                                "Choose it in the voice settings."}
            with self._lock:
                if rec_id != self._id:
                    return {"ok": False, "kind": "cancelled", "error": ""}
                self._job = self.transcription(recorder.wav(pcm), seconds, model=str(self.setting("voice_model") or ""),
                                               language=str(self.setting("voice_language") or "auto"), threads=int(self.setting("voice_threads") or 0))
            heard = self._job.run()
            if not heard.text:
                return {"ok": False, "kind": "nothing", "error": "No speech was recognised."}
            return {"ok": True, "text": heard.text, "language": heard.language, "seconds": round(seconds, 1), "took": heard.took,
                    "warning": rec.error}
        except engine.Cancelled:
            return {"ok": False, "kind": "cancelled", "error": ""}
        except engine.EngineError as exc:
            return {"ok": False, "kind": "engine", "error": str(exc)}
        finally:
            self._reset(rec_id)

    def cancel(self, rec_id: str) -> dict[str, Any]:
        """Throw the recording away, or stop the recognition. Nothing of it is kept."""
        with self._lock:
            if rec_id != self._id or self._state == "idle":
                return {"ok": True}
            rec, job, recording = self._rec, self._job, self._state == "recording"
            if recording:
                self._reset(rec_id)
            else:
                self._id = ""                              # `stop` is still running; it cleans up and reports "cancelled"
        if job:
            job.cancel()
        if recording:
            rec.cancel()
        return {"ok": True}

    def shutdown(self) -> None:
        self.cancel(self._id)

    def _reset(self, rec_id: str) -> None:
        with self._lock:
            self._id, self._state, self._rec, self._job = "", "idle", None, None

    def _watch(self, rec_id: str) -> None:
        """A window that was closed or crashed must not leave the microphone open."""
        while True:
            time.sleep(min(1.0, self.abandoned / 4))
            with self._lock:
                if rec_id != self._id or self._state != "recording":
                    return
                lost = time.monotonic() - self._seen > self.abandoned
            if lost:
                self.cancel(rec_id)
                return
