"""Voice input: the recording flow, its failures, and the speech program, with a stand-in microphone and engine.

The real microphone and the real recognition are measured by bench/voice_check.py, not here.
"""
import json
import os
import sys
import threading
import time
import wave

import pytest

from jarvis.install import EXE
from jarvis.voice import engine, recorder
from jarvis.voice.recorder import MicError, wav
from jarvis.voice.service import Voice

SETTINGS = {"voice_enabled": True, "voice_language": "auto", "voice_model": "", "voice_device": "", "voice_max_seconds": 300, "voice_threads": 0}
SECOND = b"\x10\x20" * recorder.RATE


class Mic:
    made = []

    def __init__(self, device, limit):
        self.device, self.limit, self.level, self.peak, self.seconds, self.full, self.error = device, limit, 0.4, 0.5, 2.0, False, ""
        self.fault, self.pcm, self.open = None, SECOND * 2, False
        Mic.made.append(self)

    def start(self):
        if Mic.fail:
            raise MicError(Mic.fail)
        self.open = True

    def stop(self):
        self.open = False
        return self.pcm

    def cancel(self):
        self.open, self.pcm = False, b""


class Words:
    """Recognition that can be held up, to test what happens meanwhile."""
    gate, text, fail = None, "add a unit test", None

    def __init__(self, sound, seconds, **options):
        Words.last, self.stopped = {"sound": sound, "seconds": seconds, **options}, threading.Event()

    def cancel(self):
        self.stopped.set()

    def run(self):
        if Words.gate and self.stopped.wait(5):
            raise engine.Cancelled("cancelled")
        if Words.fail:
            raise engine.EngineError(Words.fail)
        return engine.Heard(Words.text, "en", 0.1)


@pytest.fixture
def voice(monkeypatch):
    Mic.made, Mic.fail, Words.gate, Words.fail, Words.text = [], None, None, None, "add a unit test"
    monkeypatch.setattr(engine, "status", lambda: {"ready": True, "models": [], "languages": {}, "error": ""})
    v = Voice(lambda k: SETTINGS[k], open_recorder=Mic, transcription=Words, abandoned=0.4)
    yield v
    v.shutdown()


def test_record_then_text(voice):
    r = voice.start()
    assert r["ok"] and Mic.made[0].open
    assert voice.tick(r["id"]) == {"ok": True, "state": "recording", "seconds": 2.0, "level": 0.4, "peak": 0.5, "full": False, "error": ""}
    assert voice.start()["kind"] == "busy"
    out = voice.stop(r["id"])
    assert (out["ok"], out["text"], out["language"], out["seconds"]) == (True, "add a unit test", "en", 2.0)
    assert Words.last["sound"][:4] == b"RIFF" and Words.last["language"] == "auto" and not Mic.made[0].open
    assert voice.tick(r["id"])["state"] == "idle" and voice.stop(r["id"])["kind"] == "gone"


def test_cancel_while_recording_and_while_recognising(voice):
    r = voice.start()
    assert voice.cancel(r["id"])["ok"] and not Mic.made[0].open and Mic.made[0].pcm == b""
    Words.gate = True
    r, got = voice.start(), []
    t = threading.Thread(target=lambda: got.append(voice.stop(r["id"])))
    t.start()
    end = time.time() + 3
    while voice._job is None and time.time() < end:
        time.sleep(0.01)
    assert voice.tick(r["id"])["state"] == "transcribing"
    voice.cancel(r["id"])
    t.join(3)
    assert got[0]["kind"] == "cancelled"
    Words.gate = None
    assert voice.start()["ok"]


@pytest.mark.parametrize("kind", ["no_device", "denied", "in_use", "failed"])
def test_microphone_problems_are_explained(voice, kind):
    Mic.fail = kind
    r = voice.start()
    assert not r["ok"] and r["kind"] == kind and len(r["error"]) > 20
    Mic.fail = None
    assert voice.start()["ok"]


def test_silence_too_short_and_nothing_said(voice):
    r = voice.start()
    Mic.made[-1].peak = 0.0002
    assert voice.stop(r["id"])["kind"] == "silent"
    r = voice.start()
    Mic.made[-1].pcm = b"\0\0" * 100
    assert voice.stop(r["id"])["kind"] == "short"
    Words.text = ""
    assert voice.stop(voice.start()["id"])["kind"] == "nothing"
    Words.fail = "broken"
    assert voice.stop(voice.start()["id"]) == {"ok": False, "kind": "engine", "error": "broken"}


def test_a_microphone_unplugged_in_the_middle_keeps_what_was_said(voice):
    r = voice.start()
    Mic.made[-1].error = "it was disconnected while recording"
    out = voice.stop(r["id"])
    assert out["ok"] and "disconnected" in out["warning"]


def test_a_window_that_vanished_does_not_leave_the_microphone_open(voice):
    r = voice.start()
    for _ in range(6):
        time.sleep(0.1)
        voice.tick(r["id"])
    assert Mic.made[0].open
    time.sleep(0.8)
    assert not Mic.made[0].open and voice.start()["ok"]


