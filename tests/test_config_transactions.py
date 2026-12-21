import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from tiancheng_mcp import environment_admin, execution_paths
from tiancheng_mcp.environment_admin import update_local_transaction


def test_shared_launcher_transaction_merges_serial_writers(tmp_path, monkeypatch):
    local = tmp_path / "launcher.local.json"
    local.write_text(json.dumps({"workspace": str(tmp_path / "workspace")}), encoding="utf-8")
    (tmp_path / "workspace").mkdir()
    entered = threading.Event()
    release = threading.Event()
    waiting = threading.Event()
    second_done = threading.Event()

    def lock_wait(seconds):
        waiting.set()  # FileLock has encountered real OS lock contention.
        time.sleep(seconds)

    monkeypatch.setattr(execution_paths, "time", SimpleNamespace(monotonic=time.monotonic, sleep=lock_wait))

    def first(current):
        current["media"] = {"images": False}
        entered.set()
        assert release.wait(10)
        return current

    def second(current):
        current["persistence"] = {"enabled": True}
        return current

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(
            update_local_transaction,
            local,
            tmp_path / "workspace",
            first,
            backup_suffix=".first.bak",
            action="first",
        )
        try:
            assert entered.wait(10)
            second_future = pool.submit(
                update_local_transaction,
                local,
                tmp_path / "workspace",
                second,
                backup_suffix=".second.bak",
                action="second",
            )
            second_future.add_done_callback(lambda _: second_done.set())
            assert waiting.wait(10)
            # A transaction can spend more than 250 ms on durable backups and
            # receipts. Keep its lock held beyond the old generic timeout.
            assert not second_done.wait(0.4), "the second writer stopped waiting before the first committed"
        finally:
            release.set()
        first_future.result(timeout=10)
        second_future.result(timeout=10)

    saved = json.loads(local.read_text(encoding="utf-8"))
    assert saved["media"] == {"images": False}
    assert saved["persistence"] == {"enabled": True}
    assert json.loads((tmp_path / "launcher.local.json.second.bak").read_text())["media"] == {"images": False}


def test_config_lock_timeout_leaves_config_and_audit_unchanged(tmp_path, monkeypatch):
    local = tmp_path / "launcher.local.json"
    before = b'{"customSetting": true}\n'
    local.write_bytes(before)
    history = execution_paths.private_directory(tmp_path / ".runtime-config-history")
    lock = execution_paths.FileLock(history / "config.lock").acquire()
    transformed = []
    # Exercise the real OS lock with a short budget instead of waiting 5 s.
    monkeypatch.setattr(environment_admin, "_CONFIG_LOCK_TIMEOUT", 0.05)
    try:
        with pytest.raises(BlockingIOError):
            update_local_transaction(local, None, lambda current: transformed.append(current),
                                     backup_suffix=".blocked.bak", action="blocked")
        assert not transformed
        assert local.read_bytes() == before
        assert not (tmp_path / "launcher.local.json.blocked.bak").exists()
        assert {path.name for path in history.iterdir()} == {"config.lock"}
    finally:
        lock.release()

    # A timed-out attempt must not leave an extra lock held.
    updated, receipt = update_local_transaction(local, None, lambda current: {**current, "next": True},
                                                backup_suffix=".after.bak", action="after")
    assert updated == {"customSetting": True, "next": True}
    assert json.loads((history / f"{receipt}.receipt.json").read_text())["state"] == "committed"
