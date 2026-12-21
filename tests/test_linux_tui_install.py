from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import runpy
import sys

import pytest

ROOT=Path(__file__).resolve().parents[1]
INSTALLER=runpy.run_path(str(ROOT/'scripts/install_linux_tui.py'))


@pytest.fixture
def installation(tmp_path):
    from tiancheng_mcp.execution_paths import private_directory,atomic_json
    config_dir=private_directory(tmp_path/'config')
    admin=private_directory(config_dir/'admin-menu')
    prefix=private_directory(tmp_path/'bin')
    workspace=tmp_path/'workspace';workspace.mkdir()
    config=config_dir/'tunnel.json';manager=config_dir/'manage.py';entry=prefix/'tc';script=admin/'linux_admin.py'
    document={'python':sys.executable,'workspace':str(workspace),'access_policy':str(config_dir/'policy.json'),
              'runtime_root':str(tmp_path/'runtime'),'launcher_local_config':str(config_dir/'launcher.json')}
    runtime=runpy.run_path(str(ROOT/'scripts/linux_tunnel_runtime.py'))
    for field in runtime['PATH_FIELDS']:
        document.setdefault(field,str(config_dir/field))
    document.update(alias='synthetic',profile='synthetic',tunnel_id='tunnel_synthetic')
    values={'config':json.dumps(document).encode(),'manager':b'# Synthetic manager; no service calls\n',
            'entry':('#!/bin/sh\n'+INSTALLER['MARKER']+'\n').encode(),'script':b'# Synthetic previous admin\n'}
    paths=dict(config=config,manager=manager,entry=entry,script=script)
    for name,path in paths.items():atomic_json(path,values[name])
    entry.chmod(0o700)
    return paths,values,{name:hashlib.sha256(raw).hexdigest() for name,raw in values.items()}


def upgrade(installation):
    paths,_,expected=installation
    return INSTALLER['upgrade'](paths['config'],paths['manager'],paths['entry'].parent,expected,
        {'allow_exec':True,'allow_external_grants':False,'allow_policy_hot_reload':False},source=ROOT/'scripts')


def test_upgrade_preserves_capabilities_and_old_files_without_service_calls(installation):
    paths,originals,_=installation
    result=upgrade(installation)
    assert result['installed'] and result['service_restarted'] is False
    config=json.loads(paths['config'].read_bytes())
    assert config['capabilities']==result['capabilities_preserved']
    assert paths['script'].read_bytes()==originals['script']
    assert b'runpy.run_path' in paths['manager'].read_bytes()
    assert b'tui-' in paths['entry'].read_bytes()
    receipt=Path(result['receipt']);data=json.loads(receipt.read_bytes())
    assert data['state']=='committed'
    for name,raw in originals.items(): assert (receipt.parent/(name+'.before')).read_bytes()==raw


def test_upgrade_refuses_changed_existing_file_before_writing(installation):
    paths,originals,_=installation
    from tiancheng_mcp.execution_paths import atomic_json
    atomic_json(paths['manager'],b'# changed by another owner\n')
    with pytest.raises(ValueError,match='managed file changed'):
        upgrade(installation)
    for name in ('config','entry','script'):assert paths[name].read_bytes()==originals[name]
    assert not list(paths['config'].parent.glob('admin-menu/tui-*'))


def test_partial_upgrade_failure_restores_all_modified_files(installation,monkeypatch):
    from tiancheng_mcp import execution_paths
    original=execution_paths.atomic_json
    paths,originals,_=installation
    def failure(path,raw):
        if path==paths['entry'] and raw!=originals['entry']:raise OSError('synthetic disk error')
        return original(path,raw)
    monkeypatch.setattr(execution_paths,'atomic_json',failure)
    with pytest.raises(OSError,match='synthetic disk'):
        upgrade(installation)
    for name,path in paths.items():assert path.read_bytes()==originals[name]
    receipt=next(paths['config'].parent.parent.glob('tc-admin/install-*/receipt.json'))
    assert json.loads(receipt.read_bytes())['state']=='rolled_back'


@pytest.mark.skipif(os.name!='posix',reason='native Linux installed tc and manager')
def test_upgraded_entry_and_manager_really_execute_with_preserved_flags(installation):
    import shlex
    import subprocess
    from tiancheng_mcp.execution_paths import atomic_json
    paths,originals,expected=installation
    config=json.loads(paths['config'].read_bytes())
    capture=paths['config'].parent/'captured.json'
    client=Path(config['client'])
    client.write_text('#!/usr/bin/env python3\nimport json,sys\n'
        +f'with open({str(capture)!r},"w") as stream: json.dump(sys.argv[1:],stream)\n'
        +'print(json.dumps({"ready":True,"process_running":True,"private":"SYNTHETIC_SECRET"}))\n')
    client.chmod(0o700)
    atomic_json(Path(config['key_file']),b'CONTROL_PLANE_API_KEY=SYNTHETIC_SECRET\n')
    upgrade(installation)
    status=subprocess.run([str(paths['entry']),'status'],capture_output=True,text=True,timeout=20)
    assert status.returncode==0,status.stdout+status.stderr
    assert json.loads(status.stdout)=={'ready':True,'process_running':True}
    assert 'SYNTHETIC_SECRET' not in status.stdout+status.stderr
    connect=subprocess.run([sys.executable,'-I',str(paths['manager']),'connect'],capture_output=True,text=True,timeout=20)
    assert connect.returncode==0,connect.stdout+connect.stderr
    args=json.loads(capture.read_bytes())
    mcp=shlex.split(args[args.index('--mcp-command')+1])
    assert mcp.count('--allow-exec')==1
    assert '--allow-external-grants' not in mcp and '--allow-policy-hot-reload' not in mcp
    assert 'SYNTHETIC_SECRET' not in ' '.join(args)+connect.stdout+connect.stderr