def test_missing_engine_and_switched_off(voice, monkeypatch, tmp_path):
    monkeypatch.undo()
    monkeypatch.setattr(engine, "folder", lambda: tmp_path)
    r = voice.start()
    assert r["kind"] == "engine" and "not installed" in r["error"] and Mic.made == []
    monkeypatch.setitem(SETTINGS, "voice_enabled", False)
    assert voice.start()["kind"] == "off"


# -- the speech program ------------------------------------------------------------------------------


@pytest.fixture
def program(monkeypatch, tmp_path):
    """A stand-in for whisper-cli: it reads the sound from the file it is given, as the real one does."""
    script = tmp_path / "fake.py"
    (tmp_path / "models").mkdir()
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / f"whisper-cli{EXE}").write_bytes(b"")
    for name in ("ggml-base-q5_1.bin", "ggml-small-q5_1.bin", "ggml-silero-v6.2.0.bin"):
        (tmp_path / "models" / name).write_bytes(b"")
    monkeypatch.setattr(engine, "folder", lambda: tmp_path)
    real = engine.Transcription.command

    def command(self, sound):
        self.asked = real(self, sound)
        return [sys.executable, str(script), sound]

    monkeypatch.setattr(engine.Transcription, "command", command)
    return lambda code: script.write_text("import sys,time\nsound=open(sys.argv[1],'rb').read()\nsys.stdout.reconfigure(encoding='utf-8')\n" + code, encoding="utf-8")


def test_program_gets_the_sound_and_its_words_are_cleaned(program):
    program("print(' [BLANK_AUDIO]\\n Use the \\u0928\\u092e\\u0938\\u094d\\u0924\\u0947 string\\n (coughs) twice.', len(sound))\nprint('whisper: auto-detected language: hi (p = 0.9)', file=sys.stderr)")
    t = engine.Transcription(b"x" * 100, 1.0)
    heard = t.run()
    assert heard.text == "Use the \u0928\u092e\u0938\u094d\u0924\u0947 string twice. 100" and heard.language == "hi"
    assert "-ng" in t.asked and t.asked[t.asked.index("-l") + 1] == "auto" and t.asked[t.asked.index("-m") + 1].endswith("ggml-base-q5_1.bin")
    assert t.asked[t.asked.index("-vm") + 1].endswith("silero-v6.2.0.bin")
    chosen = engine.Transcription(b"x", 1.0, model="ggml-small-q5_1.bin", language="de")
    assert chosen.run().language == "de" and chosen.asked[chosen.asked.index("-m") + 1].endswith("ggml-small-q5_1.bin")
    assert [m["id"] for m in engine.models()] == ["ggml-base-q5_1.bin", "ggml-small-q5_1.bin"]          # the fast one is the default
    assert engine.Transcription(b"x", 1.0, language="; rm").language == "auto"
    sound = t.asked[t.asked.index("-f") + 1]
    assert sound.endswith(".wav") and not os.path.exists(sound) and not os.path.exists(os.path.dirname(sound))   # gone afterwards


def test_program_failure_and_cancel(program):
    program("print('error: failed to load model', file=sys.stderr)\nsys.exit(3)")
    with pytest.raises(engine.EngineError, match="failed to load model"):
        engine.Transcription(b"x", 1.0).run()
    program("time.sleep(30)")
    t = engine.Transcription(b"x", 1.0)
    threading.Timer(0.5, t.cancel).start()
    began = time.time()
    with pytest.raises(engine.Cancelled):
        t.run()
    assert time.time() - began < 5


def test_a_folder_with_other_letters_is_named_in_a_way_the_program_can_open(monkeypatch, tmp_path):
    """whisper-cli crashes on a path such as C:\\Users\\José\\..."""
    home = tmp_path / "José" / "ml" / "voice"
    for name in (f"runtime/whisper-cli{EXE}", "models/ggml-base-q5_1.bin", "models/ggml-silero-v6.2.0.bin"):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_bytes(b"x")
    monkeypatch.setattr(engine, "folder", lambda: home)
    seen = {}

    class Program:
        returncode = 0

        def __init__(self, cmd, cwd=None, **_):
            seen.update(cmd=cmd, there=all((cwd and os.path.isfile(os.path.join(cwd, cmd[cmd.index(o) + 1]))) for o in ("-m", "-f", "-vm")))

        def communicate(self, timeout=None):
            return b"hello", b""
    monkeypatch.setattr(engine.subprocess, "Popen", Program)
    monkeypatch.setattr(engine, "tie", lambda p: None)
    assert engine.Transcription(b"RIFF", 1.0).run().text == "hello"
    assert seen["there"] and all(part.isascii() for part in seen["cmd"][1:])
    assert not list(home.glob("jarvis-voice-*"))                    # the recording is gone


def test_wav_is_what_speech_recognition_expects(tmp_path):
    import io
    with wave.open(io.BytesIO(wav(SECOND))) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == (1, 2, 16000, 16000)


def test_device_check_never_raises():
    got = recorder.check()
    assert isinstance(got["ok"], bool) and isinstance(got["devices"], list) and (got["ok"] or got["error"])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows microphone")
def test_an_unknown_microphone_is_refused_by_name():
    if not recorder.check()["ok"]:
        pytest.skip("no usable microphone here")
    with pytest.raises(MicError) as e:
        recorder.Recorder("No such microphone").start()
    assert e.value.kind == "no_device" and "No such microphone" in str(e.value)
    json.dumps(recorder.check())
