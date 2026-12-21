"""Idle cost, run isolation, concurrency and safety of the execution record writer."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from tiancheng_mcp import execution_store
from tiancheng_mcp.execution_events import EventSink
from tiancheng_mcp.execution_layout import RUNS, new_id, run_from_environment
from tiancheng_mcp.execution_paths import checked_path, private_directory, producer_live, validate_private
from tiancheng_mcp.execution_query import ExecutionQuery
from tiancheng_mcp.execution_store import ExecutionStore, StoreLimits
from record_paths import producer_dir, producer_dirs


def call(sink):
    c = sink.begin_invocation('run_command')
    assert sink.emit(c, 'process', 'started') == 'accepted'
    assert sink.emit(c, 'tool', 'completed', {'exit_code': 0}, invocation_outcome='returned',
                     operation_outcome='succeeded') == 'accepted'
    return c


def settle(store, timeout=10):
    """Wait until every event is synced and the manifest reflects it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        h = store.health()
        if h['synced_seq'] == h['observed_seq'] and not store._metadata_due():
            return
        time.sleep(0.01)
    raise AssertionError(store.health())


class Counts:
    def __init__(self, monkeypatch):
        self.manifest = self.fsync = 0
        atomic, fsync = execution_store.atomic_json, os.fsync

        def counted_atomic(path, payload):
            self.manifest += path.name == 'manifest.json'
            return atomic(path, payload)

        def counted_fsync(fd):
            self.fsync += 1
            return fsync(fd)
        monkeypatch.setattr(execution_store, 'atomic_json', counted_atomic)
        monkeypatch.setattr(os, 'fsync', counted_fsync)


def test_idle_writer_writes_nothing(tmp_path, monkeypatch):
    store = ExecutionStore(tmp_path / 'records', limits=StoreLimits(sync_seconds=0.02))
    call(EventSink(store)); settle(store)
    counts = Counts(monkeypatch)
    time.sleep(0.6)  # about 30 sync ticks
    assert (counts.manifest, counts.fsync) == (0, 0)
    assert store.close() == 'drained'
    manifest = json.loads((store.directory / 'manifest.json').read_bytes())
    assert manifest['closed'] and manifest['health']['synced_seq'] == store.health()['synced_seq']


def test_changed_health_and_new_events_still_publish_promptly(tmp_path, monkeypatch):
    store = ExecutionStore(tmp_path / 'records', limits=StoreLimits(sync_seconds=0.02))
    sink = EventSink(store); call(sink); settle(store)
    counts = Counts(monkeypatch)
    store.note_failure('OSError')  # health only, no new event
    settle(store, 2)
    assert counts.manifest == 1
    manifest = json.loads((store.directory / 'manifest.json').read_bytes())
    assert manifest['health']['write_failure_count'] == 1
    before = store.health()['synced_seq']
    call(sink); settle(store, 2)
    manifest = json.loads((store.directory / 'manifest.json').read_bytes())
    synced = store.health()['synced_seq']
    assert synced > before and manifest['health']['synced_seq'] == synced and counts.fsync > 0
    store.close()


def test_unchanged_manifest_is_still_refreshed_at_the_maintenance_interval(tmp_path, monkeypatch):
    limits = StoreLimits(sync_seconds=0.02, manifest_refresh_seconds=0.2)
    store = ExecutionStore(tmp_path / 'records', limits=limits)
    call(EventSink(store)); settle(store)
    counts = Counts(monkeypatch)
    begin = time.monotonic()
    while counts.manifest < 2 and time.monotonic() - begin < 10:
        time.sleep(0.01)
    elapsed = time.monotonic() - begin
    assert 2 <= counts.manifest <= elapsed / 0.2 + 1  # per refresh interval, not per 20 ms tick
    store.close()


def test_writer_never_lists_or_reads_other_runs(tmp_path, monkeypatch):
    root = tmp_path / 'records'
    for _ in range(5):
        other = ExecutionStore(root); call(EventSink(other)); settle(other); other.close()
    others = {p.parent for p in producer_dirs(root)}
    touched = []
    scandir, iterdir, lstat, opener = os.scandir, Path.iterdir, Path.lstat, Path.open

    def note(path):
        path = Path(path)
        if any(path == run or run in path.parents for run in others):
            touched.append(path)
    monkeypatch.setattr(os, 'scandir', lambda path='.': (note(path), scandir(path))[1])
    monkeypatch.setattr(Path, 'iterdir', lambda self: (note(self), iterdir(self))[1])
    monkeypatch.setattr(Path, 'lstat', lambda self: (note(self), lstat(self))[1])
    monkeypatch.setattr(Path, 'open', lambda self, *a, **k: (note(self), opener(self, *a, **k))[1])
    store = ExecutionStore(root, limits=StoreLimits(segment_bytes=1400, sync_seconds=0.02))
    sink = EventSink(store)
    for _ in range(8):  # several rotations
        call(sink)
    settle(store)
    assert store.close() == 'drained'
    monkeypatch.undo()
    assert len(list(store.directory.glob('summary-*.jsonl'))) > 1
    assert store.directory.parent not in others and not touched, touched


