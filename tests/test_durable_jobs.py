import threading
import time
import pytest
from tiancheng_mcp.jobs import JobManager
from tiancheng_mcp.runtime_state import RuntimeStore, PersistenceSettings


def opened(tmp_path,workspace,**kwargs):
    return RuntimeStore(tmp_path/'state',workspace,PersistenceSettings(enabled=True,**kwargs))


def test_job_result_and_idempotency_survive_new_manager_and_owner(tmp_path,workspace):
    state=opened(tmp_path,workspace);jobs=JobManager(store=state)
    calls=[]
    first=jobs.submit('write',lambda _:calls.append(True) or {'bytes':19},
        idempotency_key='one-write',idempotency_fingerprint='intent')
    assert first.done.wait(3)
    jobs.shutdown();state.close()
    state=opened(tmp_path,workspace);jobs=JobManager(store=state)
    try:
        repeated=jobs.submit('write',lambda _:pytest.fail('replayed'),
            idempotency_key='one-write',idempotency_fingerprint='intent')
        assert repeated.job_id==first.job_id and repeated.historical
        assert jobs.result(first.job_id)['result']=={'bytes':19}
        assert len(calls)==1 and jobs.list()['jobs'][0]['historical']
        with pytest.raises(ValueError,match='different operation'):
            jobs.submit('write',lambda _:None,idempotency_key='one-write',idempotency_fingerprint='other')
    finally:jobs.shutdown();state.close()


def test_admission_storage_failure_never_invokes_operation(tmp_path,workspace,monkeypatch):
    state=opened(tmp_path,workspace);jobs=JobManager(store=state)
    def full(*a,**k):raise OSError('synthetic full disk')
    monkeypatch.setattr(state,'reserve_job',full)
    try:
        with pytest.raises(OSError):jobs.submit('write',lambda _:pytest.fail('executed'))
        assert jobs.list()['jobs']==[]
    finally:jobs.shutdown();state.close()


def test_before_execution_failure_and_post_execution_failure_are_distinct(tmp_path,workspace,monkeypatch):
    state=opened(tmp_path,workspace);jobs=JobManager(store=state)
    actual=state.put
    def fail_running(*a,**k):
        if k.get('state')=='running':raise OSError('synthetic state failure')
        return actual(*a,**k)
    monkeypatch.setattr(state,'put',fail_running)
    first=jobs.submit('write',lambda _:pytest.fail('executed'))
    assert first.done.wait(3) and first.state=='failed'
    def fail_finished(*a,**k):
        if k.get('state')=='succeeded':raise OSError('synthetic terminal failure')
        return actual(*a,**k)
    monkeypatch.setattr(state,'put',fail_finished)
    second=jobs.submit('write',lambda _:{'side_effect':'happened'})
    assert second.done.wait(3)
    assert second.state=='succeeded' and second.persistence_error=='OSError'
    assert jobs.result(second.job_id)['result']=={'side_effect':'happened'}
    jobs.shutdown();state.close()


def test_revoked_authority_denies_historical_results(tmp_path,workspace):
    state=opened(tmp_path,workspace);jobs=JobManager(store=state)
    first=jobs.submit('read',lambda _:{'text':'secret'},result_scope={'version':1})
    assert first.done.wait(3);jobs.shutdown();state.close()
    state=opened(tmp_path,workspace)
    def deny(scope):raise PermissionError('policy revoked')
    jobs=JobManager(store=state,authorize_history=deny)
    try:
        with pytest.raises(PermissionError):jobs.result(first.job_id)
        assert jobs.list()['jobs']==[]
    finally:jobs.shutdown();state.close()
