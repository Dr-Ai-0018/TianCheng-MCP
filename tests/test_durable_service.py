import asyncio
import json
import sys
from pathlib import Path
import pytest
from mcp import Client, StdioServerParameters
from tiancheng_mcp.service import TianChengService
from tiancheng_mcp.policy import AccessPolicy, AccessRule
from test_stdio import _isolated_server_config_args


def enabled(workspace,tmp_path,**kwargs):
    return TianChengService(workspace,tmp_path/'audit',persistence_config={'enabled':True},
        runtime_state_directory=tmp_path/'private-runtime',**kwargs)


def test_service_history_rechecks_current_policy_and_redacts_secrets(workspace,tmp_path):
    first=enabled(workspace,tmp_path)
    first._persistence_secrets=('private-fixture-key',)
    job=first.jobs.submit('read',lambda _:{'text':'private-fixture-key',
        'download_url':'https://files.example.com/item?sig=not-persisted'},
        result_scope=first._runtime_scope('.'))
    assert job.done.wait(3);first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        value=second.job_result(job.job_id)
        assert value['historical'] and 'private-fixture-key' not in json.dumps(value)
        assert 'not-persisted' not in json.dumps(value)
        assert b'private-fixture-key' not in second.runtime_store.path.read_bytes()
        assert value['result_projection']['redacted']
        second.access_policy=AccessPolicy(workspace,[AccessRule(workspace,'read')])
        with pytest.raises(PermissionError):second.job_result(job.job_id)
    finally:second.shutdown()


def test_history_authority_ignores_policy_notes_but_rechecks_capabilities(workspace,tmp_path):
    first=enabled(workspace,tmp_path)
    try:
        job=first.jobs.submit('read',lambda _:{'value':'kept'},
            result_scope=first._runtime_scope('.'))
        assert job.done.wait(3)
    finally:first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        second.access_policy=AccessPolicy(workspace,[AccessRule(workspace,'full',note='renamed')])
        assert second.job_result(job.job_id)['result']=={'value':'kept'}
        second.access_policy=AccessPolicy(workspace,[AccessRule(workspace,'read',note='same label')])
        with pytest.raises(PermissionError):second.job_result(job.job_id)
    finally:second.shutdown()


def test_service_idempotent_retry_returns_original_without_replay(workspace,tmp_path):
    first=enabled(workspace,tmp_path)
    result=first.run_with_fallback('write_text','marker.txt',lambda:first.write_text('marker.txt','one'),
        idempotency_key='same-write',idempotency_fingerprint='same-content')
    first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        repeated=second.run_with_fallback('write_text','marker.txt',lambda:pytest.fail('executed twice'),
            idempotency_key='same-write',idempotency_fingerprint='same-content')
        assert repeated==result and (workspace/'marker.txt').read_text()=='one'
    finally:second.shutdown()


def test_live_job_cancellation_remains_available_after_policy_revocation(workspace,tmp_path):
    import threading
    from tiancheng_mcp.jobs import JobCancelled
    instance=enabled(workspace,tmp_path)
    started=threading.Event()
    def wait(cancel):
        started.set();cancel.wait(5)
        if cancel.is_set():raise JobCancelled('cancelled')
    try:
        record=instance.jobs.submit('read',wait,result_scope=instance._runtime_scope('.'))
        assert started.wait(3)
        instance.access_policy=AccessPolicy(workspace,[AccessRule(workspace,'read')])
        with pytest.raises(PermissionError):instance.job_result(record.job_id)
        instance.job_cancel(record.job_id)
        assert record.done.wait(3) and record.state=='cancelled'
    finally:instance.shutdown()


@pytest.mark.asyncio
async def test_real_stdio_new_process_keeps_original_job_id(workspace,tmp_path):
    args=['-m','tiancheng_mcp','--workspace',str(workspace),
        '--persistence-config','{"enabled":true}','--runtime-state-directory',str(tmp_path/'stdio-state'),
        *_isolated_server_config_args(tmp_path)]
    params=StdioServerParameters(command=sys.executable,args=args,cwd=str(Path(__file__).resolve().parents[1]))
    async with Client(params,mode='legacy',raise_exceptions=False) as client:
        result=await client.call_tool('write_text',{'path':'retained.txt','content':'actual bytes',
                                                  'idempotency_key':'same-stdio'})
        assert not result.is_error
        listed=(await client.call_tool('job_list',{})).structured_content
        job_id=next(row['job_id'] for row in listed['jobs'] if row['operation']=='write_text')
    async with Client(params,mode='legacy',raise_exceptions=False) as client:
        historical=await client.call_tool('job_result',{'job_id':job_id})
        assert not historical.is_error
        assert historical.structured_content['historical']
        assert historical.structured_content['result']['path']=='retained.txt'
        repeated=await client.call_tool('write_text',{'path':'retained.txt','content':'actual bytes',
                                                    'idempotency_key':'same-stdio'})
        assert not repeated.is_error
        assert (workspace/'retained.txt').read_bytes()==b'actual bytes'
