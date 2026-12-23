"""Keys and sign-ins of connected agents, in the Windows Credential Manager. Nowhere else: not in settings, not in the
agents database, not in a log. Windows encrypts them for the signed-in user; they show under "Generic credentials".

One credential holds at most 2560 bytes and sign-in tokens are longer, so a secret is stored in numbered parts. The
main entry names the set of parts that is valid. It is written last, so an interrupted save leaves the old secret whole.
"""
from __future__ import annotations

import ctypes as C
import hashlib
import json
import os
import secrets
import threading

from ..config import user_config_dir

_GENERIC, _THIS_MACHINE, _NOT_FOUND = 1, 2, 1168
_PART = 2400


class VaultError(Exception):
    pass


class _Credential(C.Structure):
    _fields_ = [("flags", C.c_uint32), ("type", C.c_uint32), ("target", C.c_wchar_p), ("comment", C.c_wchar_p),
                ("written", C.c_uint64), ("size", C.c_uint32), ("blob", C.c_void_p), ("persist", C.c_uint32),
                ("attributes", C.c_uint32), ("attribute", C.c_void_p), ("alias", C.c_wchar_p), ("user", C.c_wchar_p)]


class Vault:
    """put / get / delete, by agent id. Separate for every Jarvis home, so a test never sees the user's keys."""

    def __init__(self, prefix: str | None = None):
        home = hashlib.sha256(str(user_config_dir().resolve()).lower().encode()).hexdigest()[:10]
        self.prefix = prefix or f"JarvisDesktop/{home}"
        self._lock = threading.RLock()
        self._api = None
        if os.name == "nt":
            api = C.WinDLL("advapi32", use_last_error=True)
            api.CredWriteW.argtypes = [C.c_void_p, C.c_uint32]
            api.CredReadW.argtypes = [C.c_wchar_p, C.c_uint32, C.c_uint32, C.c_void_p]
            api.CredDeleteW.argtypes = [C.c_wchar_p, C.c_uint32, C.c_uint32]
            api.CredFree.argtypes = [C.c_void_p]
            self._api = api

    def put(self, name: str, secret: str) -> None:
        data = secret.encode("utf-8")
        with self._lock:
            old = self._head(name)
            new = {"set": secrets.token_hex(4), "parts": (len(data) + _PART - 1) // _PART}
            for i in range(new["parts"]):
                self._write(self._part(name, new, i), data[i * _PART:(i + 1) * _PART])
            self._write(f"{self.prefix}/{name}", json.dumps(new).encode())
            self._drop_parts(name, old)

    def get(self, name: str) -> str | None:
        with self._lock:
            head = self._head(name)
            if head is None:
                return None
            parts = [self._read(self._part(name, head, i)) for i in range(head["parts"])]
            return None if None in parts else b"".join(parts).decode("utf-8")

    def has(self, name: str) -> bool:
        return self._head(name) is not None

    def delete(self, name: str) -> None:
        with self._lock:
            old = self._head(name)
            self._delete(f"{self.prefix}/{name}")
            self._drop_parts(name, old)

    # -- Windows -------------------------------------------------------------------------------

    def _head(self, name: str) -> dict | None:
        raw = self._read(f"{self.prefix}/{name}")
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def _part(self, name: str, head: dict, i: int) -> str:
        return f"{self.prefix}/{name}/{head['set']}.{i}"

    def _drop_parts(self, name: str, head: dict | None) -> None:
        for i in range(head["parts"] if head else 0):
            self._delete(self._part(name, head, i))

    def _need(self):
        if self._api is None:
            raise VaultError("Keys can be stored only on Windows, in its Credential Manager.")
        return self._api

    def _write(self, target: str, data: bytes) -> None:
        api, buf = self._need(), C.create_string_buffer(data, len(data))
        cred = _Credential(type=_GENERIC, target=target, size=len(data), blob=C.addressof(buf), persist=_THIS_MACHINE,
                           user="Jarvis")
        if not api.CredWriteW(C.byref(cred), 0):
            raise VaultError(f"Windows could not store the key (error {C.get_last_error()}).")

    def _read(self, target: str) -> bytes | None:
        if self._api is None:
            return None
        found = C.POINTER(_Credential)()
        if not self._api.CredReadW(target, _GENERIC, 0, C.byref(found)):
            code = C.get_last_error()
            if code == _NOT_FOUND:
                return None
            raise VaultError(f"Windows could not read the key (error {code}).")
        try:
            return C.string_at(found.contents.blob, found.contents.size) if found.contents.size else b""
        finally:
            self._api.CredFree(found)

    def _delete(self, target: str) -> None:
        if self._api is not None and not self._api.CredDeleteW(target, _GENERIC, 0) and C.get_last_error() != _NOT_FOUND:
            raise VaultError(f"Windows could not remove the key (error {C.get_last_error()}).")
