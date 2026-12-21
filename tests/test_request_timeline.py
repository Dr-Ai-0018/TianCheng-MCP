"""Detail timelines built from recorded evidence only (C2-4b-2 §3)."""
from __future__ import annotations

import pytest

from tiancheng_mcp.control_api import request_merge, schemas
from test_request_index_derive import Facts

OBSERVED = 1_793_318_400.0
X, X1, X2 = 'a' * 32, 'b' * 32, 'c' * 32


@pytest.fixture
def f():
    return Facts()


def detail(f, invocation):
    f.derive(invocation)
    facts = [dict(row) for row in f.db.execute(
        'SELECT * FROM facts WHERE invocation_id=? ORDER BY occurred_at, producer_id, seq', (invocation,))]
    data = request_merge.call_detail(f.call(invocation), facts, OBSERVED)
    assert schemas.validate('RequestDetail', data) == []
    return data


def steps(data):
    return [(step['phase'], step['state'], step['note']) for step in data['timeline']]


def test_a_completed_call_shows_its_recorded_times(f):
    received = f.received(X)
    started = f.fact(X, 'tool', 'started')
    end = f.fact(X, 'tool', 'completed', outcome='succeeded')
    f.fact(X, 'tool', 'response_delivered')
    data = detail(f, X)
    assert steps(data) == [('received', 'done', None), ('running', 'done', None), ('result', 'done', None)]
    assert [step['at'] for step in data['timeline']] == [received, started, end]
    assert data['timeline'][-1]['at'] == data['summary']['finished_at']


@pytest.mark.parametrize('phase, outcome, expected', [
    ('failed', 'failed', [('running', 'done', None), ('result', 'failed', '执行失败')]),
    ('completed', 'timed_out', [('running', 'done', None), ('result', 'failed', '超时')]),
    ('cancelled', 'cancelled', [('running', 'done', None), ('result', 'failed', '已取消')]),
])
def test_unsuccessful_ends_fail_the_result_step(f, phase, outcome, expected):
    f.received(X)
    f.fact(X, 'tool', 'started')
    f.fact(X, 'tool', phase, outcome=outcome)
    assert steps(detail(f, X))[1:] == expected


def test_only_a_denial_shows_a_permission_check(f):
    f.received(X)
    f.fact(X, 'tool', 'started')
    denied = f.fact(X, 'tool', 'denied', outcome='denied')
    data = detail(f, X)
    assert steps(data) == [('received', 'done', None), ('permission_checked', 'failed', '权限检查未通过'),
                           ('running', 'skipped', None), ('result', 'failed', '已拒绝')]
    assert data['timeline'][1]['at'] == denied


@pytest.mark.parametrize('producer, note', [
    ({'closed': 1}, '服务在运行中重启，结果未知'),
    ({'live': None}, '没有记录到结果'),
])
def test_unknown_outcomes_fail_running_and_skip_the_result(f, producer, note):
    f.producer('p1', **producer)
    f.received(X)
    f.fact(X, 'tool', 'started')
    data = detail(f, X)
    assert steps(data)[1:] == [('running', 'failed', note), ('result', 'skipped', None)]
    assert data['timeline'][-1]['at'] is None


def test_a_running_call_is_current_with_its_result_pending(f):
    f.received(X)
    f.fact(X, 'tool', 'started')
    assert steps(detail(f, X))[1:] == [('running', 'current', None), ('result', 'pending', None)]


def test_an_evicted_receipt_leaves_its_time_unknown(f):
    f.fact(X, 'tool', 'started')
    f.fact(X, 'tool', 'completed', outcome='succeeded')
    data = detail(f, X)
    assert data['timeline'][0] == {'phase': 'received', 'state': 'done', 'at': None, 'note': '接收记录已淘汰'}


def test_a_handoff_and_a_reuse_say_how_the_call_ran(f):
    f.received(X1)
    f.fact(X1, 'tool', 'started')
    f.fact(X1, 'job', 'queued', job='J')
    f.fact(X1, 'tool', 'handoff')
    assert steps(detail(f, X1))[1] == ('running', 'current', '已转为后台任务')
    f.received(X2, op='op-' + X2)
    reused = f.fact(X2, 'job', 'reused', op='op-' + X1, origin=X1, job='J')
    f.fact(X2, 'tool', 'handoff', op='op-' + X1, origin=X1)
    data = detail(f, X2)
    assert steps(data)[1] == ('running', 'current', '复用已有任务') and data['timeline'][1]['at'] == reused


def test_a_start_call_reports_the_latest_lifecycle_fact_of_what_it_launched(f):
    f.received(X, tool='start_process')
    f.fact(X, 'tool', 'started', tool='start_process')
    f.fact(X, 'process', 'started', op='child', parent='op-' + X, process='P', owner='process')
    f.fact(X, 'tool', 'completed', outcome='succeeded', tool='start_process')
    assert steps(detail(f, X))[-1] == ('result', 'done', '进程已启动')
    f.fact(X, 'process', 'completed', op='child', parent='op-' + X, process='P', owner='process', outcome='failed')
    assert steps(detail(f, X))[-1] == ('result', 'done', '进程已结束（失败）')


def test_agent_commands_and_agent_owned_processes_are_not_the_run_lifecycle(f):
    f.received(X, tool='agent_run_start')
    f.fact(X, 'tool', 'started', tool='agent_run_start')
    f.fact(X, 'agent', 'started', op='run', parent='op-' + X, run='R')
    f.fact(X, 'tool', 'completed', outcome='succeeded', tool='agent_run_start')
    f.fact(X, 'agent', 'completed', op='cmd', parent='run', run='R', outcome='failed')
    f.fact(X, 'process', 'completed', op='proc', parent='run', process='Q', owner='agent', outcome='failed')
    assert steps(detail(f, X))[-1] == ('result', 'done', 'Agent 运行已开始')
    f.fact(X, 'agent', 'completed', op='run', parent='op-' + X, run='R', outcome='cancelled')
    assert steps(detail(f, X))[-1] == ('result', 'done', 'Agent 运行已结束（已取消）')


@pytest.mark.parametrize('phases, note', [
    (['validated'], '启动校验已通过，尚未确认启动'),
    (['validated', 'failed'], 'Agent 启动失败'),
    (['validated', 'started'], 'Agent 运行已开始'),
    (['validated', 'started', 'completed'], 'Agent 运行已结束（结果未知）'),
])
def test_only_a_recorded_start_says_the_agent_run_began(f, phases, note):
    f.received(X, tool='agent_run_start')
    f.fact(X, 'tool', 'started', tool='agent_run_start')
    for phase in phases:
        f.fact(X, 'agent', phase, op='run', parent='op-' + X, run='R')
    f.fact(X, 'tool', 'completed', outcome='succeeded', tool='agent_run_start')
    assert steps(detail(f, X))[-1] == ('result', 'done', note)
