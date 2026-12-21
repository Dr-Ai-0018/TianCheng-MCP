"""Fork an agy conversation through agy's own ACP server.

agy's print mode has no fork flag, but ``agy acp`` (1.5.23+) speaks the Agent
Client Protocol over stdio (newline-delimited JSON-RPC) and supports
``session/fork``: after ``initialize``, ``session/fork`` {sessionId, cwd,
mcpServers} returns a new ``sessionId`` holding a copy of the conversation; the
original is untouched. A missing id answers error -32002 "Session not found".

The ACP process lives only for these two requests, in the run's working
directory and with the run's environment, and is killed with its children
afterwards. The fork's turn then runs in print mode with ``--conversation``.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from typing import Mapping, Sequence

from .agent_adapters import NATIVE_SESSION_ID
from .process_manager import WindowsKillJob, terminate_process_tree

FORK_TIMEOUT_SECONDS = 60.0
MAX_LINE_BYTES = 1024 * 1024
NOT_FOUND = -32002
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _request(request_id: int, method: str, params: dict) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
                       separators=(",", ":")) + "\n").encode("utf-8")


def _read_lines(stream, lines: "queue.Queue[bytes | None]") -> None:
    try:
        for line in iter(lambda: stream.readline(MAX_LINE_BYTES + 1), b""):
            lines.put(line)
    except (OSError, ValueError):
        pass
    finally:
        lines.put(None)


def _response(lines: "queue.Queue[bytes | None]", request_id: int, deadline: float) -> dict:
    """The response to ``request_id``; notifications and other traffic are skipped."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("agy did not answer the fork request in time")
        try:
            line = lines.get(timeout=remaining)
        except queue.Empty:
            continue
        if line is None:
            raise RuntimeError("agy acp exited before answering the fork request")
        if len(line) > MAX_LINE_BYTES:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and message.get("id") == request_id and "method" not in message:
            return message


def _result(message: dict, what: str) -> dict:
    error = message.get("error")
    if isinstance(error, dict):
        if error.get("code") == NOT_FOUND:
            raise ValueError("agy has no conversation with the bound native session id")
        raise RuntimeError(f"agy refused {what} (code {error.get('code')})")
    result = message.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"agy returned no result for {what}")
    return result


def acp_fork(prefix: Sequence[str], native_id: str, *, cwd: str,
             environment: Mapping[str, str] | None,
             timeout: float = FORK_TIMEOUT_SECONDS) -> str:
    """Copy agy conversation ``native_id`` and return the new conversation's id."""
    if not isinstance(native_id, str) or not NATIVE_SESSION_ID.fullmatch(native_id):
        raise ValueError("fork requires a bound native session id")
    process = subprocess.Popen(
        [*prefix, "acp"], cwd=cwd, env=None if environment is None else dict(environment),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        shell=False, creationflags=_NO_WINDOW if os.name == "nt" else 0,
        start_new_session=os.name != "nt")
    kill_job = WindowsKillJob(process)
    lines: "queue.Queue[bytes | None]" = queue.Queue()
    threading.Thread(target=_read_lines, args=(process.stdout, lines), daemon=True).start()
    deadline = time.monotonic() + timeout
    try:
        process.stdin.write(_request(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}}))
        process.stdin.flush()
        _result(_response(lines, 1, deadline), "initialize")
        process.stdin.write(_request(2, "session/fork", {"sessionId": native_id, "cwd": cwd, "mcpServers": []}))
        process.stdin.flush()
        new_id = _result(_response(lines, 2, deadline), "session/fork").get("sessionId")
    except OSError as exc:
        raise RuntimeError("agy acp stopped while forking") from exc
    finally:
        if kill_job.active:
            kill_job.terminate()
        else:
            terminate_process_tree(process)
        for stream in (process.stdin, process.stdout):
            try:
                stream.close()
            except OSError:
                pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    if not isinstance(new_id, str) or not NATIVE_SESSION_ID.fullmatch(new_id) or new_id == native_id:
        raise RuntimeError("agy returned an invalid forked conversation id")
    return new_id
