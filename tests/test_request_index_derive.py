from __future__ import annotations

import itertools
import json
import sqlite3
import types

import pytest

from tiancheng_mcp.control_api import request_index as index_module
from tiancheng_mcp.control_api.request_derive import call_title, derive, job_title
from tiancheng_mcp.control_api.request_index import RequestIndex
from tiancheng_mcp.control_api.request_phases import SegmentPhases

HEALTHY = {'dropped_summary': 0, 'write_failure_count': 0, 'synced_seq': 10_000}


class Facts:
    """An in-memory index schema to derive calls from hand-written facts."""

    def __init__(self) -> None:
        self.db = sqlite3.connect(':memory:', isolation_level=None)
        self.db.row_factory = sqlite3.Row
        for statement in index_module._SCHEMA:
            self.db.execute(statement)
        self.seq = itertools.count(1)
        self.second = itertools.count(0)
        self.index = object.__new__(RequestIndex)  # derivation needs no files
        self.index.phases = SegmentPhases(None)
        self.producer('p1')

    def producer(self, pid, *, live=1, closed=0, read_issue=0, health=HEALTHY, listing=None):
        self.db.execute('INSERT OR REPLACE INTO producers(producer_id, state, phase, closed, live, health, read_issue,'
                        ' listing) VALUES(?,?,?,?,?,?,?,?)', (pid, 'live' if live else 'closed', 'manifest', closed,
                                                            live, json.dumps(health), read_issue, listing))

    def fact(self, invocation, kind, phase, *, op=None, parent=None, origin=None, outcome=None, job=None,
             process=None, owner=None, run=None, pid='p1', tool='run_command'):
        seq = next(self.seq)
        at = f'2026-10-30T00:00:{next(self.second):02d}.000Z'
        self.db.execute('INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            pid, seq, 'summary-1', invocation, op or 'op-' + invocation, parent, origin, kind, phase, tool, 'mcp',
            outcome, None, at, job, process, owner, run, None))
        return at

    def received(self, invocation, **kwargs):
        return self.fact(invocation, 'tool', 'received', **kwargs)

    def derive(self, *invocations):
        derive(self.db, set(invocations))

    def call(self, invocation):
        row = self.db.execute('SELECT * FROM calls WHERE invocation_id=?', (invocation,)).fetchone()
        return None if row is None else dict(row)

    def links(self):
        return {(row[0], row[1]): row[2] for row in self.db.execute('SELECT * FROM links')}


@pytest.fixture
def f():
    return Facts()


def test_completed_call_has_terminal_time_and_duration(f):
    start = f.received('x')
    f.fact('x', 'tool', 'started')
    end = f.fact('x', 'tool', 'completed', outcome='succeeded')
    f.fact('x', 'tool', 'response_delivered', outcome='succeeded')
    f.derive('x')
    call = f.call('x')
    assert (call['state'], call['state_reason'], call['finished'], call['duration_ms']) == ('completed', None, end, 2000)
    assert (call['created'], call['tool'], call['origin'], call['partial'], call['root_operation_id']) == (
        start, 'run_command', 'mcp', 0, 'op-x')
    assert call['response'] == 'response_delivered' and call_title(call['tool'], False) == '工具调用：run_command'


@pytest.mark.parametrize('phase, outcome, expected', [
    ('denied', 'denied', ('failed', 'access_denied')),
    ('failed', 'failed', ('failed', None)),
    ('cancelled', 'cancelled', ('cancelled', None)),
    ('completed', 'timed_out', ('timeout', None)),
    ('completed', 'unknown', ('outcome_unknown', 'outcome_not_recorded')),
    ('completed', 'pending', ('outcome_unknown', 'outcome_not_recorded')),
])
def test_tool_terminal_events_map_to_request_states(f, phase, outcome, expected):
    f.received('x')
    f.fact('x', 'tool', phase, outcome=outcome)
    f.derive('x')
    assert (f.call('x')['state'], f.call('x')['state_reason']) == expected


def test_background_call_takes_the_job_end_and_links_its_job(f):
    f.received('x')
    f.fact('x', 'job', 'queued', job='J')
    f.fact('x', 'tool', 'handoff')
    f.derive('x')
    assert f.call('x')['state'] == 'running' and f.links() == {('job', 'J'): 'x'}
    assert job_title('run_command', f.call('x')['response']) == '后台任务：run_command'
    end = f.fact('x', 'job', 'completed', job='J', outcome='succeeded')
    f.fact('x', 'job', 'expired', job='J', outcome='cancelled')
    f.derive('x')
    call = f.call('x')
    assert (call['state'], call['finished'], call['duration_ms']) == ('completed', end, 3000)


