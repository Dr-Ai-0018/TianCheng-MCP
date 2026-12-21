from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI = runpy.run_path(str(ROOT/'scripts/linux_tui.py'))
ADMIN = runpy.run_path(str(ROOT/'scripts/linux_admin.py'))


@pytest.mark.parametrize('size', [(60,20),(80,24),(100,30),(140,40)])
def test_shared_contract_all_pages_keep_selection_and_help_visible(size):
    document=UI['contract']()
    for page in document:
        items=UI['page_items'](document,page)
        for selected in range(len(items)):
            frame=UI['frame'](items,selected,['Profile 合成','本机运行 未检测','不触发探测'],page,*size)
            assert len(frame)==size[1]
            assert all(UI['width'](line)<=size[0] for _,line in frame)
            chosen=[line for style,line in frame if style=='selected']
            assert len(chosen)==1 and items[selected]['Label'] in chosen[0]
            assert 'Esc / 0' in frame[-1][1]


def test_small_terminal_and_control_sequences_never_overflow_or_inject():
    items=UI['page_items'](UI['contract'](),'main')
    assert len(UI['frame'](items,0,[],'small',20,5))==1
    assert UI['width']('中文a\u0301')==5
    assert '\x1b' not in UI['clip']('\x1b[31mHello\u202e',80)
    assert '\u202e' not in UI['clip']('\x1b[31mHello\u202e',80)


@pytest.fixture
def controller(tmp_path):
    from tiancheng_mcp.policy import AccessPolicy, AccessRule
    workspace=tmp_path/'workspace'; workspace.mkdir()
    from tiancheng_mcp.execution_paths import private_directory
    directory=private_directory(tmp_path/'private')
    policy=directory/'policy.json'
    AccessPolicy(workspace,[AccessRule(workspace,'full')]).save_atomic(policy)
    local=directory/'launcher.json'
    from tiancheng_mcp.execution_paths import atomic_json
    atomic_json(local,b'{"unrelated_secret":"SYNTHETIC_SECRET"}\n')
    config=directory/'tunnel.json'
    doc={'python':sys.executable,'workspace':str(workspace),'runtime_root':str(tmp_path/'runtime'),
         'access_policy':str(policy),'launcher_local_config':str(local), 'profile':'synthetic',
         'agent_profiles':str(directory/'profiles.json'),'agent_env_file':str(directory/'agent.env'),
         'key_file':str(directory/'key.env')}
    atomic_json(config,json.dumps(doc).encode())
    admin=ADMIN['Admin'](doc,directory/'manage.py',tmp_path/'admin-state')
    terminal=SimpleNamespace(view=lambda *_:None)
    return UI['Controller'](admin,config,terminal)


def test_agent_profile_submenu_and_shared_registration_form(controller, monkeypatch):
    ctl=controller
    local=Path(ctl.admin.config['launcher_local_config'])
    ctl.admin.config.update(agent_profiles=str(local.parent/'profiles.json'),
                            agent_env_file=str(local.parent/'agent.env'))
    pages=[]
    monkeypatch.setattr(ctl,'run',pages.append)
    ctl.dispatch('agents','8')
    assert pages==['agent_profiles']
    monkeypatch.setattr(ctl,'interact',lambda callback:callback())
    inputs=['codex-examplepool','codex',str(local.parent/'native'),'examplepool','none','env',
            'SYNTHETIC_POOL_KEY','configure','process','no','yes','取消']
    before=local.read_bytes()
    answers(monkeypatch,*inputs)
    ctl.dispatch('agent_profiles','2')
    assert local.read_bytes()==before and not Path(ctl.admin.config['agent_profiles']).exists()
    inputs[-1]='保存'
    answers(monkeypatch,*inputs)
    ctl.dispatch('agent_profiles','2')
    profile=json.loads(Path(ctl.admin.config['agent_profiles']).read_bytes())['profiles'][0]
    assert profile['name']=='codex-examplepool' and profile['provider_profile']=='examplepool'
    rule=json.loads(local.read_bytes())['environmentRouting']['rules'][0]
    assert rule['targets']=={'mcp':False,'agent_profiles':['codex-examplepool']}
    assert json.loads(local.read_bytes())['unrelated_secret']=='SYNTHETIC_SECRET'


def test_linux_environment_rejects_unregistered_target(controller,monkeypatch):
    ctl=controller
    local=Path(ctl.admin.config['launcher_local_config'])
    ctl.admin.config.update(agent_profiles=str(local.parent/'profiles.json'),
                            agent_env_file=str(local.parent/'agent.env'))
    before=local.read_bytes()
    answers(monkeypatch,'SYNTHETIC_POOL_KEY','process','no','missing')
    with pytest.raises(UI['TuiError'],match='未注册'):
        ctl.environment('6')
    assert local.read_bytes()==before


