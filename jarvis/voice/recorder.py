"""The microphone, through Windows' own wave-in functions (winmm, by ctypes). No package, no browser permission prompt.
On Linux through the recording program of the sound system: parec (PulseAudio, PipeWire), else arecord (ALSA).

The desktop window could record by itself, but its address has a new port at every start, and a browser engine asks for
the microphone again for every new address. The backend runs on the same computer, so it records instead. Sound is
16 kHz, mono, 16 bit, which is what speech recognition wants; Windows converts from whatever the microphone delivers.
It is kept in memory and never written to disk here.
"""
from __future__ import annotations

import array
import ctypes as C
import os
import shutil
import subprocess
import threading
import time
from typing import Any

RATE = 16000
_BLOCK = RATE // 10 * 2                 # 100 ms of 16-bit sound
_BLOCKS = 10
_MAPPER = 0xFFFFFFFF                    # "the default microphone", whichever that is at the moment
_DONE = 0x1

NO_DEVICE = "no_device"
DENIED = "denied"
IN_USE = "in_use"
FAILED = "failed"

_TEXT = {
    NO_DEVICE: "No microphone was found. Connect one, or enable it in Windows sound settings.",
    DENIED: "Windows does not allow desktop apps to use the microphone. Turn on Settings > Privacy & security > "
            "Microphone > Let desktop apps access your microphone.",
    IN_USE: "The microphone is being used by another program. Close it there and try again.",
    FAILED: "The microphone could not be started.",
}

if os.name != "nt":
    _TEXT[NO_DEVICE] = "No microphone was found. Connect one, or choose one in the sound settings."
    _TEXT[DENIED] = "The system does not allow the use of the microphone."


class MicError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(_TEXT[kind] + (f" ({detail})" if detail else ""))
        self.kind = kind


class _Format(C.Structure):
    _pack_ = 1
    _fields_ = [("tag", C.c_uint16), ("channels", C.c_uint16), ("rate", C.c_uint32), ("bytes", C.c_uint32),
                ("align", C.c_uint16), ("bits", C.c_uint16), ("extra", C.c_uint16)]


class _Header(C.Structure):
    _fields_ = [("data", C.c_void_p), ("length", C.c_uint32), ("recorded", C.c_uint32), ("user", C.c_size_t),
                ("flags", C.c_uint32), ("loops", C.c_uint32), ("next", C.c_void_p), ("reserved", C.c_size_t)]


class _Caps(C.Structure):
    _pack_ = 1
    _fields_ = [("mid", C.c_uint16), ("pid", C.c_uint16), ("version", C.c_uint32), ("name", C.c_wchar * 32),
                ("formats", C.c_uint32), ("channels", C.c_uint16), ("reserved", C.c_uint16)]


def _winmm():
    if os.name != "nt":
        raise MicError(FAILED, "recording is available on Windows only")
    m = C.WinDLL("winmm")
    m.waveInGetDevCapsW.argtypes = [C.c_size_t, C.c_void_p, C.c_uint]
    m.waveInOpen.argtypes = [C.c_void_p, C.c_uint, C.c_void_p, C.c_size_t, C.c_size_t, C.c_uint32]
    for name in ("waveInPrepareHeader", "waveInUnprepareHeader", "waveInAddBuffer"):
        getattr(m, name).argtypes = [C.c_void_p, C.c_void_p, C.c_uint]
    for name in ("waveInStart", "waveInStop", "waveInReset", "waveInClose"):
        getattr(m, name).argtypes = [C.c_void_p]
    return m


def devices() -> list[str]:
    """The names of the microphones Windows offers now (it cuts them at 31 characters)."""
    if os.name != "nt":
        return _linux_devices()
    try:
        m = _winmm()
    except (MicError, OSError):
        return []
    out = []
    for i in range(m.waveInGetNumDevs()):
        caps = _Caps()
        if m.waveInGetDevCapsW(i, C.byref(caps), C.sizeof(caps)) == 0:
            out.append(caps.name)
    return out


