"""Store-wide upkeep: sealing abandoned writers, usage, warnings and opt-in clean-up."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tiancheng_mcp.execution_config import CaptureSettings
from tiancheng_mcp.execution_events import EventSink
from tiancheng_mcp.execution_layout import LEGACY, RETIRED, RUNS, new_id, producers
from tiancheng_mcp.execution_maintenance import maintain, read_usage
from tiancheng_mcp.execution_paths import FileLock, private_directory
from tiancheng_mcp.execution_query import ExecutionQuery
from tiancheng_mcp.execution_store import ExecutionStore
from tiancheng_mcp.execution_supervisor import SupervisorObserver

_CRASH = '''import os, sys, time
from pathlib import Path
from tiancheng_mcp.execution_store import ExecutionStore
s = ExecutionStore(Path(sys.argv[1]), producer_origin='supervisor')
while s.health()['synced_seq'] < s.health()['observed_seq']: time.sleep(0.01)
print(s.run_id, s.producer_id, flush=True)
os._exit(0)
'''


def crashed_run(root: Path) -> tuple[str, str]:
    out = subprocess.run([sys.executable, '-c', _CRASH, str(root)], capture_output=True, text=True,
                         check=True, timeout=60).stdout.split()
    return out[0], out[1]


def cover(path: Path) -> dict:
    return json.loads(path.read_bytes())


def ended_run(root: Path) -> ExecutionStore:
    store = ExecutionStore(root, producer_origin='supervisor')
    store.end_run('stopped'); store.close()
    return store


def test_abandoned_writers_are_sealed_and_live_ones_are_left_alone(tmp_path):
    root = tmp_path / 'records'
    live = ExecutionStore(root, producer_origin='supervisor')
    run_id, producer_id = crashed_run(root)
    try:
        report = maintain(root, CaptureSettings(), current_run=live.run_id)
        attempt = cover(root / RUNS / run_id / producer_id / 'manifest.json')
        run = cover(root / RUNS / run_id / 'run.json')
        assert attempt['closed'] and attempt['closed_by'] == 'sweeper' and attempt['health']['shutdown_incomplete']
        assert run['closed'] and run['end_reason'] == 'abandoned'
        assert not cover(live.directory / 'manifest.json')['closed']
        assert not cover(live.directory.parent / 'run.json')['closed']
        assert (report['sealed'], report['runs'], report['attempts']) == (2, 2, 2)
        assert report['total_bytes'] > 0 and report['warnings'] == [] and read_usage(root) == report
        assert maintain(root, CaptureSettings())['sealed'] == 0  # idempotent
    finally:
        live.close()


def test_only_one_process_maintains_at_a_time(tmp_path):
    root = private_directory(tmp_path / 'records')
    with FileLock(root / 'maintenance.lock'):
        assert maintain(root, CaptureSettings()) is None


def test_over_threshold_warns_and_deletes_nothing_by_default(tmp_path):
    root = tmp_path / 'records'
    for _ in range(3):
        ended_run(root)
    report = maintain(root, CaptureSettings(warn_total_mib=0))
    assert report['warnings'] == ['storage_over_threshold'] and report['retired'] == 0
    assert len(list((root / RUNS).iterdir())) == 3


def test_opt_in_cleanup_retires_ended_runs_first_and_deletes_them_on_the_next_pass(tmp_path):
    root = tmp_path / 'records'
    ended = [ended_run(root) for _ in range(2)]
    legacy = private_directory(private_directory(root / LEGACY, root) / new_id(), root)
    current = ExecutionStore(root, producer_origin='supervisor')
    other_live = ExecutionStore(root, producer_origin='mcp')
    settings = CaptureSettings(warn_total_mib=0, auto_cleanup=True)
    try:
        first = maintain(root, settings, current_run=current.run_id)
        assert first['retired'] == 2 and first['deleted'] == 0
        assert sorted(p.name for p in (root / RUNS).iterdir() if p.name.startswith(RETIRED)) == \
            sorted(RETIRED + s.run_id for s in ended)
        assert producers(root)[1] == 0  # readers do not count retired folders as unexpected
        retention = ExecutionQuery(root).retention()  # announced before the records went away
        assert retention['generation'] == 1 and retention['removed_segments_total'] >= 2
        newest = max(cover(root / RUNS / (RETIRED + s.run_id) / 'run.json')['closed_at'] for s in ended)
        assert retention['last_evicted_at'] == datetime.fromisoformat(newest).timestamp()
        assert set(producers(root)[0]) == {current.producer_id, other_live.producer_id, legacy.name}
        second = maintain(root, settings, current_run=current.run_id)
        assert second['deleted'] == 2 and second['retired'] == 0
        assert {p.name for p in (root / RUNS).iterdir()} == {current.run_id, other_live.run_id}
        assert legacy.is_dir()  # legacy records are never deleted
    finally:
        current.close(); other_live.close()


def test_cleanup_skips_a_run_whose_owner_died_while_a_joined_writer_lives(tmp_path):
    root = tmp_path / 'records'
    run_id, _ = crashed_run(root)
    joined = ExecutionStore(root, producer_origin='mcp', run_id=run_id)
    assert joined.run_id == run_id and joined.health()['storage_available']
    settings = CaptureSettings(warn_total_mib=0, auto_cleanup=True)
    try:
        report = maintain(root, settings)
        assert cover(root / RUNS / run_id / 'run.json')['closed']  # owner sealed as abandoned
        assert report['retired'] == 0 and (root / RUNS / run_id).is_dir()
        assert not (root / 'retention.json').exists()  # readers are not told records went away
        assert not cover(joined.directory / 'manifest.json')['closed']
    finally:
        joined.close()
    assert maintain(root, settings)['retired'] == 1  # once the writer is gone it may go


@pytest.mark.skipif(os.name != 'nt', reason='Native Windows junctions')
def test_a_junctioned_run_is_reported_and_never_followed(tmp_path):
    root = tmp_path / 'records'
    ended_run(root)
    outside = private_directory(tmp_path / 'outside')
    (outside / 'keep.txt').write_bytes(b'x')
    junction = root / RUNS / new_id()
    subprocess.run(['cmd', '/c', 'mklink', '/J', str(junction), str(outside)], check=True, capture_output=True)
    try:
        report = maintain(root, CaptureSettings(warn_total_mib=0, auto_cleanup=True))
        assert report['unsafe'] == 1 and 'unsafe_record_folders' in report['warnings']
        assert (outside / 'keep.txt').exists()
    finally:
        os.rmdir(junction)


def test_window_close_is_recorded_as_its_own_end_reason_and_storage_warnings_are_events(tmp_path):
    store = ExecutionStore(tmp_path / 'records', producer_origin='supervisor')
    observer = SupervisorObserver(store, 'p')
    observer.storage({'warnings': ['storage_over_threshold'], 'total_bytes': 5, 'unsafe': 0})
    observer.finished('window_closed'); observer.close()
    assert cover(store.directory.parent / 'run.json')['end_reason'] == 'window_closed'
    events = [json.loads(line) for line in (store.directory / 'summary-000001.jsonl').read_text('utf-8').splitlines()]
    warning = next(e for e in events if e['kind'] == 'integrity')
    assert warning['result'] == {'reason_code': 'storage_over_threshold', 'bytes': 5, 'count': 0,
                                 'scope': 'record_storage'}
    assert events[-2]['operation_outcome'] == 'cancelled'
