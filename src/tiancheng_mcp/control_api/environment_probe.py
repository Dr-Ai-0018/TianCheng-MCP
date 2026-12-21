"""Read-only environment checks behind ``GET /api/v1/environment``.

Version probes run a fixed ``<tool> --version`` with no shell, no stdin and a
short timeout.  Each pipe is read only up to a small cap; a tool that prints
more, or does not finish in time, is killed and reaped.  The configured
tunnel-client is only looked at, never run, and no directory is scanned:
candidate lists stay empty until detection is reviewed on its own.
"""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from typing import Any

from . import contract

VERSION_TIMEOUT_SECONDS = 3.0
_VERSION_OUTPUT_BYTES = 4096
_READ_CHUNK_BYTES = 1024
_POLL_SECONDS = 0.02
_REAP_SECONDS = 1.0
_VERSION = re.compile(r"\d+(?:\.\d+)+")
_MIN_PYTHON = (3, 12)
_PROBE_ENV_NAMES = frozenset({
    "PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
    "NO_COLOR", "PYTHONUTF8", "PYTHONIOENCODING",
})


@dataclass(frozen=True)
class VersionProbe:
    outcome: str            # "ok" | "timeout" | "failed"
    version: str | None = None


def _probe_environment() -> dict[str, str]:
    """Keep version probes from inheriting credentials or control-plane state."""

    return {
        name: value for name, value in os.environ.items()
        if name.upper() in _PROBE_ENV_NAMES
    }


if os.name == "nt":
    from ctypes import WinDLL, byref, c_void_p, wintypes
    import msvcrt

    _peek_named_pipe = WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    _peek_named_pipe.argtypes = [wintypes.HANDLE, c_void_p, wintypes.DWORD, wintypes.LPDWORD,
                                 wintypes.LPDWORD, wintypes.LPDWORD]
    _peek_named_pipe.restype = wintypes.BOOL

    def _read_ready(fd: int, limit: int) -> bytes | None:
        """Bytes readable now without blocking; ``b""`` when none yet, ``None`` once every writer is gone."""

        available = wintypes.DWORD()
        if not _peek_named_pipe(msvcrt.get_osfhandle(fd), None, 0, None, byref(available), None):
            return None
        return os.read(fd, min(available.value, limit)) if available.value else b""
else:
    def _read_ready(fd: int, limit: int) -> bytes | None:
        """Bytes readable now without blocking; ``b""`` when none yet, ``None`` once every writer is gone."""

        try:
            return os.read(fd, limit) or None
        except BlockingIOError:
            return b""


def _drain(fd: int, kept: bytearray) -> bool:
    """Read what is ready, at most one byte past the cap; False once the pipe reaches end of file."""

    while len(kept) <= _VERSION_OUTPUT_BYTES:
        chunk = _read_ready(fd, min(_READ_CHUNK_BYTES, _VERSION_OUTPUT_BYTES + 1 - len(kept)))
        if chunk is None:
            return False
        if not chunk:
            return True
        kept.extend(chunk)
    return True


def _collect(proc: subprocess.Popen, outputs: dict[int, bytearray]) -> str:
    """Poll both pipes without blocking, so no reader can outlive the probe."""

    deadline = time.monotonic() + VERSION_TIMEOUT_SECONDS
    open_fds = set(outputs)
    while True:
        # Sample the exit first: the drain below then sees everything the child wrote.  A grandchild
        # still holding the pipes does not keep the probe waiting once the child itself is done.
        exited = proc.poll() is not None
        for fd in list(open_fds):
            if not _drain(fd, outputs[fd]):
                open_fds.discard(fd)
        if any(len(kept) > _VERSION_OUTPUT_BYTES for kept in outputs.values()):
            return "overflow"
        if exited:
            return "exited"
        if time.monotonic() >= deadline:
            return "timeout"
        time.sleep(_POLL_SECONDS)


def _reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    proc.stdout.close()
    proc.stderr.close()