def test_a_second_process_joins_the_run_and_only_its_owner_closes_it(tmp_path):
    root = tmp_path / 'records'
    owner = ExecutionStore(root, producer_origin='supervisor')
    run = owner.directory.parent
    attempts = []
    for _ in range(2):  # an MCP restart is a new attempt inside the same run
        attempt = ExecutionStore(root, producer_origin='mcp', run_id=owner.run_id)
        call(EventSink(attempt)); settle(attempt); assert attempt.close() == 'drained'
        attempts.append(attempt)
    assert {a.directory.parent for a in attempts} == {run}
    cover = json.loads((run / 'run.json').read_bytes())
    assert cover['owner_producer_id'] == owner.producer_id and not cover['closed']  # attempts never close it
    owner.end_run('completed'); owner.close()
    cover = json.loads((run / 'run.json').read_bytes())
    assert cover['closed'] and cover['end_reason'] == 'completed'
    assert {p.name for p in producer_dirs(root)} == {owner.producer_id, *(a.producer_id for a in attempts)}
    assert ExecutionQuery(root).page(limit=50)['items']


@pytest.mark.parametrize('requested', ['missing', 'closed'])
def test_an_unusable_run_to_join_falls_back_to_a_run_of_its_own(tmp_path, requested):
    root = tmp_path / 'records'
    run_id = new_id()
    if requested == 'closed':
        owner = ExecutionStore(root, producer_origin='supervisor'); owner.close()
        run_id = owner.run_id
    store = ExecutionStore(root, producer_origin='mcp', run_id=run_id)
    try:
        assert store.run_id != run_id and store.directory.parent.name == store.run_id
        manifest = json.loads((store.directory / 'manifest.json').read_bytes())
        assert manifest['run_join_failed']
    finally:
        store.close()


def test_run_identifier_from_the_environment_is_validated():
    good = new_id()
    assert run_from_environment({'TIANCHENG_RUN_ID': good}) == good
    for bad in ('', '..', 'A' * 32, good + '0', '../' + good[3:]):
        assert run_from_environment({'TIANCHENG_RUN_ID': bad}) is None


@pytest.mark.skipif(os.name != 'nt', reason='Native Windows junctions and ACLs')
def test_joining_never_follows_a_junction_and_broad_acls_are_rejected(tmp_path):
    root = tmp_path / 'records'
    ExecutionStore(root).close()
    outside = private_directory(tmp_path / 'outside')
    run_id = new_id()
    junction = root / RUNS / run_id
    subprocess.run(['cmd', '/c', 'mklink', '/J', str(junction), str(outside)], check=True, capture_output=True)
    store = ExecutionStore(root, producer_origin='mcp', run_id=run_id)
    try:
        assert store.run_id != run_id and not list(outside.iterdir())
        broad = store.directory / 'summary-999999.jsonl'
        broad.write_bytes(b'')
        subprocess.run(['icacls', str(broad), '/grant', '*S-1-1-0:R'], check=True, capture_output=True)
        with pytest.raises(PermissionError):
            validate_private(broad, trusted=store.directory)
    finally:
        store.close()
        os.rmdir(junction)


def test_trusted_ancestor_must_contain_the_path(tmp_path):
    a = private_directory(tmp_path / 'a')
    b = private_directory(tmp_path / 'b')
    with pytest.raises(PermissionError):
        checked_path(b / 'x', trusted=a)
    with pytest.raises(PermissionError):
        checked_path(a, trusted=a)


_WORKER = '''import json, sys, time
from pathlib import Path
from tiancheng_mcp.execution_store import ExecutionStore, StoreLimits
from tiancheng_mcp.execution_events import EventSink
s = ExecutionStore(Path(sys.argv[1]), limits=StoreLimits(segment_bytes=4096, sync_seconds=0.05))
e = EventSink(s)
for _ in range(int(sys.argv[2])):
    c = e.begin_invocation('run_command'); e.emit(c, 'process', 'started')
    e.emit(c, 'tool', 'completed', {'exit_code': 0}, invocation_outcome='returned', operation_outcome='succeeded')
    time.sleep(0.005)
deadline = time.monotonic() + 60  # close() drains for at most 2 s; four racing writers on a slow runner need longer
while s.health()['synced_seq'] < s.health()['observed_seq'] and time.monotonic() < deadline: time.sleep(0.01)
if sys.argv[3] == 'crash':
    import os; os._exit(0)
state = s.close()
print(json.dumps({'id': s.producer_id, 'close': state, 'health': s.health()}))
'''


def test_concurrent_processes_from_a_cold_root_write_without_loss_or_duplicates(tmp_path):
    root = tmp_path / 'records'  # not created yet: first creation races too
    procs = [subprocess.Popen([sys.executable, '-c', _WORKER, str(root), '60', mode],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for mode in ('close', 'close', 'close', 'crash')]
    outputs = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), [o[1] for o in outputs]
    reports = [json.loads(out) for out, _ in outputs if out.strip()]
    assert len(reports) == 3
    for report in reports:
        h = report['health']
        assert report['close'] == 'drained', h
        assert (h['write_failure_count'], h['dropped_summary']) == (0, 0), h
        seqs = []
        for segment in sorted(producer_dir(root, report['id']).glob('summary-*.jsonl')):
            seqs += [json.loads(line)['seq'] for line in segment.read_text(encoding='utf-8').splitlines()]
        assert sorted(seqs) == list(range(1, h['observed_seq'] + 1))  # no gap, no duplicate
    after = ExecutionStore(root, limits=StoreLimits(sync_seconds=0.02)); call(EventSink(after)); settle(after)
    assert after.close() == 'drained'
    assert ExecutionQuery(root).page(limit=500)['items']
    unclosed = [d for d in producer_dirs(root)
                if not json.loads((d / 'manifest.json').read_bytes()).get('closed') and producer_live(d) is False]
    assert len(unclosed) == 1  # the crashed one, kept as an 'unclosed' quality marker
