"""Read only the presence of the Tunnel runtime key, never return its value.

No values are cached, logged, included in exceptions or returned by readers.
An unreadable higher-priority source stops the search: absent and unknown
are different facts. Linux's separate runtime configuration is not read.
"""
from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import re
import stat

from .contract import utc_timestamp

SECRET_FILE_MAX_BYTES = 64 * 1024
_KEY = "CONTROL_PLANE_API_KEY"
# PowerShell -match is case-insensitive; use the same first nonblank matching assignment.
_ASSIGNMENT = re.compile(r"^\s*CONTROL_PLANE_API_KEY\s*=\s*(.*)\s*$", re.IGNORECASE)


def _user_configured() -> bool | None:
    """Read exactly one HKCU value; return presence, or None when it cannot be read."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_QUERY_VALUE) as key:
            value, kind = winreg.QueryValueEx(key, _KEY)
        if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(value, str):
            return None
        if kind == winreg.REG_EXPAND_SZ:
            value = winreg.ExpandEnvironmentStrings(value)
        return bool(value.strip()) if isinstance(value, str) else None
    except FileNotFoundError:
        return False
    except (ImportError, OSError, ValueError, TypeError):
        return None


def _file_configured(path: Path) -> tuple[bool, str | None] | None:
    """Read a bounded regular dotenv file, returning only presence and its timestamp."""
    try:
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            raw = handle.read(SECRET_FILE_MAX_BYTES + 1)
        if len(raw) > SECRET_FILE_MAX_BYTES:
            return None
        text = raw.decode("utf-8-sig")
        for line in text.splitlines():
            match = _ASSIGNMENT.match(line)
            if match:
                value = match[1].strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                if value.strip():
                    return True, utc_timestamp(info.st_mtime)
        return False, None
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError, TypeError, OverflowError):
        # UnicodeError is a ValueError. Do not retain or forward exception text or bytes.
        return None


def secret_status(*, platform: str, environ: Mapping[str, str], env_file: str | None) -> dict | None:
    """A SecretStatus DTO, or None for unknown; no value leaves this function or its readers."""
    if platform != "windows":
        return None

    def status(configured: bool, source: str | None = None, updated: str | None = None) -> dict:
        return {"secret_kind": "tunnel_runtime_secret", "configured": configured, "length": None,
                "source": source, "updated_at": updated, "value": None}

    try:
        value = environ.get(_KEY, "")
        if not isinstance(value, str):
            return None
        if value.strip():
            return status(True, "environment")
    except (OSError, ValueError, TypeError):
        return None
    user = _user_configured()
    if user is None:
        return None
    if user:
        return status(True, "environment")
    if env_file:
        file = _file_configured(Path(env_file))
        if file is None:
            return None
        if file[0]:
            return status(True, "secret_store", file[1])
    return status(False)