def answers(monkeypatch, *values):
    iterator=iter(values)
    monkeypatch.setattr('builtins.input',lambda _:next(iterator))


def test_cancel_configuration_leaves_files_and_audit_untouched(controller,monkeypatch):
    ctl=controller; local=Path(ctl.admin.config['launcher_local_config']); before=local.read_bytes()
    answers(monkeypatch,'minimal','取消')
    ctl.environment('1')
    assert local.read_bytes()==before
    assert not ctl.admin.state.exists()


def test_persistence_settings_preserve_unrelated_fields_and_require_save(controller,monkeypatch):
    from contextlib import nullcontext
    controller.terminal.plain=lambda:nullcontext()
    monkeypatch.setattr(controller,'interact',lambda callback:callback())
    path=Path(controller.admin.config['launcher_local_config'])
    answers(monkeypatch,'on','保存')
    controller.persistence('5')
    document=json.loads(path.read_bytes())
    assert document['persistence']['enabled'] and document['unrelated_secret']=='SYNTHETIC_SECRET'
    before=path.read_bytes()
    answers(monkeypatch,'off','取消')
    controller.persistence('5')
    assert path.read_bytes()==before


def test_cancel_inherit_never_prompts_to_save_original_document(controller,monkeypatch):
    local=Path(controller.admin.config['launcher_local_config']); before=local.read_bytes()
    answers(monkeypatch,'inherit','取消')
    controller.environment('1')
    assert local.read_bytes()==before and not controller.admin.state.exists()


def test_environment_edit_preserves_unrelated_fields_and_audits_hashes(controller,monkeypatch,capsys):
    ctl=controller; path=Path(ctl.admin.config['launcher_local_config']); before=path.read_bytes()
    answers(monkeypatch,'minimal','保存')
    ctl.environment('1')
    doc=json.loads(path.read_bytes())
    assert doc['unrelated_secret']=='SYNTHETIC_SECRET'
    assert doc['executionEnvironment']['mode']=='minimal'
    receipt=json.loads(next(ctl.admin.state.glob('*.receipt.json')).read_bytes())
    assert receipt['state']=='committed'
    assert receipt['before_sha256']==hashlib.sha256(before).hexdigest()
    assert receipt['after_sha256']==hashlib.sha256(path.read_bytes()).hexdigest()
    assert (ctl.admin.state/receipt['backup']).read_bytes()==before
    assert 'SYNTHETIC_SECRET' not in capsys.readouterr().out


def test_environment_routes_use_independent_targets_and_explicit_save(controller, monkeypatch):
    local=Path(controller.admin.config['launcher_local_config'])
    answers(monkeypatch,'CUSTOM_KEY','dotenv,process','no','codex-default','保存')
    controller.environment('6')
    routing=json.loads(local.read_bytes())['environmentRouting']
    assert routing['rules']==[{'name':'CUSTOM_KEY','sources':['dotenv','process'],
        'targets':{'mcp':False,'agent_profiles':['codex-default']}}]
    answers(monkeypatch,'windows_user,process','保存')
    controller.environment('9')
    assert json.loads(local.read_bytes())['environmentRouting']['credential_sources']==['windows_user','process']
    before=local.read_bytes()
    answers(monkeypatch,'CUSTOM_KEY','取消')
    controller.environment('7')
    assert local.read_bytes()==before
    answers(monkeypatch,'CUSTOM_KEY','保存')
    controller.environment('7')
    assert json.loads(local.read_bytes())['environmentRouting']['rules']==[]


def test_stale_confirmation_does_not_overwrite_newer_configuration(controller,monkeypatch):
    ctl=controller; path=Path(ctl.admin.config['launcher_local_config']); before=path.read_bytes()
    def confirm(*args):
        from tiancheng_mcp.execution_paths import atomic_json
        atomic_json(path,b'{"changed":true}')
        return True
    monkeypatch.setattr(ctl,'confirm',confirm)
    with pytest.raises(RuntimeError,match='configuration changed'):
        ctl.save_document(path,before,{'new':1},'test',lambda _:None)
    assert json.loads(path.read_bytes())=={'changed':True}
    assert not list(ctl.admin.state.glob('*.before.json'))


