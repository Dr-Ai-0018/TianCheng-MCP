"""Read-only runtime facts from the tunnel supervisor's state file.

``tunnel_supervisor`` already records its state in
``state/tunnel-supervisor-<profile>.json``; ``tc status`` reads the same file.
This probe never takes the supervisor's profile lock, never probes the Tunnel
listener and never writes: it reads the file and checks whether the recorded
supervisor process is still the one that wrote it.  A file left behind by a
crashed supervisor, or a PID reused by a newer process, reads as unknown rather
than running.

Reason codes this module emits:

``service_not_running``, ``service_starting``, ``service_stopping``, ``supervisor_disabled``, ``runtime_observer_unavailable``,
``supervisor_state_unreadable``, ``supervisor_state_stale``,
``supervisor_exited_unexpectedly``, ``process_check_unavailable``,
``supervisor_recovering``, ``supervisor_failed``, ``restart_budget_exhausted``,
``unrecognized_supervisor_state``, ``tunnel_not_ready``, ``roundtrip_probe_unavailable``,
``active_snapshot_unavailable``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from .contract import utc_timestamp

PROFILE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
STATE_FILE_MAX_BYTES = 64 * 1024
# The supervisor writes its state file after it starts, so its creation time
# can only trail the last write by clock granularity.
_START_TOLERANCE_SECONDS = 2.0
_SERVICE = {"starting": "starting", "healthy": "running", "degraded": "running", "recovering": "starting",
            "backoff": "starting", "stopping": "stopping", "stopped": "stopped", "failed": "failed"}
_FAILURE_REASONS = {"restart_budget_exhausted"}


@dataclass(frozen=True)
class RuntimeObservation:
    service: dict[str, Any]
    tunnel: dict[str, Any]
    mcp_roundtrip: dict[str, Any]
    active_config: dict[str, Any]
    generation: str | None
    started_at: str | None
    last_known: dict[str, Any] | None


def _fact(state: str, reason: str | None, observed_at: str) -> dict[str, Any]:
    return {"state": state, "reason_code": reason, "observed_at": observed_at}


# --------------------------------------------------------- process checks

def _windows_process(pid: int) -> tuple[str, float | None]:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_INVALID_PARAMETER means no such process; anything else (access
        # denied) leaves the answer open.
        return ("dead", None) if ctypes.get_last_error() == 87 else ("unknown", None)
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return "unknown", None
        if code.value != 259:  # STILL_ACTIVE
            return "dead", None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return "unknown", None
        ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return "alive", ticks / 10_000_000 - 11_644_473_600
    finally:
        kernel.CloseHandle(handle)


def _linux_process(pid: int) -> tuple[str, float | None]:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        boot = next(float(line.split()[1]) for line in Path("/proc/stat").read_text(encoding="ascii").splitlines()
                    if line.startswith("btime "))
    except FileNotFoundError:
        return "dead", None
    except (OSError, StopIteration, ValueError):
        return "unknown", None
    fields = stat.rsplit(")", 1)[-1].split()
    if fields[0] in ("Z", "X"):
        return "dead", None
    return "alive", boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")


def process_status(pid: int) -> tuple[str, float | None]:
    """``("alive", started_at_epoch)``, ``("dead", None)`` or ``("unknown", None)``."""

    if sys.platform == "win32":
        return _windows_process(pid)
    if sys.platform.startswith("linux"):
        return _linux_process(pid)
    return "unknown", None


# ------------------------------------------------------------ the probe

def _read_state(path: Path, profile: str) -> dict[str, Any] | None:
    """The parsed state file, ``{}`` when absent, ``None`` when unusable."""

    try:
        with path.open("rb") as handle:
            raw = handle.read(STATE_FILE_MAX_BYTES + 1)
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    try:
        state = json.loads(raw.decode("utf-8-sig")) if len(raw) <= STATE_FILE_MAX_BYTES else None
        updated = datetime.fromisoformat(state["updated_at"])
    except (ValueError, TypeError, KeyError):
        return None
    pid, generation = state.get("supervisor_pid"), state.get("generation")
    if (state.get("schema_version") != 1 or state.get("profile") != profile or updated.tzinfo is None
            or not isinstance(state.get("state"), str) or type(pid) is not int or pid <= 0
            or type(generation) is not int or generation < 0):
        return None
    return {**state, "updated_epoch": updated.timestamp()}


def generation_for(profile: str, supervisor_pid: int, started_at: float, supervisor_generation: int) -> str:
    """One opaque value per supervisor process and child spawn (contract Q6)."""

    material = f"tiancheng-generation/1\n{profile}\n{supervisor_pid}\n{round(started_at * 1000)}\n{supervisor_generation}"
    return "gen_" + hashlib.sha256(material.encode()).hexdigest()[:32]


def _mapped(state: dict[str, Any]) -> tuple[str, str | None]:
    literal = state["state"]
    service = _SERVICE.get(literal)
    if service is None:
        return "unknown", "unrecognized_supervisor_state"
    if service == "failed":
        error = state.get("error")
        return "failed", error if error in _FAILURE_REASONS else "supervisor_failed"
    return service, "supervisor_recovering" if literal in ("recovering", "backoff") else None


def observe(state_dir: Path, profile: str | None, *, platform: str, supervisor_enabled: bool, now: float,
            process=process_status) -> RuntimeObservation:
    observed = utc_timestamp(now)

    def unknown(reason: str, last_known: dict[str, Any] | None = None) -> RuntimeObservation:
        return RuntimeObservation(_fact("unknown", reason, observed), _fact("unknown", reason, observed),
                                  _fact("unknown", reason, observed),
                                  _fact("runtime_unknown", reason, observed), None, None, last_known)

    if profile is None or not PROFILE_PATTERN.fullmatch(profile):
        return unknown("supervisor_state_unreadable")
    state = _read_state(state_dir / f"tunnel-supervisor-{profile}.json", profile)
    if state is None:
        return unknown("supervisor_state_unreadable")
    if not state:
        if platform != "windows":
            return unknown("runtime_observer_unavailable")
        if not supervisor_enabled:
            return unknown("supervisor_disabled")
        down = "service_not_running"
        return RuntimeObservation(_fact("stopped", None, observed), _fact("unknown", down, observed),
                                  _fact("unknown", down, observed), _fact("runtime_unknown", down, observed),
                                  None, None, None)

    written = utc_timestamp(state["updated_epoch"])
    service, reason = _mapped(state)
    status, started = process(state["supervisor_pid"])
    live = status == "alive" and started is not None and started <= state["updated_epoch"] + _START_TOLERANCE_SECONDS
    if not live and service not in ("stopped", "failed"):
        last = {"service_state": service, "generation": None, "observed_at": written}
        if status == "unknown":
            return unknown("process_check_unavailable", last)
        return unknown("supervisor_state_stale" if status == "alive" else "supervisor_exited_unexpectedly", last)

    if service != "running":
        down = reason or {"starting": "service_starting", "stopping": "service_stopping"}.get(
            service, "service_not_running")
        return RuntimeObservation(_fact(service, reason, observed), _fact("unknown", down, written),
                                  _fact("unknown", down, written), _fact("runtime_unknown", down, observed),
                                  None, None, None)

    ready = state["state"] == "healthy"
    tunnel = _fact("verified", None, written) if ready else _fact("failed", "tunnel_not_ready", written)
    # tunnel-client does not run a real MCP probe for stdio, so /readyz never
    # stands in for a tool round trip.
    roundtrip = (_fact("unverified", "roundtrip_probe_unavailable", written) if ready
                 else _fact("unknown", "tunnel_not_ready", written))
    return RuntimeObservation(
        _fact("running", None, observed), tunnel, roundtrip,
        _fact("runtime_unknown", "active_snapshot_unavailable", observed),
        generation_for(profile, state["supervisor_pid"], started, state["generation"]),
        utc_timestamp(started), None)