def probe_version(executable: str) -> VersionProbe:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen([executable, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, bufsize=0, creationflags=flags,
                                env=_probe_environment())
    except OSError:
        return VersionProbe("failed")
    stdout, stderr = bytearray(), bytearray()
    try:
        if os.name != "nt":
            os.set_blocking(proc.stdout.fileno(), False)
            os.set_blocking(proc.stderr.fileno(), False)
        ended = _collect(proc, {proc.stdout.fileno(): stdout, proc.stderr.fileno(): stderr})
    finally:
        _reap(proc)
    if ended == "timeout":
        return VersionProbe("timeout")
    if ended == "overflow" or proc.returncode != 0:
        return VersionProbe("failed")
    match = _VERSION.search((bytes(stdout) + b"\n" + bytes(stderr)).decode("utf-8", "replace"))
    return VersionProbe("ok", match.group(0) if match else None)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


class EnvironmentProbe:
    def __init__(self, platform: str, *, which: Callable[[str], str | None] = shutil.which,
                 version: Callable[[str], VersionProbe] = probe_version) -> None:
        self.platform = platform
        self.which = which
        self.version = version

    def checks(self, config: dict[str, Any], *, config_dir: Path, state_dir: Path,
               at: str) -> list[dict[str, Any]]:
        def item(check_id: str, label: str, required: bool, state: str, explanation: str, *,
                 version: str | None = None, path: dict[str, Any] | None = None,
                 reason: str | None = None) -> dict[str, Any]:
            return {"check_id": check_id, "label": label, "state": state, "required": required,
                    "version": version, "path": path, "reason_code": reason, "explanation": explanation,
                    "checked_at": at}

        def tool(check_id: str, label: str, required: bool, purpose: str, executable: str | None,
                 minimum: tuple[int, ...] | None = None, unset: str = "not_found") -> dict[str, Any]:
            if executable is None:
                return item(check_id, label, required, "missing", purpose, reason=unset)
            probe = probes[check_id]
            if probe.outcome == "timeout":
                return item(check_id, label, required, "unknown", purpose, reason="probe_timeout")
            if probe.outcome == "failed":
                return item(check_id, label, required, "failed", purpose, reason="probe_failed")
            if probe.version is None:
                return item(check_id, label, required, "warning", purpose, reason="version_unrecognized")
            if minimum and tuple(int(p) for p in probe.version.split(".")[:len(minimum)]) < minimum:
                return item(check_id, label, required, "warning", purpose, version=probe.version,
                            reason="version_too_old")
            return item(check_id, label, required, "ready", purpose, version=probe.version)

        python = config.get("python") if isinstance(config.get("python"), str) else ""
        executables = {
            "powershell": self.which("pwsh") if self.platform == "windows" else None,
            "python": python if python and Path(python).is_file() else None,
            "uv": self.which("uv"),
            "git": self.which("git"),
        }
        wanted = {k: v for k, v in executables.items() if v is not None}
        # Probes are independent; run them side by side so the slowest one bounds the wait.
        with ThreadPoolExecutor(max_workers=max(1, len(wanted))) as pool:
            probes = dict(zip(wanted, pool.map(self.version, wanted.values())))

        checks = []
        if self.platform == "windows":
            checks.append(tool("powershell", "PowerShell 7", True, "运行 tc 控制台和启动脚本",
                               executables["powershell"]))
        checks += [
            tool("python", "Python", True, "运行 MCP 服务", executables["python"], _MIN_PYTHON,
                 unset="not_found" if python else "not_configured"),
            tool("uv", "uv", True, "按锁文件同步依赖", executables["uv"]),
            tool("git", "Git", False, "本地 Git 工具；未安装时只有 Git 不可用", executables["git"]),
            self._tunnel_client(config, item),
            self._config_dir(config, config_dir, item),
        ]
        if self.platform == "linux":
            checks.append(self._state_dir_mode(state_dir, item))
        return checks

    def _tunnel_client(self, config: dict[str, Any], item) -> dict[str, Any]:
        label, purpose = "tunnel-client", "只检查配置的路径，不会运行它"
        client = config.get("tunnelClient") if isinstance(config.get("tunnelClient"), str) else ""
        if not client:
            return item("tunnel_client", label, True, "missing", purpose, reason="not_configured")
        path = Path(client)
        display = {"label": path.name or client, "path": client, "sensitivity": "local_identity"}
        if not path.is_file():
            return item("tunnel_client", label, True, "missing", purpose, path=display, reason="not_found")
        if self.platform == "linux" and not os.access(path, os.X_OK):
            return item("tunnel_client", label, True, "warning", purpose, path=display, reason="not_executable")
        return item("tunnel_client", label, True, "ready", purpose, path=display)

    @staticmethod
    def _config_dir(config: dict[str, Any], config_dir: Path, item) -> dict[str, Any]:
        label = "配置目录"
        display = {"label": label, "path": None, "sensitivity": "sensitive"}
        if not config_dir.is_dir():
            return item("config_dir", label, True, "missing", "保存本机配置", path=display, reason="not_found")
        if not os.access(config_dir, os.W_OK):
            return item("config_dir", label, True, "warning", "保存本机配置", path=display, reason="not_writable")
        workspace = config.get("workspace") if isinstance(config.get("workspace"), str) else ""
        if workspace and _inside(config_dir, Path(workspace)):
            return item("config_dir", label, True, "warning", "配置目录应位于工作区外", path=display,
                        reason="inside_workspace")
        return item("config_dir", label, True, "ready", "可写，位于工作区外", path=display)

    @staticmethod
    def _state_dir_mode(state_dir: Path, item) -> dict[str, Any]:
        label = "私有状态目录权限"
        if not state_dir.is_dir():
            return item("state_dir_mode", label, True, "not_checked", "首次启动时创建", reason="not_found")
        mode = stat.S_IMODE(state_dir.stat().st_mode)
        if mode & 0o077:
            return item("state_dir_mode", label, True, "warning", f"期望 0700，当前 {mode:04o}",
                        reason="mode_not_0700")
        return item("state_dir_mode", label, True, "ready", "0700")


def environment(probe: EnvironmentProbe, config: dict[str, Any], *, config_dir: Path, state_dir: Path,
                at: str) -> dict[str, Any]:
    return {"platform": probe.platform,
            "checks": probe.checks(config, config_dir=config_dir, state_dir=state_dir, at=at),
            "workspace_candidates": [], "tunnel_client_candidates": [],
            "platform_capabilities": dict(contract.PLATFORM_BASELINES[probe.platform]),
            "observed_at": at}