def test_private_key_change_is_backed_up_without_key_in_receipt_or_output(controller,monkeypatch,capsys):
    from tiancheng_mcp.execution_paths import atomic_json
    ctl=controller; path=Path(ctl.admin.config['key_file'])
    atomic_json(path,b'CONTROL_PLANE_API_KEY=SYNTHETIC_OLD_KEY\n')
    monkeypatch.setattr('getpass.getpass',lambda _:'SYNTHETIC_NEW_KEY')
    answers(monkeypatch,'SAVE KEY')
    ctl.key('2')
    assert path.read_bytes()==b'CONTROL_PLANE_API_KEY=SYNTHETIC_NEW_KEY\n'
    receipt=next(ctl.admin.state.glob('*.receipt.json')).read_bytes()
    assert b'SYNTHETIC' not in receipt
    assert 'SYNTHETIC' not in capsys.readouterr().out
    assert next(ctl.admin.state.glob('*.before.json')).read_bytes()==b'CONTROL_PLANE_API_KEY=SYNTHETIC_OLD_KEY\n'


def test_failed_audit_commit_reports_saved_configuration_and_keeps_prepared_evidence(controller,monkeypatch):
    from tiancheng_mcp import execution_paths
    original=execution_paths.atomic_json
    def fail_commit(path,raw):
        if path.name.endswith('.receipt.json') and json.loads(raw).get('state')=='committed':
            raise OSError('synthetic receipt failure')
        return original(path,raw)
    monkeypatch.setattr(execution_paths,'atomic_json',fail_commit)
    answers(monkeypatch,'minimal','保存')
    with pytest.raises(RuntimeError,match='配置已保存'):
        controller.environment('1')
    path=Path(controller.admin.config['launcher_local_config'])
    assert json.loads(path.read_bytes())['executionEnvironment']['mode']=='minimal'
    receipt=json.loads(next(controller.admin.state.glob('*.receipt.json')).read_bytes())
    assert receipt['state']=='prepared'
    assert receipt['candidate_sha256']==hashlib.sha256(path.read_bytes()).hexdigest()


def test_profile_refuses_to_guess_existing_capabilities(controller,monkeypatch):
    before=controller.config_path.read_bytes()
    with pytest.raises(RuntimeError,match='禁止猜测'):
        controller.profile('4')
    assert controller.config_path.read_bytes()==before


def test_curses_navigation_fetches_status_once_and_restores_terminal(tmp_path):
    if os.name!='posix': pytest.skip('native Linux curses / PTY')
    import fcntl
    import pty
    import select
    import struct
    import subprocess
    import signal
    import termios
    import time
    result=tmp_path/'navigation.json'
    code='''
import curses,json,runpy,sys
from pathlib import Path
ui=runpy.run_path(sys.argv[1]); calls=[]
def main(screen):
    curses.noecho();curses.cbreak()
    terminal=ui['Terminal'](screen,curses)
    def status(): calls.append('status');return ['合成 Profile','未连接','只读导航']
    items=ui['page_items'](ui['contract'](),'main')
    choice=terminal.choose('main',items,'合成测试',status)
    Path(sys.argv[2]).write_text(json.dumps({'choice':choice,'calls':calls,'size':list(screen.getmaxyx())}))
curses.wrapper(main)
'''
    master,slave=pty.openpty()
    original=termios.tcgetattr(slave)
    fcntl.ioctl(slave,termios.TIOCSWINSZ,struct.pack('HHHH',24,80,0,0))
    process=subprocess.Popen([sys.executable,'-c',code,str(ROOT/'scripts/linux_tui.py'),str(result)],
                             stdin=slave,stdout=slave,stderr=slave,env={**os.environ,'TERM':'xterm-256color','LC_ALL':'C.UTF-8'})
    output=b''
    try:
        deadline=time.monotonic()+15
        stage=0
        while time.monotonic()<deadline and process.poll() is None:
            if select.select([master],[],[],.1)[0]:
                output+=os.read(master,65536)
                if stage==0 and b'Profile' in output:
                    os.write(master,b'h');stage=1
                elif stage==1 and b'PgUp' in output:
                    fcntl.ioctl(slave,termios.TIOCSWINSZ,struct.pack('HHHH',30,100,0,0))
                    os.kill(process.pid,signal.SIGWINCH)
                    # Return from help, then application-mode End and Enter.
                    os.write(master,b'\r\x1bOF\r');stage=2
        assert process.wait(timeout=2)==0,output[-4000:]
        assert json.loads(result.read_text())=={'choice':'B','calls':['status'],'size':[30,100]}
        assert termios.tcgetattr(slave)==original
    finally:
        if process.poll() is None: process.kill();process.wait()
        os.close(master);os.close(slave)
