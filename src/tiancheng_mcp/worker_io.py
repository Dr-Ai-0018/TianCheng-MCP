"""Single-owner pipe communication with cancellation and deterministic reaping."""
from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable


def communicate_worker(child: subprocess.Popen, data: bytes, check: Callable[[], None]):
    completed = threading.Event()
    result = None
    error = None
    transfer = None

    def communicate():
        nonlocal result, error
        try:
            # Retrying timed-out communicate(input=None) can strand POSIX stdin.
            result = child.communicate(input=data)
        except BaseException as exc:
            error = exc
        finally:
            completed.set()

    try:
        check()
        transfer = threading.Thread(target=communicate, name='tiancheng-worker-io')
        transfer.start()
        while not completed.wait(timeout=.05):
            check()
        check()
        transfer.join()
        if error is not None:
            raise error
        return result
    finally:
        if child.poll() is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        if transfer is not None and transfer.ident is not None:
            transfer.join()
        child.wait()
        for stream in (child.stdin, child.stdout, child.stderr):
            if stream is not None:
                stream.close()