def _said(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=10, stdin=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _linux_devices() -> list[str]:
    if shutil.which("parec") and shutil.which("pactl"):
        rows = [line.split("\t") for line in _said("pactl", "list", "short", "sources").splitlines()]
        return [r[1] for r in rows if len(r) > 1 and not r[1].endswith(".monitor")]
    if shutil.which("arecord"):
        return ["Microphone"] if "card " in _said("arecord", "-l") else []
    return []


def _linux_command(device: str) -> list[str]:
    if shutil.which("parec") and shutil.which("pactl"):
        return ["parec", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=50", *([f"--device={device}"] if device else [])]
    if shutil.which("arecord"):
        return ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(RATE), "-c", "1"]
    raise MicError(FAILED, "install pulseaudio-utils or alsa-utils: they hold the recording program")


def access_allowed() -> bool:
    """What the Windows privacy settings say about desktop apps and the microphone. Unknown counts as allowed."""
    if os.name != "nt":
        return True
    import winreg
    base = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
    for hive, path in ((winreg.HKEY_LOCAL_MACHINE, base), (winreg.HKEY_CURRENT_USER, base),
                       (winreg.HKEY_CURRENT_USER, base + r"\NonPackaged")):
        try:
            with winreg.OpenKey(hive, path) as key:
                if str(winreg.QueryValueEx(key, "Value")[0]).lower() == "deny":
                    return False
        except OSError:
            continue
    return True


class Recorder:
    """One recording: `start`, then `stop` (returns the sound) or `cancel` (throws it away)."""

    def __init__(self, device: str = "", max_seconds: float = 300):
        self.device, self.max_seconds = device, max_seconds
        self.level = 0.0                          # loudness of the last tenth of a second, 0 to 1
        self.peak = 0.0                           # loudest so far: 0 means the microphone delivered nothing
        self.error = ""
        self._pcm = bytearray()
        self._halt = threading.Event()
        self._ready = threading.Event()
        self._fault: MicError | None = None
        self._thread: threading.Thread | None = None

    @property
    def seconds(self) -> float:
        return len(self._pcm) / 2 / RATE

    @property
    def full(self) -> bool:
        return self.seconds >= self.max_seconds

    def start(self) -> None:
        if not access_allowed():
            raise MicError(DENIED)
        self._thread = threading.Thread(target=self._run, name="jarvis-mic", daemon=True)
        self._thread.start()
        if not self._ready.wait(10):
            self._halt.set()
            raise MicError(FAILED, "it did not answer within 10 seconds")
        if self._fault:
            raise self._fault

    def stop(self) -> bytes:
        self._halt.set()
        if self._thread:
            self._thread.join(5)
        return bytes(self._pcm)

    def cancel(self) -> None:
        self.stop()
        self._pcm.clear()

    # -- the recording thread; every winmm call for one device handle happens here -------------

    def _index(self, m) -> int:
        names = devices()
        if not names:
            raise MicError(NO_DEVICE)
        if self.device:
            if self.device not in names:
                raise MicError(NO_DEVICE, f"the chosen microphone, {self.device}, is not connected")
            return names.index(self.device)
        return _MAPPER

    def _record(self) -> None:
        """Linux: another program records and we read what it writes."""
        p = None
        try:
            cmd, there = _linux_command(self.device), devices()
            if not there:
                raise MicError(NO_DEVICE)
            if self.device and self.device not in there:
                raise MicError(NO_DEVICE, f"the chosen microphone, {self.device}, is not connected")
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            watch = threading.Thread(target=lambda: (self._halt.wait(), p.terminate()), daemon=True)
            watch.start()
            quiet = threading.Timer(8, lambda: None if self._pcm else p.terminate())
            quiet.start()
            while block := p.stdout.read(_BLOCK):
                self._take(block)
                self._ready.set()
                if self.full:
                    break
            quiet.cancel()
            if not self._halt.is_set() and not self.full:
                said = p.stderr.read().decode("utf-8", errors="replace").strip()
                raise MicError(IN_USE if "busy" in said.lower() else FAILED, said[-200:] or "it stopped delivering sound; was it disconnected?")
        except MicError as exc:
            self._fault, self.error = exc, str(exc)
        except OSError as exc:
            self._fault = MicError(FAILED, str(exc))
            self.error = str(self._fault)
        finally:
            self._halt.set()
            if p is not None:
                p.terminate()
                p.wait()
            self.level = 0.0
            self._ready.set()

    def _run(self) -> None:
        if os.name != "nt":
            return self._record()
        handle, headers, buffers, m = C.c_void_p(), [], [], None
        try:
            m = _winmm()
            fmt = _Format(1, 1, RATE, RATE * 2, 2, 16, 0)
            code = m.waveInOpen(C.byref(handle), self._index(m), C.byref(fmt), 0, 0, 0)
            if code:
                handle = C.c_void_p()
                raise MicError({2: NO_DEVICE, 4: IN_USE, 6: NO_DEVICE}.get(code, FAILED), f"Windows error {code}")
            for _ in range(_BLOCKS):
                buf = C.create_string_buffer(_BLOCK)
                head = _Header(C.addressof(buf), _BLOCK)
                buffers.append(buf)
                headers.append(head)
                m.waveInPrepareHeader(handle, C.byref(head), C.sizeof(head))
                m.waveInAddBuffer(handle, C.byref(head), C.sizeof(head))
            code = m.waveInStart(handle)
            if code:
                raise MicError(FAILED, f"Windows error {code}")
            self._ready.set()
            self._pump(m, handle, headers, buffers)
        except MicError as exc:
            self._fault, self.error = exc, str(exc)
        except OSError as exc:
            self._fault = MicError(FAILED, str(exc))
            self.error = str(self._fault)
        finally:
            if m is not None and handle.value:
                m.waveInReset(handle)
                for head in headers:
                    m.waveInUnprepareHeader(handle, C.byref(head), C.sizeof(head))
                m.waveInClose(handle)
            self._ready.set()

    def _pump(self, m, handle, headers, buffers) -> None:
        i, heard = 0, time.monotonic()
        while not self._halt.is_set() and not self.full:
            if headers[i].flags & _DONE:
                self._take(buffers[i].raw[:headers[i].recorded])
                headers[i].flags &= ~_DONE
                headers[i].recorded = 0
                if m.waveInAddBuffer(handle, C.byref(headers[i]), C.sizeof(_Header)):
                    raise MicError(FAILED, "it was disconnected while recording")
                i, heard = (i + 1) % _BLOCKS, time.monotonic()
            elif time.monotonic() - heard > 3:
                raise MicError(FAILED, "it stopped delivering sound; was it disconnected?")
            else:
                time.sleep(0.01)
        # What was said in the last moment before the click is still in the buffers.
        m.waveInStop(handle)
        for k in range(_BLOCKS):
            head = headers[(i + k) % _BLOCKS]
            if head.flags & _DONE and head.recorded:
                self._take(buffers[(i + k) % _BLOCKS].raw[:head.recorded])
        self.level = 0.0

    def _take(self, block: bytes) -> None:
        self._pcm += block
        samples = array.array("h", block[:len(block) // 2 * 2])
        if samples:
            self.level = min(1.0, max(abs(min(samples)), abs(max(samples))) / 32768)
            self.peak = max(self.peak, self.level)


def wav(pcm: bytes) -> bytes:
    """16-bit mono sound at RATE as a WAV file in memory."""
    import io
    import wave
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return out.getvalue()


def check() -> dict[str, Any]:
    """Whether recording can work, without starting it."""
    names = devices()
    if not names:
        return {"ok": False, "kind": NO_DEVICE, "error": _TEXT[NO_DEVICE], "devices": []}
    if not access_allowed():
        return {"ok": False, "kind": DENIED, "error": _TEXT[DENIED], "devices": names}
    return {"ok": True, "devices": names}
