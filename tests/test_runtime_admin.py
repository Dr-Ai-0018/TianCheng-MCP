import json
import sqlite3
import subprocess
import sys
from pathlib import Path
import pytest
from tiancheng_mcp.runtime_state import RuntimeStore,PersistenceSettings
from tiancheng_mcp.runtime_query import RuntimeQuery
from tiancheng_mcp.runtime_admin import inspect,edit


def configured(workspace,tmp_path):
    config=tmp_path/'config';config.mkdir(exist_ok=True)
    local=config/'launcher.local.json'
    local.write_text(json.dumps({'workspace':str(workspace),'runtimeStateDirectory':str(tmp_path/'runtime'),
        'custom_secret':'SYNTHETIC_SETTING','persistence':{'enabled':True}}),encoding='utf-8')
    return local


def test_configuration_snapshot_cannot_enable_backup(workspace,tmp_path):
    local=configured(workspace,tmp_path)
    destination=tmp_path/'unexpected.sqlite3'
    snapshot=json.loads(local.read_text(encoding='utf-8'))
    with pytest.raises(ValueError,match='only accepted for read-only queries'):
        inspect(tmp_path,local,'backup',destination=destination,config_snapshot=snapshot)
    assert not destination.exists()


def test_read_only_viewer_does_not_acquire_writer_or_recover_running_task(workspace,tmp_path):
    local=configured(workspace,tmp_path)
    writer=RuntimeStore(tmp_path/'runtime',workspace,PersistenceSettings(enabled=True))
    writer.put('job','live',{'operation':'test'},state='running')
    before=writer.path.read_bytes()
    try:
        report=inspect(tmp_path,local)
        assert report['query_mode']=='read_only' and not report['recovery_performed']
        assert inspect(tmp_path,local,'recent')['items'][0]['state']=='running'
        assert inspect(tmp_path,local,'show',object_id='live')['runtime_online']=='unknown'
        assert writer.get('job','live')['state']=='running'
        assert writer.path.read_bytes()==before
        with RuntimeQuery(tmp_path/'runtime',workspace,PersistenceSettings(enabled=True)) as query:
            with pytest.raises(PermissionError):query.put('job','forbidden',{})
            with pytest.raises(sqlite3.OperationalError):query._db.execute('DELETE FROM objects')
    finally:writer.close()
    assert inspect(tmp_path,local,'recent')['items'][0]['state']=='running'
    assert writer.path.read_bytes()==before


def test_config_edit_is_next_start_audited_and_keeps_other_fields(workspace,tmp_path):
    local=configured(workspace,tmp_path);before=local.read_bytes()
    report=edit(tmp_path,local,{'enabled':False,'result_seconds':60})
    assert not report['runtime_changed'] and report['restart_required']
    assert 'SYNTHETIC_SETTING' not in json.dumps(report) and set(report['configured'])>={'enabled','result_seconds'}
    document=json.loads(local.read_bytes())
    assert document['custom_secret']=='SYNTHETIC_SETTING'
    assert not document['persistence']['enabled']
    history=local.parent/'.runtime-config-history'
    assert next(history.glob('*.before.json')).read_bytes()==before
    receipt=next(history.glob('*.receipt.json')).read_bytes()
    assert json.loads(receipt)['state']=='committed' and b'SYNTHETIC_SETTING' not in receipt
    snapshot=local.read_bytes()
    with pytest.raises(ValueError):edit(tmp_path,local,{'result_seconds':True})
    with pytest.raises(ValueError):edit(tmp_path,local,{'unknown':1})
    assert local.read_bytes()==snapshot


def test_uninitialized_status_does_not_create_history_and_cli_hides_bad_config(workspace,tmp_path):
    local=configured(workspace,tmp_path)
    assert inspect(tmp_path,local)['reason']=='not_initialized'
    assert not (tmp_path/'runtime').exists()
    local.write_text('SYNTHETIC_PRIVATE_INVALID_JSON',encoding='utf-8')
    result=subprocess.run([sys.executable,'-m','tiancheng_mcp.runtime_admin','--project-root',str(tmp_path),
        '--local',str(local),'status'],capture_output=True,text=True,timeout=20)
    assert result.returncode==1
    assert 'SYNTHETIC_PRIVATE' not in result.stdout+result.stderr


def test_consistent_backup_restore_keeps_results_and_intents_without_replay(workspace,tmp_path):
    from tiancheng_mcp.execution_paths import private_directory, private_open
    local=configured(workspace,tmp_path)
    writer=RuntimeStore(tmp_path/'runtime',workspace,PersistenceSettings(enabled=True))
    writer.put('job','done',{'operation':'read','status':{'state':'succeeded'}},{'result':'kept'},state='succeeded')
    writer.reserve_job('uncertain',{'operation':'write'},'original-key','same-fingerprint')
    backup=private_directory(tmp_path/'backup')/'snapshot.sqlite3'
    try:
        report=inspect(tmp_path,local,'backup',destination=backup)
        assert report['saved'] and report['consistent_snapshot'] and not report['runtime_changed']
        assert writer.get('job','uncertain')['state']=='queued'
        with pytest.raises(FileExistsError):inspect(tmp_path,local,'backup',destination=backup)
        restored=private_directory(tmp_path/'restored')
        with private_open(restored/'runtime.sqlite3') as stream:stream.write(backup.read_bytes())
        replacement=RuntimeStore(restored,workspace,PersistenceSettings(enabled=True))
        try:
            assert replacement.get('job','done')['body']=={'result':'kept'}
            assert replacement.get('job','uncertain')['state']=='interrupted'
            assert replacement.reserve_job('must-not-run',{'operation':'write'},'original-key','same-fingerprint')=='uncertain'
        finally:replacement.close()
    finally:writer.close()
