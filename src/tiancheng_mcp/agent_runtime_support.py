"""Bounds and shared in-memory state for Agent runtime domains."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import threading

from .agents import AgentSessionState

MAX_COMMAND_OUTPUT_BYTES = 1024 * 1024
MAX_AGENT_RUNTIME_SECONDS = 3 * 60 * 60

def _bounded_int(value: int, *, minimum: int, maximum: int, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")
    if value < minimum or value > maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}")
    return value



def _truncate_utf8(text: str, maximum: int) -> tuple[str, bool, int]:
    encoded = text.encode("utf-8")
    if len(encoded) <= maximum:
        return text, False, len(encoded)
    shortened = encoded[:maximum]
    while shortened:
        try:
            return shortened.decode("utf-8"), True, len(shortened)
        except UnicodeDecodeError as exc:
            shortened = shortened[: exc.start]
    return "", True, 0



@dataclass
class AgentSessionCache:
    sessions: dict[str, AgentSessionState] = field(default_factory=dict)
    lock: object = field(default_factory=threading.RLock)
    _conversation_locks: dict[tuple[str, str], threading.Lock] = field(default_factory=dict)

    def conversation_lock(self, provider: str, native_id: str | None):
        if native_id is None:
            return contextlib.nullcontext()
        with self.lock:
            return self._conversation_locks.setdefault((provider, native_id), threading.Lock())
