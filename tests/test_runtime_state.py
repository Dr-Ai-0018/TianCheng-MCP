import json
import sqlite3
import pytest
from tiancheng_mcp.runtime_state import RuntimeStore, PersistenceSettings


def store(tmp_path, workspace, **kwargs):
    return RuntimeStore(tmp_path/'private-state',workspace,PersistenceSettings.parse({'enabled':True,**kwargs}))


def test_restart_keeps_results_and_marks_only_unfinished_unknown(tmp_path,workspace):
    first=store(tmp_path,workspace)
    first.put('run','done',{'state':'succeeded'},{'result':'original result'},state='succeeded')
    first.put('run','live',{'state':'running'},state='running')
    first.put('job','queued',{'status':{'state':'queued'}},state='queued')
    generation=first.generation;namespace=first.namespace;first.close()
    second=store(tmp_path,workspace)
    try:
        assert second.generation!=generation and second.namespace==namespace
        assert second.get('run','done')['body']=={'result':'original result'}
        assert second.get('run','live')['state']=='outcome_unknown'
        assert second.get('job','queued')['state']=='interrupted'
        assert second.recovered==2
        assert second.get('run','live')['metadata']['last_known_state']=='running'
    finally:second.close()


def test_exclusive_owner_workspace_binding_and_schema_preserved(tmp_path,workspace):
    first=store(tmp_path,workspace)
    with pytest.raises(BlockingIOError):store(tmp_path,workspace)
    first.close()
    outside=tmp_path/'another';outside.mkdir()
    with pytest.raises(PermissionError):store(tmp_path,outside)
    db=tmp_path/'private-state/runtime.sqlite3'
    with sqlite3.connect(db) as c:c.execute('PRAGMA user_version=99')
    with pytest.raises(ValueError,match='schema'):store(tmp_path,workspace)
    with sqlite3.connect(db) as c:assert c.execute('PRAGMA user_version').fetchone()[0]==99


def test_atomic_intent_reuse_and_fingerprint_conflict_after_restart(tmp_path,workspace):
    s=store(tmp_path,workspace)
    assert s.reserve_job('job_1',{'operation':'write'},'private-request','fingerprint') is None
    s.close();s=store(tmp_path,workspace)
    try:
        assert s.reserve_job('job_2',{'operation':'write'},'private-request','fingerprint')=='job_1'
        with pytest.raises(ValueError,match='different operation'):
            s.reserve_job('job_3',{'operation':'write'},'private-request','different')
        assert b'private-request' not in s.path.read_bytes()
    finally:s.close()


def test_result_ttl_capacity_integrity_and_recovery(tmp_path,workspace):
    s=store(tmp_path,workspace,result_bytes=100,max_records=2)
    try:
        with pytest.raises(ValueError,match='byte budget'):s.put('run','big',{},'x'*101)
        with pytest.raises(FileNotFoundError):s.get('run','big')
        s.put('run','first',{},'x')
        s.put('run','second',{},'y')
        with pytest.raises(RuntimeError,match='capacity'):s.put('run','third',{})
        with s._db:s._db.execute("UPDATE objects SET body=? WHERE id='first'",(b'"tampered"',))
        with pytest.raises(ValueError,match='integrity'):s.get('run','first')
        with s._db:s._db.execute("UPDATE objects SET result_expires=0 WHERE id='second'")
        assert s.get('run','second')['availability']=='expired'
        assert s.cleanup()['results_reclaimed']==1
    finally:s.close()


def test_health_distinguishes_storage_available_from_admission_capacity(tmp_path,workspace):
    s=store(tmp_path,workspace,max_records=2)
    try:
        s.put('job','one',{'operation':'read'})
        s.put('job','two',{'operation':'read'})
        health=s.health()
        assert health['available'] and not health['admission_ready']
        assert health['admission_reason']=='record_capacity'
        assert health['capacity']['records_remaining']==0
        assert health['capacity']['object_counts']
        with pytest.raises(RuntimeError,match='capacity'):
            s.put('job','three',{'operation':'read'})
        assert s.health()['last_error_code']=='RUNTIME_CAPACITY_REACHED'
    finally:s.close()
    with pytest.raises(RuntimeError,match='closed'):s.put('run','late',{})


def test_bad_database_and_config_are_not_replaced(tmp_path,workspace):
    s=store(tmp_path,workspace);path=s.path;s.close()
    path.write_bytes(b'invalid sqlite data')
    with pytest.raises(sqlite3.DatabaseError):store(tmp_path,workspace)
    assert path.read_bytes()==b'invalid sqlite data'
    for data in ({'enabled':1},{'result_seconds':0},{'max_records':True},
                 {'result_seconds':8*86400},{'database_bytes':100}):
        with pytest.raises(ValueError):PersistenceSettings.parse(data)


def test_force_killed_owner_releases_lock_and_leaves_unknown_outcome(tmp_path,workspace):
    import subprocess,sys
    code = ('from pathlib import Path;import time;'
        'from tiancheng_mcp.runtime_state import RuntimeStore,PersistenceSettings;'
        's=RuntimeStore(Path(__import__("sys").argv[1]),Path(__import__("sys").argv[2]),PersistenceSettings(enabled=True));'
        's.put("run","captured-run",{"state":"running"},state="running");'
        'print("INTENT_COMMITTED",flush=True);time.sleep(60)')
    child=subprocess.Popen([sys.executable,'-I','-c',code,str(tmp_path/'private-state'),str(workspace)],
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        assert child.stdout.readline().strip()=='INTENT_COMMITTED'
    finally:
        child.kill();child.communicate(timeout=5)
    s=store(tmp_path,workspace)
    try:assert s.get('run','captured-run')['state']=='outcome_unknown'
    finally:s.close()
