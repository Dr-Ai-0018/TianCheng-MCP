"""Read-only /launches: tc starts with their reconnects and tool calls, and the record storage report."""
from __future__ import annotations

import threading
import time

import pytest

from tiancheng_mcp.control_api import contract, schemas
from tiancheng_mcp.control_api.request_index import RequestIndex
from tiancheng_mcp.control_api.server import ControlPlane
from tiancheng_mcp.execution_config import CaptureSettings
from tiancheng_mcp.execution_events import EventSink
from tiancheng_mcp.execution_maintenance import maintain
from tiancheng_mcp.execution_store import ExecutionStore
from test_control_requests import _call, _configure, _session, install  # noqa: F401 (fixture)


def _synced(store: ExecutionStore) -> None:
    deadline = time.monotonic() + 30
    while store.health()['synced_seq'] < store.health()['observed_seq'] and time.monotonic() < deadline:
        time.sleep(0.01)


def _tool_call(store: ExecutionStore, outcome: str = 'succeeded') -> str:
    sink = EventSink(store)
    context = sink.begin_invocation('read_file')
    sink.emit(context, 'tool', 'received')
    sink.emit(context, 'tool', 'started')
    sink.emit(context, 'tool', 'completed', {}, operation_outcome=outcome)
    _synced(store)
    return context.invocation_id


@pytest.fixture
def launches(install):  # noqa: F811
    root = CaptureSettings.parse({}).root(install['root'])  # where the read side looks, per platform
    owner =ExecutionStore(root, producer_origin='supervisor')
    first = ExecutionStore(root, producer_origin='mcp', run_id=owner.run_id)
    call = _tool_call(first)
    first.close()
    second = ExecutionStore(root, producer_origin='mcp', run_id=owner.run_id)  # reconnect
    failed = _tool_call(second, 'failed')
    second.close(); owner.end_run('window_closed'); owner.close()
    live = ExecutionStore(root, producer_origin='supervisor')
    maintain(root, CaptureSettings(warn_total_mib=0), current_run=live.run_id)  # over the threshold: a warning
    plane = ControlPlane(_configure(install))
    thread = threading.Thread(target=plane.serve_forever, daemon=True)
    thread.start()
    yield plane, owner, live, call, failed
    plane.close(); thread.join(5); live.close()


def _settled(plane, path, cookie):
    for _ in range(40):  # each read runs one budgeted index round
        status, doc = _call(plane, path, cookie)
        if status == 200 and not {w['code'] for w in doc['warnings']} & {'REQUEST_INDEX_BEHIND'}:
            return status, doc
    return status, doc


def test_launches_list_runs_newest_first_with_end_reason_reconnects_and_storage(launches) -> None:
    plane, owner, live, call, failed = launches
    assert _call(plane, '/api/v1/launches')[0] == 401
    cookie = _session(plane)
    status, doc = _settled(plane, '/api/v1/launches', cookie)
    data = doc['data']
    assert status == 200 and schemas.validate('LaunchPage', data) == []
    assert [item['launch_id'] for item in data['items']] == ['launch_' + live.run_id, 'launch_' + owner.run_id]
    newest, ended = data['items']
    assert (newest['state'], newest['kind'], newest['end_reason']) == ('running', 'supervisor', None)
    assert (ended['state'], ended['end_reason'], ended['closed_by']) == ('ended', 'window_closed', None)
    assert (ended['attempts'], ended['reconnects'], ended['requests'], ended['failed']) == (3, 1, 2, 1)
    assert not ended['incomplete'] and data['legacy_requests'] == 0
    assert data['storage']['warnings'] == ['storage_over_threshold'] and data['storage']['runs'] == 2

    status, doc = _call(plane, f"/api/v1/launches/launch_{owner.run_id}", cookie)
    detail = doc['data']
    assert status == 200 and schemas.validate('LaunchDetail', detail) == []
    assert [a['origin'] for a in detail['attempts']] == ['supervisor', 'mcp', 'mcp']
    assert all(a['state'] == 'ended' and not a['shutdown_incomplete'] for a in detail['attempts'])
    assert [r['request_id'] for r in detail['requests']] == [
        contract.request_id_for('tool_call', failed), contract.request_id_for('tool_call', call)]
    assert detail['requests_truncated'] is False

    status, doc = _call(plane, '/api/v1/launches/launch_' + 'f' * 32, cookie)
    assert status == 404 and doc['errors'][0]['code'] == 'LAUNCH_NOT_FOUND'
    assert _call(plane, '/api/v1/launches/not-an-id', cookie)[1]['errors'][0]['code'] == 'INVALID_REQUEST'

    status, doc = _call(plane, '/api/v1/dashboard', cookie)
    assert 'storage_over_threshold' in {item['code'] for item in doc['data']['attention']}


def test_launch_counts_read_before_the_index_caught_up_say_so(launches, monkeypatch) -> None:
    plane, owner, *_ = launches
    cookie = _session(plane)
    _settled(plane, '/api/v1/launches', cookie)
    monkeypatch.setattr(RequestIndex, 'catch_up', lambda self, seconds=0.5: {'caught_up': False, 'behind': ['segments']})
    for path in ('/api/v1/launches', f'/api/v1/launches/launch_{owner.run_id}'):
        status, doc = _call(plane, path, cookie)
        assert status == 200 and 'REQUEST_INDEX_BEHIND' in {w['code'] for w in doc['warnings']}
