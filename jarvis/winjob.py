"""A child process that ends when Jarvis ends, however Jarvis ends (Windows job object; elsewhere a small shell that waits).

Closing the window stops the model server in the ordinary way. This is for the other ways: a crash, the Task Manager,
a logoff. Only processes passed to `tie` are in the job; applications opened for the user are never in it."""
from __future__ import annotations

import ctypes as C
import os
import subprocess
import threading

_job = None
_GUARD = 'while kill -0 "$1" 2>/dev/null; do kill -0 "$2" 2>/dev/null || exit 0; sleep 1; done; kill -9 "$2" 2>/dev/null'


class _Basic(C.Structure):
    _fields_ = [("a", C.c_int64), ("b", C.c_int64), ("flags", C.c_uint32), ("c", C.c_size_t), ("d", C.c_size_t),
                ("e", C.c_uint32), ("f", C.c_size_t), ("g", C.c_uint32), ("h", C.c_uint32)]


class _Extended(C.Structure):
    _fields_ = [("basic", _Basic), ("io", C.c_uint64 * 6), ("w", C.c_size_t), ("x", C.c_size_t), ("y", C.c_size_t),
                ("z", C.c_size_t)]


def tie(process) -> bool:
    """Let `process` (a subprocess.Popen) end together with this one. False when Windows refuses; nothing else changes."""
    global _job
    if os.name != "nt":
        try:
            guard = subprocess.Popen(["sh", "-c", _GUARD, "jarvis-guard", str(os.getpid()), str(process.pid)], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            return False
        threading.Thread(target=guard.wait, daemon=True).start()          # collects it when it has ended
        return True
    try:
        k = C.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = C.c_void_p
        k.CreateJobObjectW.argtypes = [C.c_void_p, C.c_wchar_p]
        k.SetInformationJobObject.argtypes = [C.c_void_p, C.c_int, C.c_void_p, C.c_uint32]
        k.AssignProcessToJobObject.argtypes = [C.c_void_p, C.c_void_p]
        if _job is None:
            job = k.CreateJobObjectW(None, None)
            info = _Extended()
            info.basic.flags = 0x2000                  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not job or not k.SetInformationJobObject(job, 9, C.byref(info), C.sizeof(info)):
                return False
            _job = job                                 # never closed here: Windows closes it when Jarvis is gone
        return bool(k.AssignProcessToJobObject(_job, int(process._handle)))
    except (OSError, AttributeError, ValueError):
        return False


class _Pids(C.Structure):
    _fields_ = [("assigned", C.c_uint32), ("listed", C.c_uint32), ("ids", C.c_size_t * 512)]


class Group:
    """One command and everything it starts, so that all of it can be ended together."""

    def __init__(self) -> None:
        self._job = None
        if os.name != "nt":
            return
        try:
            k = self._k = C.WinDLL("kernel32", use_last_error=True)
            k.CreateJobObjectW.restype = C.c_void_p
            k.CreateJobObjectW.argtypes = [C.c_void_p, C.c_wchar_p]
            k.AssignProcessToJobObject.argtypes = [C.c_void_p, C.c_void_p]
            k.TerminateJobObject.argtypes = [C.c_void_p, C.c_uint32]
            k.CloseHandle.argtypes = [C.c_void_p]
            k.QueryInformationJobObject.argtypes = [C.c_void_p, C.c_int, C.c_void_p, C.c_uint32, C.c_void_p]
            self._job = k.CreateJobObjectW(None, None)
        except (OSError, AttributeError):
            self._job = None

    def add(self, process) -> bool:
        try:
            return bool(self._job and self._k.AssignProcessToJobObject(self._job, int(process._handle)))
        except (OSError, AttributeError, ValueError):
            return False

    def pids(self) -> list[int]:
        got = _Pids()
        if not self._job or not self._k.QueryInformationJobObject(self._job, 3, C.byref(got), C.sizeof(got), None):
            return []
        return [int(got.ids[i]) for i in range(min(got.listed, 512))]

    def terminate(self) -> bool:
        return bool(self._job and self._k.TerminateJobObject(self._job, 1))

    def close(self) -> None:
        """Let go of the group. What still runs goes on: a command may leave an application open on purpose."""
        if self._job:
            self._k.CloseHandle(self._job)
            self._job = None
