"""Last-chance cleanup when the user closes the console window.

Closing a PowerShell window sends CTRL_CLOSE_EVENT to every process attached
to it; Windows then ends them about five seconds later. Python's default
handling simply exits, so nothing gets to finish. A registered callback runs
on the system's handler thread with a bounded budget. Ctrl+C and Ctrl+Break
keep their normal Python handling.
"""
from __future__ import annotations

import os
from typing import Callable

_CLOSE_EVENTS = (2, 5, 6)  # CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT
_registered: list = []  # keep ctypes callbacks alive for the process lifetime


def on_console_close(callback: Callable[[float], object], *, budget: float = 4.0) -> bool:
    """Run ``callback(budget)`` once on window close; True when registered."""
    if os.name != 'nt':
        return False
    import ctypes
    from ctypes import wintypes

    routine_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def handler(event: int) -> bool:
        if event not in _CLOSE_EVENTS:
            return False
        try:
            callback(budget)
        except Exception:
            pass
        return True

    routine = routine_type(handler)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.SetConsoleCtrlHandler.argtypes = [routine_type, wintypes.BOOL]
    if not kernel.SetConsoleCtrlHandler(routine, True):
        return False
    _registered.append(routine)
    return True
