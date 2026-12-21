"""Operating-system process supervision for commands and Agent runs.

This module owns spawning, watching, stopping and forgetting child processes.
It knows nothing about which commands are allowed, which directories are
authorized or what environment a child gets: callers hand it an already
checked argv, cwd and environment. Persistence and observation reach it only
through the hooks passed in.
"""

from __future__ import annotations

import codecs
import ctypes
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .jobs import JobCancelled
from .process_runtime import ProcessSlots, _drain_managed_stream, _ManagedProcess

MAX_MANAGED_PROCESSES = 32
MAX_PROCESS_HISTORY = 128
MAX_PROCESS_HISTORY_BYTES = 64 * 1024 * 1024
PROCESS_HISTORY_SECONDS = 3600
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_ID = re.compile(r"[0-9a-f]{32}")


if os.name == "nt":

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]


    class _JobObjectBasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", ctypes.c_ulong),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_ulong),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_ulong),
            ("SchedulingClass", ctypes.c_ulong),
        ]


    class _JobObjectExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobObjectBasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


class _JobObjectBasicAccountingInformation(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_ulong),
        ("TotalProcesses", ctypes.c_ulong),
        ("ActiveProcesses", ctypes.c_ulong),
        ("TotalTerminatedProcesses", ctypes.c_ulong),
    ]


