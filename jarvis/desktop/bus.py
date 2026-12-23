"""The event stream from the backend to the desktop window.

Every event gets a sequence number and is kept in a bounded ring, so a window
that loses its connection (the backend restarted a component, the laptop
slept, the window reloaded) reconnects with the last number it saw and is sent
everything after it - nothing streamed during the gap is lost. If the gap is
older than the ring, the client is told so (`resync`) and reloads state from
the REST endpoints instead of showing a partial transcript as if it were whole.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from collections import deque
from typing import Any


class EventBus:
    def __init__(self, capacity: int = 5000):
        self._ring: deque[tuple[int, str, dict[str, Any]]] = deque(maxlen=capacity)
        self._seq = itertools.count(1)
        self._last = 0
        self._cond = threading.Condition()

    @property
    def last_id(self) -> int:
        return self._last

    def publish(self, kind: str, /, **data: Any) -> int:
        with self._cond:
            seq = next(self._seq)
            data.setdefault("at", time.time())
            self._ring.append((seq, kind, data))
            self._last = seq
            self._cond.notify_all()
            return seq

    def since(self, after: int) -> tuple[list[tuple[int, str, dict[str, Any]]], bool]:
        """(events after `after`, whether some were already dropped)."""
        with self._cond:
            items = [e for e in self._ring if e[0] > after]
            oldest = self._ring[0][0] if self._ring else self._last + 1
            gap = after > 0 and after + 1 < oldest
            return items, gap

    def wait(self, after: int, timeout: float) -> list[tuple[int, str, dict[str, Any]]]:
        with self._cond:
            if self._last <= after:
                self._cond.wait(timeout)
            return [e for e in self._ring if e[0] > after]

    @staticmethod
    def encode(seq: int, kind: str, data: dict[str, Any]) -> bytes:
        body = json.dumps({"type": kind, **data}, ensure_ascii=False, default=str)
        return f"id: {seq}\nevent: message\ndata: {body}\n\n".encode("utf-8")
