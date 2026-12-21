from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tiancheng_mcp.policy import AccessPolicy, AccessRule

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/linux_admin.py'
admin_module = SimpleNamespace(**runpy.run_path(str(SCRIPT)))


@pytest.fixture
def fixture(tmp_path):
    workspace = tmp_path/'workspace'; workspace.mkdir()
    protected = tmp_path/'private'; protected.mkdir()
    policy = tmp_path/'config/policy.json'
    AccessPolicy(workspace, [AccessRule(workspace,'full'),AccessRule(protected,'deny')]).save_atomic(policy)
    manager = tmp_path/'config/manage.py'
    manager.write_text("import json\nprint(json.dumps({'ready':True,'process_running':True,'private':'SYNTHETIC_SECRET'}))\n")
    document = {'python':sys.executable,'workspace':str(workspace),'access_policy':str(policy),
                'runtime_root':str(tmp_path/'runtime'),'launcher_local_config':str(tmp_path/'config/local.json')}
    config = tmp_path/'config/tunnel.json'
    config.write_text(json.dumps(document),encoding='utf-8'); config.chmod(0o600)
    admin = admin_module.Admin(document,manager,tmp_path/'admin-state')
    return SimpleNamespace(admin=admin,workspace=workspace,protected=protected,policy=policy,
                           manager=manager,config=config,document=document,tmp=tmp_path)


def test_add_rule_preserves_denies_and_saves_auditable_backup(fixture):
    f=fixture; previous=f.policy.read_bytes(); policy, before=f.admin.snapshot()
    candidate=policy.with_rules([AccessRule(f.tmp/'project','full',allow_exec=False)])
    result=f.admin.save(admin_module.PolicyPlan(before,candidate,{'action':'add','path':str(f.tmp/'project'),'mode':'full'}))
    assert Path(result['backup']).read_bytes()==previous
    receipt=json.loads(Path(result['receipt']).read_text(encoding='utf-8'))
    assert receipt['state']=='committed' and receipt['before_sha256']==hashlib.sha256(previous).hexdigest()
    assert receipt['after_sha256']==hashlib.sha256(f.policy.read_bytes()).hexdigest()
    assert result['reload_required'] is True
    loaded=f.admin.load()
    assert any(r.path==f.protected and r.mode=='deny' for r in loaded.rules)
    assert any(r.path==f.tmp/'project' and not r.allow_exec for r in loaded.rules)
    assert f.config.read_text()==json.dumps(f.document)


def test_stale_preview_does_not_overwrite_external_change(fixture):
    f=fixture; policy, before=f.admin.snapshot()
    candidate=policy.with_rules([AccessRule(f.tmp/'project','read')])
    policy.with_rules([AccessRule(f.tmp/'other','read')]).save_atomic(f.policy)
    actual=f.policy.read_bytes()
    with pytest.raises(RuntimeError,match='其他操作改变'):
        f.admin.save(admin_module.PolicyPlan(before,candidate,{'action':'add'}))
    assert f.policy.read_bytes()==actual
    assert not list(f.admin.state.glob('*.before.json'))


def test_audit_commit_failure_reports_saved_policy_and_keeps_prepared_receipt(fixture,monkeypatch):
    import tiancheng_mcp.execution_paths as paths
    f=fixture; policy,before=f.admin.snapshot()
    candidate=policy.with_rules([AccessRule(f.tmp/'project','read')])
    original=paths.atomic_json
    def failing_commit(path,raw):
        if json.loads(raw).get('state')=='committed':
            raise OSError('synthetic audit storage failure')
        return original(path,raw)
    monkeypatch.setattr(paths,'atomic_json',failing_commit)
    with pytest.raises(RuntimeError,match='策略已保存'):
        f.admin.save(admin_module.PolicyPlan(before,candidate,{'action':'add'}))
    assert any(r.path==f.tmp/'project' for r in f.admin.load().rules)
    receipts=list(f.admin.state.glob('*.receipt.json'))
    assert len(receipts)==1 and json.loads(receipts[0].read_text())['state']=='prepared'
    assert len(list(f.admin.state.glob('*.before.json')))==1