class WindowsKillJob:
    """Best-effort Windows Job Object that prevents surviving child processes."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self._handle: int | None = None
        if os.name != "nt":
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        information = _JobObjectExtendedLimitInformation()
        information.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        configured = kernel32.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(information),
            ctypes.sizeof(information),
        )
        assigned = configured and kernel32.AssignProcessToJobObject(
            handle, ctypes.c_void_p(int(process._handle))  # type: ignore[attr-defined]
        )
        if not assigned:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return
        self._handle = int(handle)

    @property
    def active(self) -> bool:
        return self._handle is not None

    def terminate(self) -> None:
        if self._handle is None:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.TerminateJobObject(ctypes.c_void_p(self._handle), 1)

    def wait_empty(self, timeout: float) -> bool:
        """Wait until every process in the job has exited on its own; False on timeout."""
        if self._handle is None:
            return True
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.QueryInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
        information = _JobObjectBasicAccountingInformation()
        deadline = time.monotonic() + timeout
        while kernel32.QueryInformationJobObject(
            ctypes.c_void_p(self._handle), 1, ctypes.byref(information), ctypes.sizeof(information), None
        ):
            if information.ActiveProcesses == 0:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return False

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle(ctypes.c_void_p(handle))


def terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
    """Terminate a process tree without invoking a command shell."""

    if os.name != "nt":
        # Every process started by this service has its own session. Kill the
        # group even if its leader exited while a child kept running.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.kill()
        return
    if os.name == "nt":
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/taskkill.exe"
        if taskkill.is_file():
            try:
                subprocess.run(
                    [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    shell=False,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
    if process.poll() is None:
        process.kill()


def _kill(process: subprocess.Popen[bytes], kill_job: WindowsKillJob | None) -> None:
    if kill_job is not None and kill_job.active:
        kill_job.terminate()
    else:
        terminate_process_tree(process)


def iso_timestamp(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, UTC).isoformat()


# ---------------------------------------------------------------------------
# Bounded, blocking runs (run_command, search, git)


def _drain_stream(stream: Any, maximum: int, result: dict[str, Any], key: str,
                  observer: Callable[[str, dict[str, Any]], None] | None = None) -> None:
    kept = bytearray()
    total = 0
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    read = stream.read1 if observer is not None and hasattr(stream, 'read1') else stream.read
    def observe(text: str) -> None:
        if observer is not None and text:
            try:
                observer('output', {'stream': key, 'text': text})
            except Exception:
                pass
    while True:
        chunk = read(65536)
        if not chunk:
            break
        total += len(chunk)
        if observer is not None:
            observe(decoder.decode(chunk))
        if len(kept) < maximum:
            kept.extend(chunk[: maximum - len(kept)])
    if observer is not None:
        observe(decoder.decode(b'', final=True))
    result[key] = (bytes(kept), total)


def run_process_bounded(
    command: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: float,
    maximum_output: int,
    cancel_event: threading.Event | None = None,
    observer: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    def observe(phase: str, value: dict[str, Any]) -> None:
        if observer is not None:
            try:
                observer(phase, value)
            except Exception:
                pass
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelled("Job cancelled before process start")
    process = subprocess.Popen(
        list(command),
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        creationflags=CREATE_NO_WINDOW,
        start_new_session=os.name != "nt",
    )
    kill_job = WindowsKillJob(process)
    observe('started', {})
    assert process.stdout is not None
    assert process.stderr is not None
    drained: dict[str, Any] = {}
    readers = [
        threading.Thread(target=_drain_stream, args=(stream, maximum_output, drained, key, observer),
                         daemon=True)
        for stream, key in ((process.stdout, "stdout"), (process.stderr, "stderr"))
    ]
    for reader in readers:
        reader.start()
    exit_code, timed_out, cancelled = _wait_bounded(process, kill_job, timeout_seconds, cancel_event)
    for reader in readers:
        reader.join(timeout=5)
    stdout_bytes, stdout_total = drained.get("stdout", (b"", 0))
    stderr_bytes, stderr_total = drained.get("stderr", (b"", 0))
    result = {
        "exit_code": exit_code,
        "stdout": stdout_bytes.decode("utf-8", errors="replace"),
        "stderr": stderr_bytes.decode("utf-8", errors="replace"),
        "stdout_truncated": stdout_total > len(stdout_bytes),
        "stderr_truncated": stderr_total > len(stderr_bytes),
        "stdout_bytes_total": stdout_total,
        "stderr_bytes_total": stderr_total,
        "timeout": timed_out,
        "cancelled": cancelled,
    }
    observe('completed', result)
    return result


def _wait_bounded(
    process: subprocess.Popen[bytes], kill_job: WindowsKillJob, timeout_seconds: float,
    cancel_event: threading.Event | None,
) -> tuple[int, bool, bool]:
    timed_out = False
    cancelled = False
    try:
        deadline = time.monotonic() + timeout_seconds
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _kill(process, kill_job)
                exit_code = process.wait(timeout=5)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _kill(process, kill_job)
                exit_code = process.wait(timeout=5)
                break
            try:
                exit_code = process.wait(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
    except subprocess.TimeoutExpired:
        # A stubborn process gets a final hard kill; this path is shared by
        # cancellation and timeout and must never leave a child behind.
        timed_out = timed_out and not cancelled
        _kill(process, kill_job)
        try:
            exit_code = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            exit_code = process.wait(timeout=5)
    finally:
        # KILL_ON_JOB_CLOSE also refuses detached background children after the
        # main process exits normally. Exec commands may not leave daemons behind.
        if os.name != "nt":
            terminate_process_tree(process)
        kill_job.close()
    return exit_code, timed_out, cancelled


# ---------------------------------------------------------------------------
# Managed (background) processes


def process_status(record: _ManagedProcess) -> dict[str, Any]:
    running = record.ended_epoch is None
    if running:
        state = "running"
    elif record.timed_out:
        state = "timed_out"
    elif record.stop_requested:
        state = "stopped"
    else:
        state = "exited"
    ended = record.ended_epoch
    return {
        "process_id": record.process_id,
        "session_id": record.session_id,
        "pid": record.pid,
        "command": record.command,
        "cwd": record.cwd,
        "state": state,
        "running": running,
        "exit_code": record.exit_code if not running else None,
        "timed_out": record.timed_out,
        "stdin_closed": record.stdin_closed,
        "resources_released": record.resources_released,
        "resource_cleanup_error": getattr(record, "resource_cleanup_error", None),
        "output_drain_incomplete": record.output_drain_incomplete,
        "history_expires_at": (
            iso_timestamp(ended + PROCESS_HISTORY_SECONDS)
            if ended is not None and record.owner == "process" else None
        ),
        "started_at": iso_timestamp(record.started_epoch),
        "ended_at": iso_timestamp(ended) if ended is not None else None,
        "runtime_seconds": round((ended or time.time()) - record.started_epoch, 3),
        "max_runtime_seconds": record.max_runtime_seconds,
    }


@dataclass(frozen=True)
class Launch:
    """One already authorized child process to start."""

    process_id: str
    command_key: str
    argv: list[str]
    cwd: Path
    cwd_label: str
    environment: dict[str, str]
    output_limit: int
    max_runtime_seconds: int
    owner: str
    stdin_enabled: bool
    # Called once the record exists, before readers start: attach
    # observation and persistence to it.
    prepare: Callable[[_ManagedProcess], None]
    # Called when Popen itself fails, before the error propagates.
    spawn_failed: Callable[[BaseException], None]
    # Called when setup after Popen fails, before the child is torn down.
    setup_failed: Callable[[BaseException], None]


class ProcessManager:
    """Registry and lifecycle of background processes for one service."""

    def __init__(
        self,
        *,
        persist: Callable[[_ManagedProcess], None],
        report_callback_error: Callable[[_ManagedProcess, BaseException], None],
    ) -> None:
        self._persist = persist
        self._report_callback_error = report_callback_error
        self.records: dict[str, _ManagedProcess] = {}
        self.lock = threading.Lock()
        self.slots = ProcessSlots()
        self._closing = False
        self._expired: dict[str, float] = {}
        # Final status of Agent processes whose runs have been retired.
        self._retired: dict[str, dict[str, Any]] = {}

    # -- admission ---------------------------------------------------------

    def reserve(self) -> object:
        return self.slots.reserve(MAX_MANAGED_PROCESSES)

    def release(self, token: object) -> None:
        self.slots.release(token)

    def close(self) -> None:
        self.slots.close()
        with self.lock:
            self._closing = True

    # -- launch ------------------------------------------------------------

    def launch(self, request: Launch, slot_token: object) -> _ManagedProcess:
        try:
            process = subprocess.Popen(
                request.argv,
                cwd=str(request.cwd),
                env=request.environment,
                # Agent adapters pass the complete prompt as an argument.  Giving
                # Codex/Claude an open pipe here makes them wait forever for
                # additional stdin instead of starting the request.  General
                # command sessions keep the pipe so process_input still works.
                stdin=subprocess.PIPE if request.stdin_enabled else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                creationflags=CREATE_NO_WINDOW,
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            request.spawn_failed(exc)
            raise
        kill_job = None
        record = None
        try:
            kill_job = WindowsKillJob(process)
            record = _ManagedProcess(request.process_id, request.command_key, request.cwd_label,
                process, kill_job, request.output_limit, request.max_runtime_seconds, request.owner)
            request.prepare(record)
            assert process.stdout is not None and process.stderr is not None
            record.reader_threads = [
                threading.Thread(target=_drain_managed_stream,
                    args=(process.stdout, record, "stdout"), daemon=True),
                threading.Thread(target=_drain_managed_stream,
                    args=(process.stderr, record, "stderr"), daemon=True),
            ]
            with self.lock:
                if self._closing:
                    raise RuntimeError("Managed process runtime is shutting down")
                self.records[request.process_id] = record
            for reader in record.reader_threads:
                reader.start()
            threading.Thread(target=self._watch, args=(record, slot_token), daemon=True).start()
        except BaseException as exc:
            request.setup_failed(exc)
            self._abandon(request.process_id, process, kill_job, record)
            raise
        return record

    def _abandon(self, process_id: str, process: subprocess.Popen[bytes],
                 kill_job: WindowsKillJob | None, record: _ManagedProcess | None) -> None:
        _kill(process, kill_job)
        process.wait(timeout=5)
        if kill_job is not None:
            kill_job.close()
        if record is not None:
            for reader in record.reader_threads:
                if reader.ident is not None:
                    reader.join(timeout=5)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        handle = getattr(process, "_handle", None)
        if handle is not None:
            handle.Close()
        with self.lock:
            self.records.pop(process_id, None)
        if record is not None and record.observation is not None:
            record.observation.finished({'exit_code': process.returncode,
                'cancel_requested': True, 'resources_released': True,
                'reason_code': 'launch_setup_failed'})

    # -- watching ----------------------------------------------------------

    def _watch(self, record: _ManagedProcess, slot_token: object) -> None:
        process = record.process
        kill_job = record.kill_job
        exit_code = None
        try:
            exit_code = _wait_managed(record, process, kill_job)
        finally:
            cleanup_error = _release_resources(record, process, kill_job)
            self.slots.release(slot_token)
            self._finish(record, process, exit_code, cleanup_error)

    def _finish(self, record: _ManagedProcess, process: subprocess.Popen[bytes],
                exit_code: int | None, cleanup_error: str | None) -> None:
        observed_code = exit_code if exit_code is not None else process.returncode
        if record.observation is not None:
            record.observation.finished({
                'exit_code': observed_code, 'timeout': record.timed_out,
                'cancel_requested': record.stop_requested,
                'resources_released': cleanup_error is None,
                'output_drain_incomplete': record.output_drain_incomplete,
                'stdout_bytes_total': record.stdout_total, 'stderr_bytes_total': record.stderr_total,
            })
        with record.lock:
            record.exit_code = observed_code
            record.ended_epoch = time.time()
            record.resources_released = cleanup_error is None
            record.resource_cleanup_error = cleanup_error
            callback = record.completion_callback
            record.completion_callback = None
            record.finished.set()
        if callback is not None:
            try:
                callback()
            except Exception as exc:
                self._report_callback_error(record, exc)
        self._persist(record)
        with self.lock:
            self._prune_locked()

    # -- lookup ------------------------------------------------------------

    def _prune_locked(self) -> None:
        now = time.time()
        history = sorted((record for record in self.records.values()
            if record.owner == "process" and record.ended_epoch is not None),
            key=lambda record: record.ended_epoch)
        total_bytes = sum(len(record.stdout) + len(record.stderr) for record in history)
        count = len(history)
        for record in history:
            if (now - record.ended_epoch < PROCESS_HISTORY_SECONDS
                    and count <= MAX_PROCESS_HISTORY and total_bytes <= MAX_PROCESS_HISTORY_BYTES):
                break
            self.records.pop(record.process_id, None)
            self._expired[record.process_id] = now
            count -= 1
            total_bytes -= len(record.stdout) + len(record.stderr)
        self._expired = {
            key: epoch for key, epoch in list(self._expired.items())[-MAX_PROCESS_HISTORY * 2:]
            if now - epoch < PROCESS_HISTORY_SECONDS
        }

    def prune(self) -> None:
        with self.lock:
            self._prune_locked()

    def get(self, process_id: str) -> _ManagedProcess:
        if not isinstance(process_id, str) or not _PROCESS_ID.fullmatch(process_id):
            raise ValueError("process_id is invalid")
        with self.lock:
            self._prune_locked()
            record = self.records.get(process_id)
            expired = process_id in self._expired
        if record is None:
            raise FileNotFoundError("Managed process history expired" if expired
                else "Managed process was not found in this MCP session")
        return record

    def get_public(self, process_id: str) -> _ManagedProcess:
        """A process the generic process tools may control (not an Agent run)."""

        with self.lock:
            retired_agent = process_id in self._retired
        if retired_agent:
            raise PermissionError("Agent run processes are controlled through agent_run (inspect, events, or cancel)")
        record = self.get(process_id)
        if record.owner == "agent_run":
            raise PermissionError(
                "Agent run processes are controlled through agent_run "
                "(inspect, events, or cancel)"
            )
        return record

    def retire(self, process_id: str, final_status: dict[str, Any]) -> None:
        """Forget an Agent process but keep its final status."""

        with self.lock:
            self._retired[process_id] = final_status
            self.records.pop(process_id, None)

    def status(self, process_id: str) -> dict[str, Any]:
        with self.lock:
            final = self._retired.get(process_id)
        if final is not None:
            return dict(final)
        return process_status(self.get(process_id))

    def public_records(self) -> list[_ManagedProcess]:
        with self.lock:
            self._prune_locked()
            return [record for record in self.records.values() if record.owner == "process"]

    def output(self, process_id: str, stream: str, maximum: int, after: int) -> dict[str, Any]:
        record = self.get(process_id)
        return {
            **process_status(record),
            **record.snapshot_output(stream, maximum, after),
            "stream": stream,
            "max_bytes": maximum,
            "after_bytes": after,
        }

    # -- stopping ----------------------------------------------------------

    def stop(self, process_id: str, force: bool = False) -> dict[str, Any]:
        with self.lock:
            final = self._retired.get(process_id)
        if final is not None:
            return {**final, "already_exited": True}
        record = self.get(process_id)
        with record.resource_lock:
            process = record.process
            if process is None or process.poll() is not None:
                already_exited = True
            else:
                already_exited = False
                if not record.stop_requested and record.observation is not None:
                    record.observation.cancel_requested()
                record.stop_requested = True
                _stop_running(record, process, force)
        record.finished.wait(timeout=2)
        self._persist(record)
        return {**process_status(record), "already_exited": already_exited}

    def stop_all(self) -> None:
        with self.lock:
            ids = [
                process_id
                for process_id, record in self.records.items()
                if not record.resources_released
            ]
        for process_id in ids:
            try:
                self.stop(process_id, force=True)
            except Exception:
                pass


def _stop_running(record: _ManagedProcess, process: subprocess.Popen[bytes], force: bool) -> None:
    if force and record.kill_job.active:
        record.kill_job.terminate()
    else:
        try:
            process.terminate()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            _kill(process, record.kill_job)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        terminate_process_tree(process)


def _wait_managed(record: _ManagedProcess, process: subprocess.Popen[bytes],
                  kill_job: WindowsKillJob) -> int:
    try:
        return process.wait(timeout=record.max_runtime_seconds)
    except subprocess.TimeoutExpired:
        record.timed_out = True
        if record.observation is not None:
            record.observation.cancel_requested('timeout')
        _kill(process, kill_job)
        try:
            return process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            return process.wait(timeout=5)


def _release_resources(record: _ManagedProcess, process: subprocess.Popen[bytes],
                       kill_job: WindowsKillJob) -> str | None:
    """Close the child's job, pipes, readers and handle; return a failure type."""

    try:
        with record.resource_lock:
            if os.name != "nt":
                terminate_process_tree(process)
            kill_job.close()
            with record.stdin_lock:
                if process.stdin is not None:
                    try:
                        process.stdin.close()
                    except OSError:
                        pass
                record.stdin_closed = True
            drain_deadline = time.monotonic() + 2
            for reader in record.reader_threads:
                reader.join(timeout=max(0, drain_deadline - time.monotonic()))
            if any(reader.is_alive() for reader in record.reader_threads):
                record.output_drain_incomplete = True
                record.reader_stop.set()
                for reader in record.reader_threads:
                    reader.join(timeout=1)
            # Readers own and close the pipes after draining. Terminating
            # the child tree prevents a detached child retaining a writer.
            for stream in (process.stdout, process.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
            handle = getattr(process, "_handle", None)
            if handle is not None:
                handle.Close()
            record.process = None
            record.kill_job = None
            record.reader_threads.clear()
        return None
    except Exception as exc:
        _force_release(record, process, kill_job)
        return type(exc).__name__


def _force_release(record: _ManagedProcess, process: subprocess.Popen[bytes],
                   kill_job: WindowsKillJob) -> None:
    # One failed cleanup operation must not abandon the remaining
    # pipes/readers/handle. The caller preserves the error in the status.
    record.output_drain_incomplete = True
    record.reader_stop.set()
    for reader in record.reader_threads:
        reader.join(timeout=1)
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
    record.stdin_closed = True
    try:
        kill_job.close()
    except Exception:
        pass
    handle = getattr(process, "_handle", None)
    if handle is not None:
        try:
            handle.Close()
        except Exception:
            pass
    record.process = None
    record.kill_job = None
    record.reader_threads.clear()