def test_job_expiry_maps_to_cancelled(f):
    f.received('x')
    f.fact('x', 'tool', 'handoff')
    f.fact('x', 'job', 'expired', job='J', outcome='cancelled')
    f.derive('x')
    assert f.call('x')['state'] == 'cancelled'


@pytest.mark.parametrize('producer, expected', [
    ({}, ('running', None)),
    ({'closed': 1}, ('outcome_unknown', 'server_restart')),
    ({'live': 0}, ('outcome_unknown', 'server_restart')),
    ({'live': None}, ('outcome_unknown', 'outcome_not_recorded')),
    ({'read_issue': 1}, ('outcome_unknown', 'outcome_not_recorded')),
    ({'listing': '{}'}, ('outcome_unknown', 'outcome_not_recorded')),
    ({'health': {**HEALTHY, 'dropped_summary': 1}}, ('outcome_unknown', 'outcome_not_recorded')),
    ({'health': {**HEALTHY, 'synced_seq': 1}}, ('outcome_unknown', 'outcome_not_recorded')),
])
def test_unfinished_call_is_running_only_with_a_live_writer_and_full_coverage(f, producer, expected):
    f.producer('p1', **producer)
    f.received('x')
    f.fact('x', 'tool', 'started')
    f.derive('x')
    assert (f.call('x')['state'], f.call('x')['state_reason']) == expected


def test_recorded_losses_or_a_pending_reconcile_stop_running(f):
    f.received('x')
    f.fact('x', 'tool', 'started')
    f.db.execute("INSERT INTO losses VALUES('p1', 99, 'summary-1', 2, 2, 1)")
    f.derive('x')
    assert f.call('x')['state_reason'] == 'outcome_not_recorded'
    f.db.execute('DELETE FROM losses')
    index_module._set(f.db, 'pending_epoch', 1)
    f.derive('x')
    assert f.call('x')['state_reason'] == 'outcome_not_recorded'
    f.db.execute('UPDATE producers SET listed_epoch=1')
    f.derive('x')
    assert f.call('x')['state'] == 'running'


@pytest.mark.parametrize('response', ['response_delivered', 'response_failed'])
def test_a_response_without_a_terminal_state_is_unknown_not_running(f, response):
    f.received('x')
    f.fact('x', 'tool', 'started')
    f.fact('x', 'tool', response)
    f.derive('x')
    call = f.call('x')
    assert (call['state'], call['state_reason'], call['finished']) == ('outcome_unknown', 'outcome_not_recorded', None)


def test_child_events_alone_are_never_running(f):
    f.fact('x', 'process', 'started', op='child', parent='op-x', process='P', owner='process')
    f.derive('x')
    assert (f.call('x')['state'], f.call('x')['partial']) == ('outcome_unknown', 1)


def test_evicted_received_marks_partial_without_duration(f):
    started = f.fact('x', 'tool', 'started')
    f.fact('x', 'tool', 'completed', outcome='succeeded')
    f.derive('x')
    call = f.call('x')
    assert (call['state'], call['partial'], call['created'], call['duration_ms']) == ('completed', 1, started, None)
    assert call['root_operation_id'] == 'op-x'


def test_reused_call_follows_the_reused_job_with_its_own_response_time(f):
    f.received('x1')
    f.fact('x1', 'job', 'queued', job='J')
    f.fact('x1', 'tool', 'handoff')
    f.received('x2', op='op-x2')
    f.fact('x2', 'job', 'reused', op='op-x1', origin='x1', job='J')
    delivered = f.fact('x2', 'tool', 'response_delivered', op='op-x1', origin='x1')
    f.derive('x1', 'x2')
    assert (f.call('x2')['state'], f.call('x2')['reused_job_id']) == ('outcome_unknown', 'J')
    assert f.links() == {('job', 'J'): 'x1'}
    f.fact('x1', 'job', 'completed', job='J', outcome='succeeded')
    f.derive('x1')  # only the creator's facts changed
    call = f.call('x2')
    assert (call['state'], call['finished'], call['duration_ms']) == ('completed', delivered, 2000)
    assert call_title(call['tool'], bool(call['reused_job_id'])) == '工具调用：run_command（复用已有任务）'
    assert f.call('x1')['state'] == 'completed'


def test_reused_background_call_never_finishes_before_its_handoff(f):
    f.received('x1')
    f.fact('x1', 'job', 'queued', job='J')
    f.fact('x1', 'tool', 'handoff')
    f.received('x2', op='op-x2')
    f.fact('x2', 'job', 'reused', op='op-x1', origin='x1', job='J')
    f.fact('x2', 'tool', 'handoff', op='op-x1', origin='x1')
    f.derive('x2')
    assert f.call('x2')['state'] == 'running'
    end = f.fact('x1', 'job', 'completed', job='J', outcome='succeeded')
    f.derive('x1')
    assert (f.call('x2')['state'], f.call('x2')['finished']) == ('completed', end)