def test_cancel_menu_preview_changes_neither_policy_nor_runtime(fixture,monkeypatch,capsys):
    f=fixture; before=f.policy.read_bytes()
    inputs=iter([str(f.tmp/'project'),'full','n','n','取消'])
    monkeypatch.setattr('builtins.input',lambda _:next(inputs))
    monkeypatch.setattr(f.admin,'manager_action',lambda _:pytest.fail('must not control runtime'))
    admin_module.edit_policy(f.admin,'add')
    assert f.policy.read_bytes()==before and not f.admin.state.exists()
    assert '已取消' in capsys.readouterr().out


@pytest.mark.parametrize('action',['remove','toggle'])
def test_workspace_rule_cannot_be_deleted_or_disabled(fixture,monkeypatch,action):
    f=fixture; before=f.policy.read_bytes()
    monkeypatch.setattr('builtins.input',lambda _:'1')
    with pytest.raises(ValueError,match='workspace root rule'):
        admin_module.edit_policy(f.admin,action)
    assert f.policy.read_bytes()==before


def test_cancel_restart_never_calls_manager(fixture,monkeypatch):
    monkeypatch.setattr('builtins.input',lambda _:'no')
    monkeypatch.setattr(fixture.admin,'manager_action',lambda _:pytest.fail('cancelled runtime action'))
    admin_module.runtime(fixture.admin,'restart')


def test_manager_status_does_not_expose_unselected_fields(fixture):
    result=fixture.admin.manager_action('status')
    assert result=={'ready':True,'process_running':True}
    assert 'SYNTHETIC_SECRET' not in json.dumps(result)


def test_policy_menu_explains_existing_deny_without_changing_file(fixture,monkeypatch,capsys):
    f=fixture; before=f.policy.read_bytes()
    inputs=iter(['6',str(f.protected),'read','0'])
    monkeypatch.setattr('builtins.input',lambda _:next(inputs))
    admin_module.policy_menu(f.admin)
    assert '"allowed": false' in capsys.readouterr().out
    assert f.policy.read_bytes()==before


def test_records_use_tunnel_xdg_root_instead_of_ssh_home(fixture,monkeypatch):
    from tiancheng_mcp.execution_store import ExecutionStore
    from tiancheng_mcp.execution_events import EventSink
    f=fixture; monkeypatch.setenv('XDG_STATE_HOME',str(f.tmp/'unrelated-state'))
    root=Path(f.document['runtime_root'])/'state/tiancheng-mcp/execution-records'
    store=ExecutionStore(root);sink=EventSink(store)
    context=sink.begin_invocation('read_text')
    sink.emit(context,'tool','completed',invocation_outcome='returned',operation_outcome='succeeded')
    assert store.close()=='drained'
    kind,page=f.admin.records(context.operation_id)
    assert kind=='show' and page['operation_outcome']=='succeeded' and page['record_complete']


@pytest.mark.skipif(os.name!='posix',reason='Native Linux tc entry installation')
def test_install_and_bootstrap_use_configured_python_without_service_changes(fixture):
    f=fixture; original=f.config.read_bytes(); policy=f.policy.read_bytes(); prefix=f.tmp/'bin'
    result=subprocess.run([sys.executable,'-I',str(SCRIPT),'--config',str(f.config),
                           '--manager',str(f.manager),'--prefix',str(prefix),'install'],
                          capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stdout+result.stderr
    receipt=json.loads(result.stdout);assert not receipt['service_changed']
    entry=prefix/'tc'
    status=subprocess.run([str(entry),'status'],capture_output=True,text=True,timeout=20)
    assert status.returncode==0,status.stdout+status.stderr
    assert json.loads(status.stdout)=={'ready':True,'process_running':True}
    assert f.config.read_bytes()==original and f.policy.read_bytes()==policy
    refused=subprocess.run([str(entry),'restart'],input='确认空闲并重启\n',capture_output=True,text=True,timeout=20)
    assert refused.returncode==1 and '交互动作需要终端' in json.loads(refused.stdout)['message']
    repeated=subprocess.run([sys.executable,'-I',str(SCRIPT),'--config',str(f.config),
                             '--manager',str(f.manager),'--prefix',str(prefix),'install'],
                            capture_output=True,text=True,timeout=20)
    assert repeated.returncode==1 and '入口已存在' in json.loads(repeated.stdout)['message']
    assert 'SYNTHETIC_SECRET' not in status.stdout+status.stderr
