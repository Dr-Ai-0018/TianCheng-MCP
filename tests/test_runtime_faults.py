"""Bounded SQLite fault injection on synthetic private state only."""
import sqlite3
import time
import os
import json
import sys
import subprocess
from pathlib import Path
import pytest
from tiancheng_mcp.runtime_state import RuntimeStore,PersistenceSettings


def test_sqlite_full_rolls_back_only_failed_result_and_preserves_prior_rows(workspace,tmp_path):
    settings=PersistenceSettings(enabled=True,database_bytes=1024*1024,result_bytes=400*1024)
    store=RuntimeStore(tmp_path/'runtime',workspace,settings)
    captured=[];failed=None
    try:
        for index in range(8):
            key='result-'+str(index)
            try:store.put('job',key,{'operation':'synthetic'}, {'data':'x'*(300*1024)},state='succeeded')
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode==sqlite3.SQLITE_FULL
                failed=key;break
            captured.append(key)
        assert failed and captured
        assert not store._db.in_transaction
        assert store.health()['last_error_type']=='OperationalError'
        with pytest.raises(FileNotFoundError):store.get('job',failed)
        for key in captured:assert len(store.get('job',key)['body']['data'])==300*1024
    finally:store.close()
    reopened=RuntimeStore(tmp_path/'runtime',workspace,settings)
    try:
        for key in captured:assert reopened.get('job',key)['state']=='succeeded'
        with pytest.raises(FileNotFoundError):reopened.get('job',failed)
    finally:reopened.close()


def test_exclusive_sqlite_lock_is_bounded_and_does_not_leave_an_admission(workspace,tmp_path):
    store=RuntimeStore(tmp_path/'runtime',workspace,PersistenceSettings(enabled=True))
    competing=sqlite3.connect(store.path)
    try:
        store.put('job','previous',{}, {'result':'kept'})
        competing.execute('BEGIN EXCLUSIVE')
        started=time.monotonic()
        with pytest.raises(sqlite3.OperationalError,match='locked'):
            store.reserve_job('blocked',{'operation':'write'},'blocked-key','fingerprint')
        assert time.monotonic()-started<3
        competing.rollback()
        with pytest.raises(FileNotFoundError):store.get('job','blocked')
        assert store.lookup_intent('blocked-key','write','fingerprint') is None
        assert store.get('job','previous')['body']=={'result':'kept'}
        assert store.reserve_job('retry',{'operation':'write'},'blocked-key','fingerprint') is None
    finally:competing.close();store.close()


def test_result_cleanup_does_not_shorten_idempotency_or_tombstone_windows(workspace,tmp_path):
    settings=PersistenceSettings(enabled=True,result_seconds=2,metadata_seconds=4,
        idempotency_seconds=4,tombstone_seconds=4)
    store=RuntimeStore(tmp_path/'runtime',workspace,settings)
    try:
        now=store.now()
        store.reserve_job('original',{'operation':'write'},'same-key','same-content')
        store.put('job','original',{'operation':'write'}, {'result':'done'},state='succeeded')
        store.now=lambda:now+3
        assert store.cleanup()['results_reclaimed']==1
        assert store.reserve_job('duplicate',{'operation':'write'},'same-key','same-content')=='original'
        assert store.get('job','original')['availability']=='expired'
        store.now=lambda:now+5
        assert store.get('job','original')['state']=='expired'
        assert store.cleanup()['records_removed']==0
        assert store.reserve_job('new-window',{'operation':'write'},'same-key','new-content') is None
        store.now=lambda:now+9
        assert store.cleanup()['records_removed']==1
        with pytest.raises(FileNotFoundError):store.get('job','original')
        assert store.get('job','new-window')['metadata']['operation']=='write'
    finally:store.close()


def test_cleanup_keeps_expired_parent_until_active_child_finishes(workspace,tmp_path):
    settings=PersistenceSettings(enabled=True,metadata_seconds=4,tombstone_seconds=4)
    store=RuntimeStore(tmp_path/'runtime',workspace,settings)
    try:
        now=store.now()
        store.put('session','sess',{'operation':'agent'},state='closed',ttl=1)
        store.put('run','run',{'operation':'agent_run','session_id':'sess'},
                  parent='sess',state='running',ttl=100)
        store.now=lambda:now+10
        assert store.cleanup()['records_removed']==0
        assert store.get('session','sess')['state']=='expired'
        store.put('run','run',{'operation':'agent_run','session_id':'sess'},
                  parent='sess',state='complete',ttl=1)
        store.now=lambda:now+20
        assert store.cleanup()['records_removed']==2
    finally:store.close()


@pytest.mark.skipif(os.name!='nt',reason='Windows tc launcher')
def test_real_tc_persistence_status_reads_only_isolated_configuration(workspace,tmp_path):
    from scripts.local_runtime import powershell_path
    root=Path(__file__).resolve().parents[1]
    local=tmp_path/'launcher.local.json'
    local.write_text(json.dumps({'workspace':str(workspace),'python':sys.executable,
        'runtimeStateDirectory':str(tmp_path/'uninitialized-runtime'),
        'persistence':{'enabled':True},'private_setting':'SYNTHETIC_NEVER_ECHO'}),encoding='utf-8')
    before=local.read_bytes()
    result=subprocess.run([powershell_path(root),'-NoProfile','-File',str(root/'tc.ps1'),
        '-Action','persistence','-Json','-ConfigPath',str(local),'-NoPause','-NoUserEnvironment'],
        capture_output=True,text=True,encoding='utf-8',timeout=30)
    assert result.returncode==0,result.stderr
    report=json.loads(result.stdout)
    assert report['configured']['enabled'] and report['reason']=='not_initialized'
    assert report['query_mode']=='read_only' and not report['recovery_performed']
    assert local.read_bytes()==before and not (tmp_path/'uninitialized-runtime').exists()
    assert 'SYNTHETIC_NEVER_ECHO' not in result.stdout+result.stderr


def test_completed_agent_run_survives_a_real_new_service_process(workspace,tmp_path):
    from test_durable_agents import enabled,finished
    code='''import sys,json
from pathlib import Path
sys.path.insert(0,sys.argv[3])
from test_durable_agents import enabled,finished
service=enabled(Path(sys.argv[1]),Path(sys.argv[2]))
try:
    session=service.agent_session_create('fake-default')['session_id']
    run=service.agent_run_start(session,'completed',idempotency_key='completed-once')['run_id']
    result=finished(service,session,run)
    print(json.dumps({'session':session,'run':run,'result':result['result'],'next_seq':result['next_seq']}))
finally:service.shutdown()
'''
    child=subprocess.run([sys.executable,'-c',code,str(workspace),str(tmp_path),str(Path(__file__).parent)],
        capture_output=True,text=True,timeout=30)
    assert child.returncode==0,child.stderr
    ids=json.loads(child.stdout)
    service=enabled(workspace,tmp_path)
    try:
        result=service.agent_run_result(ids['session'],ids['run'])
        assert result['historical'] and result['result']==ids['result'] and result['state']=='succeeded'
        events=service.agent_run_events(ids['session'],ids['run'])
        assert events['events'] and events['next_seq']==ids['next_seq']
        reused=service.agent_run_start(ids['session'],'completed',idempotency_key='completed-once')
        assert reused['run_id']==ids['run'] and not service.processes.records
        continued=service.agent_run_start(ids['session'],'new-request')['run_id']
        assert continued!=ids['run'] and finished(service,ids['session'],continued)['result']=='reply-new-request'
    finally:service.shutdown()