def test_creators_of_processes_and_runs_keep_the_first_claim(f):
    f.received('x')
    f.fact('x', 'process', 'started', op='c1', parent='op-x', process='P', owner='process')
    f.fact('x', 'process', 'started', op='c2', parent='c1', process='Q', owner='agent')
    f.fact('x', 'agent', 'validated', op='c3', parent='op-x', run='R')
    f.received('y')
    f.fact('y', 'job', 'queued', job='J')
    f.fact('y', 'process', 'started', op='c4', parent='op-y', process='P', owner='process')
    f.derive('x', 'y')
    assert f.links() == {('process', 'P'): 'x', ('run', 'R'): 'x', ('job', 'J'): 'y'}


def test_recomputed_calls_keep_their_row_number_and_lost_facts_drop_the_call(f):
    f.received('x')
    f.fact('x', 'job', 'queued', job='J')
    f.derive('x')
    rowid = f.db.execute('SELECT row FROM calls').fetchone()[0]
    f.derive('x')
    assert f.db.execute('SELECT row FROM calls').fetchone()[0] == rowid
    f.fact('x', 'tool', 'completed', outcome='succeeded')
    f.derive('x')
    assert tuple(f.db.execute('SELECT row, state FROM calls').fetchone()) == (rowid, 'completed')
    f.db.execute('DELETE FROM facts')
    f.derive('x')
    assert f.call('x') is None and f.links() == {}


def test_tool_names_outside_the_code_format_are_not_shown(f):
    f.received('x', tool='Bad-Name')
    f.derive('x')
    assert f.call('x')['tool'] == 'tool_call'


@pytest.mark.parametrize('before, after', [
    ({'health': {**HEALTHY, 'synced_seq': 1}}, "health='" + json.dumps(HEALTHY) + "'"),  # health caught up
    ({'live': None}, 'live=1'),  # liveness became known
    ({'listing': '{}'}, 'listing=NULL'),  # a segment listing finished
])
def test_a_fragment_that_changes_coverage_recomputes_unfinished_calls(f, before, after):
    f.producer('p1', **before)
    f.received('x')
    f.fact('x', 'tool', 'started')
    f.derive('x')
    assert f.call('x')['state_reason'] == 'outcome_not_recorded'
    retention = {'generation': 0, 'removed_segments_total': 0}
    index_module._set(f.db, 'retention_seen', retention)
    index_module._set(f.db, 'pending_epoch', 0)
    f.index._retention = lambda: retention
    f.index._cost = {}
    f.index.phases._probe = lambda db, producer, before, until: lambda: db.execute(f'UPDATE producers SET {after}')
    f.db.execute("UPDATE producers SET phase='probe'")
    producer = f.db.execute('SELECT * FROM producers').fetchone()
    f.index._fragment(f.db, types.SimpleNamespace(retention_changed=False, visited=set()), 'tail', producer, 0)
    assert f.call('x')['state'] == 'running'


def test_a_routine_listing_leaves_a_running_call_as_it_was(f):
    # Review P2-1: running -> unknown while a segment listing is in progress -> running.
    f.received('x')
    f.fact('x', 'tool', 'started')
    f.derive('x')
    before = f.call('x')
    f.producer('p1', listing='{}')
    f.derive('x')
    assert f.call('x')['state'] == 'outcome_unknown'
    f.producer('p1')
    f.derive('x')
    assert f.call('x') == before and before['state'] == 'running'


def test_evicting_the_reused_job_end_recomputes_the_reusing_call(f):
    f.received('x1')
    f.fact('x1', 'job', 'queued', job='J')
    f.fact('x1', 'tool', 'handoff')
    f.fact('x1', 'job', 'completed', job='J', outcome='succeeded')
    f.received('x2', op='op-x2')
    f.fact('x2', 'job', 'reused', op='op-x1', origin='x1', job='J')
    f.fact('x2', 'tool', 'response_delivered', op='op-x1', origin='x1')
    f.derive('x1', 'x2')
    assert f.call('x2')['state'] == 'completed'
    f.db.execute("DELETE FROM facts WHERE invocation_id='x1'")  # the old segment was evicted
    f.derive('x1')
    assert f.call('x1') is None and f.links() == {}
    incremental = f.call('x2')
    f.derive('x2')
    assert incremental == f.call('x2') and incremental['state'] == 'outcome_unknown'


def test_calls_version_moves_only_when_calls_or_links_change(f):
    version = lambda: index_module._get(f.db, 'calls_version', 0)  # noqa: E731
    f.received('x')
    f.fact('x', 'job', 'queued', job='J')
    f.derive('x')
    first = version()
    f.derive('x')
    assert version() == first > 0
    f.fact('x', 'tool', 'completed', outcome='succeeded')
    f.derive('x')
    assert version() == first + 1
