"""Today's request counts: complete or null with a reason (C2-4b-2 §2.3, §2.4)."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
import time

import pytest

from tiancheng_mcp.control_api import request_index as index_module
from tiancheng_mcp import execution_store as store_module
from tiancheng_mcp.control_api import schemas
from tiancheng_mcp.control_api.read_model import ReadModel
from tiancheng_mcp.execution_events import EventSink
from tiancheng_mcp.execution_paths import atomic_json
from tiancheng_mcp.execution_store import ExecutionStore, StoreLimits, encoded
from tiancheng_mcp.runtime_state import PersistenceSettings, RuntimeStore
from test_request_index_derive import HEALTHY, Facts
from test_request_merge import configure, install, record_calls, settled  # noqa: F401  (install is a fixture)
from record_paths import producer_dir, producer_dirs

NOW = 2_000_000_000.0


@pytest.fixture
def f():
    facts = Facts()
    facts.index.clock = facts.index.phases.clock = lambda: NOW
    return facts


def gap(f):
    return f.index._gap_through(f.db)


# ------------------------------------------------------------ gap evidence


def test_no_gap_without_evidence(f):
    assert gap(f) is None


@pytest.mark.parametrize('change', [
    {'health': {**HEALTHY, 'dropped_summary': 2}},
    {'health': {**HEALTHY, 'write_failure_count': 1}},
    {'health': {}},
    {'read_issue': 1},
    {'listing': '{}'},
])
def test_a_gap_of_an_open_producer_reaches_now(f, change):
    f.producer('p1', **change)
    assert gap(f) == NOW


def test_a_gap_of_a_closed_producer_ends_when_it_closed(f):
    f.producer('p1', live=0, closed=1, health={**HEALTHY, 'dropped_summary': 1})
    assert gap(f) == NOW  # the close time was not read
    f.db.execute('UPDATE producers SET closed_at=?', (NOW - 86400,))
    assert gap(f) == NOW - 86400


def test_a_recorded_loss_is_a_gap(f):
    f.db.execute("INSERT INTO losses VALUES('p1', 9, 'summary-1', 3, 4, 2)")
    assert gap(f) == NOW


def test_a_partial_call_reaches_its_last_kept_event(f):
    f.fact('a' * 32, 'tool', 'started')
    last = f.fact('a' * 32, 'tool', 'completed', outcome='succeeded')
    f.derive('a' * 32)
    assert gap(f) == datetime.fromisoformat(last.replace('Z', '+00:00')).timestamp()


def segment(f, name, *, mtime, final):
    f.db.execute('INSERT INTO segments(producer_id, name, mtime_listed, final) VALUES(?,?,?,?)',
                 ('p1', name, mtime, final))


def retention(generation, total, at=NOW - 60):
    return {'generation': generation, 'removed_segments_total': total, 'last_evicted_at': at}


SEEN = retention(2, 2)


def test_an_unchanged_report_leaves_no_gap(f):
    f.index._retention_evicted(f.db, SEEN, SEEN)
    f.index._retention_evicted(f.db, SEEN, retention(0, 0))
    assert gap(f) is None


@pytest.mark.parametrize('seen', [SEEN, None], ids=['next', 'first'])
def test_a_removal_is_bounded_by_when_the_newest_removed_run_ended_or_now(f, seen):
    # The maintenance pass removes whole runs; it names no files, only that time.
    report = retention(3, 5)
    f.index._retention_evicted(f.db, seen, report)
    assert gap(f) == NOW - 60
    f.index._retention_evicted(f.db, seen, {**report, 'last_evicted_at': None})
    assert gap(f) == NOW


def test_a_report_found_mid_round_records_its_eviction(f):
    index_module._set(f.db, 'epoch', 0)
    index_module._set(f.db, 'retention_seen', retention(0, 0))
    f.index._mark_pending(f.db, retention(1, 1))
    assert gap(f) == NOW - 60 and index_module._get(f.db, 'retention_seen')['generation'] == 1


@pytest.mark.parametrize('final, expected', [(0, NOW), (1, NOW - 40 * 86400)])
def test_a_segment_gone_before_its_report_is_bounded_by_its_sealed_time_or_now(f, final, expected):
    report = retention(2, 2, at=NOW - 30 * 86400)  # an older eviction says nothing of this one
    listing = {'names': [], 'retention': report, 'epoch': 0, 'done': 0, 'stats': {}}
    f.producer('p1', listing=json.dumps(listing))
    segment(f, 'summary-000001.jsonl', mtime=NOW - 40 * 86400, final=final)
    producer = f.db.execute("SELECT * FROM producers WHERE producer_id='p1'").fetchone()
    f.index.phases._diff(f.db, producer, report, None)()
    assert gap(f) == expected


def test_evicted_through_never_moves_back(f):
    f.index._evicted(f.db, NOW - 10)
    f.index._evicted(f.db, NOW - 3600)
    assert gap(f) == NOW - 10


def test_a_call_today_waiting_on_a_reused_job_is_unknown_with_any_gap(f):
    # The creator and its producer ended before today; its job end may be the lost event.
    f.producer('p1', live=0, closed=1, health={**HEALTHY, 'dropped_summary': 1})
    f.received('x1')
    f.fact('x1', 'job', 'queued', job='J')
    f.fact('x1', 'tool', 'handoff')
    since = index_module._epoch(f.received('x2', op='op-x2'))
    f.db.execute('UPDATE producers SET closed_at=?', (since - 1,))
    f.fact('x2', 'job', 'reused', op='op-x1', origin='x1', job='J')
    f.fact('x2', 'tool', 'response_delivered', op='op-x1', origin='x1')
    f.derive('x1', 'x2')

    def today():
        view = {'gap_through': gap(f), 'calls': [f.call('x1'), f.call('x2')]}
        chosen = {'today': [], 'call_visible': lambda invocation: True}
        result = ReadModel._counts(since, None, None, [], view, {}, chosen, NOW)
        return result['requests'], result['failed'], result['reason']

    assert gap(f) == since - 1 and f.call('x2')['state'] == 'outcome_unknown'
    assert today() == (None, None, 'execution_records_incomplete')
    f.fact('x1', 'job', 'completed', job='J', outcome='failed')  # a recorded end settles it
    f.derive('x1')
    assert today() == (1, 1, None)


# ------------------------------------------------------------ dashboard


def dashboard(model):
    settled(model)
    data = model.dashboard(model.snapshot())
    assert schemas.validate('Dashboard', data) == []
    return data['stats']


def counts(stats):
    return stats['requests'], stats['failed'], stats['requests_reason'], stats['failed_reason']


def test_complete_records_are_counted(install):
    record_calls(install, count=3)
    assert counts(dashboard(configure(install))) == (3, 0, None, None)


def _manifest(install, **changes):
    [path] = (p / 'manifest.json' for p in producer_dirs(install['records']))
    manifest = json.loads(path.read_text(encoding='utf-8'))
    manifest['health'].update(changes.pop('health', {}))
    manifest.update(changes)
    atomic_json(path, encoded(manifest))


def test_a_loss_only_the_manifest_health_records_makes_today_unknown(install):
    # A whole call can vanish with its events: the index then has no row for it.
    record_calls(install, count=2)
    _manifest(install, health={'dropped_summary': 4})
    assert counts(dashboard(configure(install))) == (None, None, 'execution_records_incomplete',
                                                     'execution_records_incomplete')


def test_a_loss_of_a_producer_closed_before_today_does_not_touch_today(install, monkeypatch):
    day = time.localtime()
    midnight = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, 0, 0, 0, 0, 0, -1))
    yesterday = datetime.fromtimestamp(midnight - 3600, timezone.utc).isoformat()
    with monkeypatch.context() as patch:  # the whole producer, events and close, lived yesterday
        patch.setattr(store_module, 'utc', lambda: yesterday)
        record_calls(install, count=2)
    _manifest(install, health={'dropped_summary': 4})
    model = configure(install)
    assert counts(dashboard(model)) == (0, 0, None, None)
    record_calls(install, count=1)
    assert counts(dashboard(model)) == (1, 0, None, None)


def test_events_dropped_at_the_per_process_cap_make_today_unknown(install):
    # Writers never evict: past its own cap a process drops and reports the loss.
    model = configure(install)
    store = ExecutionStore(install['records'], limits=StoreLimits(segment_bytes=1400, summary_bytes=6000,
                                                                  sync_seconds=.02))
    try:
        sink = EventSink(store)
        for i in range(30):
            context = sink.begin_invocation('stats_fixture')
            sink.emit(context, 'tool', 'completed', {'count': i}, operation_outcome='succeeded')
    finally:
        store.close()
    assert store.health()['dropped_summary'] > 0
    assert counts(dashboard(model))[2] == 'execution_records_incomplete'


def test_records_off_and_an_index_behind_each_say_why(install, monkeypatch):
    record_calls(install, count=1)
    RuntimeStore(install['history'], install['workspace'], PersistenceSettings(enabled=True)).close()
    assert counts(dashboard(configure(install, persistence=True, records='off')))[2] == 'tool_calls_not_recorded'
    model = configure(install)
    settled(model)
    monkeypatch.setattr(index_module.RequestIndex, 'catch_up',
                        lambda self, seconds=0.5: {'caught_up': False, 'behind': ['index_busy'], 'build_id': None,
                                                   'wrote': False})
    data = model.dashboard(model.snapshot())
    assert counts(data['stats'])[2] == 'request_index_behind'
