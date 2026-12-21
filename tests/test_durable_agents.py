import json
import sys
import time
import os
from pathlib import Path
import pytest
from tiancheng_mcp.service import TianChengService
from tiancheng_mcp.agents import AgentProfileRegistry
from test_agents import _FakeAdapter


def enabled(workspace,tmp_path):
    script=tmp_path/'provider.py'
    if not script.exists():
        script.write_text('import sys\n'
            'print("SESSION:"+("native_stable" if sys.argv[1]=="new" else sys.argv[1]),flush=True)\n'
            'print("MESSAGE:reply-"+sys.argv[2],flush=True)\n',encoding='utf-8')
    instance=TianChengService(workspace,tmp_path/'audit',allow_exec=True,persistence_config={'enabled':True},
        runtime_state_directory=tmp_path/'runtime',access_policy_path=tmp_path/'policy.json',
        command_policy_path=tmp_path/'commands.json',agent_source_policy_path=tmp_path/'sources.json',
        agent_catalog_path=tmp_path/'catalog.sqlite3',agent_env_file=tmp_path/'agent.env',
        observability_config={'mode':'off'})
    adapter=_FakeAdapter()
    instance.agent_profiles=AgentProfileRegistry({'fake-agent':[sys.executable,str(script)]},adapters=[adapter])
    instance._exec_commands['fake-agent']=[sys.executable,str(script)]
    return instance


def finished(instance,session,run):
    for _ in range(100):
        result=instance.agent_run_result(session,run)
        if result['result_ready']:return result
        time.sleep(.05)
    raise AssertionError('Synthetic provider did not finish')


def test_original_agent_ids_results_events_and_explicit_continuation(workspace,tmp_path):
    first=enabled(workspace,tmp_path)
    session=first.agent_session_create('fake-default')['session_id']
    run=first.agent_run_start(session,'first',idempotency_key='one-run')['run_id']
    result=finished(first,session,run)
    assert result['result']=='reply-first'
    first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        historical=second.agent_run_result(session,run)
        assert historical['result']==result['result'] and historical['historical']
        assert not second.agent_session_inspect(session)['closed']
        events=second.agent_run_events(session,run)['events']
        assert events and events[-1]['seq']<historical['next_seq']
        repeated=second.agent_run_start(session,'first',idempotency_key='one-run')
        assert repeated['run_id']==run and repeated['reused']
        continued=second.agent_run_start(session,'second')['run_id']
        assert continued!=run and finished(second,session,continued)['result']=='reply-second'
        assert second.agent_session_inspect(session)['native_session_id']=='native_stable'
        assert second.agent_session_inspect(session)['run_count']==2
        with pytest.raises(ValueError,match='different operation'):
            second.agent_run_start(session,'different',idempotency_key='one-run')
    finally:second.shutdown()


def test_closed_session_and_unfinished_intent_stay_closed_or_unknown(workspace,tmp_path):
    first=enabled(workspace,tmp_path)
    session=first.agent_session_create('fake-default')['session_id']
    first.agent_session_close(session)
    first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        assert second.agent_session_inspect(session)['closed']
        with pytest.raises(PermissionError):second.agent_run_start(session,'must not execute')
        open_session=second.agent_session_create('fake-default')['session_id']
        run='run_'+'a'*32
        second.runtime_store.reserve_task('run',run,{'operation':'test','session_id':open_session,
            'authority':second._runtime_scope(),'state':'starting'})
    finally:second.shutdown()
    third=enabled(workspace,tmp_path)
    try:
        status=third.agent_run_inspect(open_session,run)
        assert status['state']=='outcome_unknown' and status['result_ready']
        assert status['recovery_reason']=='server_restart'
        assert not status['live_control_available']
        assert third.agent_run_cancel(open_session,run)['already_finished']
    finally:third.shutdown()


def test_session_save_failure_leaves_no_memory_ghost(workspace,tmp_path,monkeypatch):
    instance=enabled(workspace,tmp_path)
    try:
        def fail(*args,**kwargs):raise OSError('synthetic storage fault')
        monkeypatch.setattr(instance.runtime_store,'put',fail)
        with pytest.raises(OSError):instance.agent_session_create('fake-default')
        assert not instance._agent_sessions
    finally:instance.shutdown()


def test_started_run_survives_snapshot_failure(workspace,tmp_path,monkeypatch):
    instance=enabled(workspace,tmp_path)
    try:
        session=instance.agent_session_create('fake-default')['session_id']
        def fail(*args,**kwargs):raise OSError('synthetic post-launch fault')
        monkeypatch.setattr(instance,'_save_runtime_run',fail)
        run=instance.agent_run_start(session,'executed')['run_id']
        assert finished(instance,session,run)['result']=='reply-executed'
        assert instance.runtime_state_health()['service_error_type']=='OSError'
    finally:instance.shutdown()


def test_concurrent_durable_run_admission_is_transactional(workspace,tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    instance=enabled(workspace,tmp_path)
    try:
        session=instance.agent_session_create('fake-default')['session_id']
        def admit(index):
            try:
                instance.runtime_store.reserve_task('run','run_'+format(index,'032x'),
                    {'operation':'agent_run:'+session,'session_id':session})
                return True
            except RuntimeError:return False
        with ThreadPoolExecutor(max_workers=4) as pool:
            assert sum(pool.map(admit,range(4)))==1
    finally:instance.shutdown()


def test_current_run_can_still_be_cancelled_after_authority_changes(workspace,tmp_path):
    from tiancheng_mcp.policy import AccessPolicy,AccessRule
    script=tmp_path/'provider.py'
    script.write_text('import time\nprint("SESSION:native_stable",flush=True)\ntime.sleep(60)\n',encoding='utf-8')
    instance=enabled(workspace,tmp_path)
    try:
        session=instance.agent_session_create('fake-default')['session_id']
        run=instance.agent_run_start(session,'wait')['run_id']
        instance.access_policy=AccessPolicy(workspace,[AccessRule(workspace,'read')])
        with pytest.raises(PermissionError):instance.agent_run_result(session,run)
        cancelled=instance.agent_run_cancel(session,run)
        assert cancelled['state']=='cancelled' and not cancelled['already_finished']
        assert instance.processes.slots.active_count==0
    finally:instance.shutdown()


def test_original_run_keeps_its_native_binding_after_session_advances(workspace,tmp_path):
    script=tmp_path/'provider.py'
    script.write_text('import sys\nprint("SESSION:native-"+sys.argv[2],flush=True)\n'
        'print("MESSAGE:reply-"+sys.argv[2],flush=True)\n',encoding='utf-8')
    first=enabled(workspace,tmp_path)
    session=first.agent_session_create('fake-default')['session_id']
    run=first.agent_run_start(session,'first')['run_id']
    assert finished(first,session,run)['native_session_id']=='native-first'
    next_run=first.agent_run_start(session,'second')['run_id']
    assert finished(first,session,next_run)['native_session_id']=='native-second'
    assert first.agent_run_result(session,run)['native_session_id']=='native-first'
    first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        assert second.agent_session_inspect(session)['native_session_id']=='native-second'
        assert second.agent_run_result(session,run)['native_session_id']=='native-first'
        assert second.agent_run_events(session,run)['native_session_id']=='native-first'
    finally:second.shutdown()


def test_replaced_session_directory_does_not_gain_continuation(workspace,tmp_path):
    (workspace/'project').mkdir()
    first=enabled(workspace,tmp_path)
    session=first.agent_session_create('fake-default',cwd='project')['session_id']
    (workspace/'project').rename(workspace/'previous-project');(workspace/'project').mkdir()
    try:
        with pytest.raises(PermissionError,match='directory identity changed'):
            first.agent_run_start(session,'must not execute')
        assert not first.processes.records
    finally:first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        with pytest.raises(PermissionError,match='directory identity changed'):
            second.agent_run_start(session,'still must not execute')
    finally:second.shutdown()


@pytest.mark.skipif(os.name!='nt',reason='Windows Job Object closes synthetic children when owner is killed')
def test_killed_service_recovers_original_run_without_relaunch(workspace,tmp_path):
    import subprocess,threading,queue
    script=tmp_path/'provider.py'
    script.write_text('import time\nprint("SESSION:native_stable",flush=True)\n'
        'print("MESSAGE:observed-before-crash",flush=True)\ntime.sleep(60)\n',encoding='utf-8')
    code='''import sys,json,time
from pathlib import Path
sys.path.insert(0,sys.argv[3])
from test_durable_agents import enabled
service=enabled(Path(sys.argv[1]),Path(sys.argv[2]))
session=service.agent_session_create('fake-default')['session_id']
run=service.agent_run_start(session,'crash',idempotency_key='crash-once')['run_id']
deadline=time.monotonic()+10
while True:
    status=service.agent_run_inspect(session,run)
    if status['native_session_id'] and status['next_seq']:
        print(json.dumps({'session':session,'run':run}),flush=True)
        break
    if time.monotonic()>deadline:raise RuntimeError('synthetic provider did not become ready')
    time.sleep(.02)
time.sleep(60)
'''
    child=subprocess.Popen([sys.executable,'-c',code,str(workspace),str(tmp_path),str(Path(__file__).parent)],
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    output=queue.Queue()
    reader=threading.Thread(target=lambda:output.put(child.stdout.readline()),daemon=True);reader.start()
    try:
        ids=json.loads(output.get(timeout=30))
    finally:
        child.kill();child.communicate(timeout=10);reader.join(timeout=2)
    second=enabled(workspace,tmp_path)
    try:
        historical=second.agent_run_result(ids['session'],ids['run'])
        assert historical['state']=='outcome_unknown' and historical['recovery_reason']=='server_restart'
        assert historical['historical'] and not historical['live_control_available']
        reused=second.agent_run_start(ids['session'],'crash',idempotency_key='crash-once')
        assert reused['run_id']==ids['run'] and reused['reused']
        assert not second.processes.records and second.processes.slots.active_count==0
    finally:second.shutdown()


def test_authority_fingerprints_are_stable_across_hash_seeds(workspace,tmp_path):
    import subprocess
    code='''import sys,json
from pathlib import Path
sys.path.insert(0,sys.argv[3])
from test_durable_agents import enabled
service=enabled(Path(sys.argv[1]),Path(sys.argv[2]))
try:print(json.dumps([service._runtime_fingerprint(),service._runtime_profile_signature('fake-default')]))
finally:service.shutdown()
'''
    signatures=[]
    for seed in ('1','2','3'):
        result=subprocess.run([sys.executable,'-c',code,str(workspace),str(tmp_path),str(Path(__file__).parent)],
            env={**os.environ,'PYTHONHASHSEED':seed},capture_output=True,text=True,timeout=30)
        assert result.returncode==0,result.stderr
        signatures.append(json.loads(result.stdout))
    assert signatures[0]==signatures[1]==signatures[2]


def test_historical_session_queries_do_not_exhaust_live_session_cache(workspace,tmp_path):
    first=enabled(workspace,tmp_path)
    ids=[]
    try:
        for _ in range(130):
            session=first.agent_session_create('fake-default')['session_id']
            ids.append(session)
            first.agent_session_close(session)
    finally:first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        for session_id in ids:
            assert second.agent_session_inspect(session_id)['closed']
        fresh=second.agent_session_create('fake-default')
        assert fresh['session_id'] not in ids
    finally:second.shutdown()


def test_session_list_skips_history_whose_cwd_was_deleted(workspace,tmp_path):
    (workspace/'gone').mkdir()
    first=enabled(workspace,tmp_path)
    try:
        kept=first.agent_session_create('fake-default')['session_id']
        lost=first.agent_session_create('fake-default',cwd='gone')['session_id']
        for session_id in (kept,lost):first.agent_session_close(session_id)
    finally:first.shutdown()
    (workspace/'gone').rmdir()
    second=enabled(workspace,tmp_path)
    try:
        page=second.agent_session_list()
        listed={item['session_id'] for item in page['sessions']}
        assert kept in listed and lost not in listed and page['unavailable_skipped']==1
    finally:second.shutdown()


def _historical_run(workspace,tmp_path,cwd='.'):
    first=enabled(workspace,tmp_path)
    session=first.agent_session_create('fake-default',cwd=cwd)['session_id']
    run=first.agent_run_start(session,'first')['run_id']
    assert finished(first,session,run)['result']=='reply-first'
    first.shutdown()
    return session,run


def _with_rule(instance,path,mode='read'):
    from tiancheng_mcp.policy import AccessPolicy,AccessRule
    instance.access_policy=AccessPolicy(instance.jail.root,[*instance.access_policy.rules,AccessRule(path,mode)])


def test_unrelated_rule_and_profile_keep_history_and_live_results(workspace,tmp_path,monkeypatch):
    import dataclasses
    session,run=_historical_run(workspace,tmp_path)
    unrelated=tmp_path/'unrelated-dir';unrelated.mkdir()
    second=enabled(workspace,tmp_path)
    try:
        _with_rule(second,unrelated)
        registry=second.agent_profiles;names=registry.names;get=registry.get
        extra=dataclasses.replace(get('fake-default'),name='temp-like')
        monkeypatch.setattr(registry,'names',lambda:[*names(),'temp-like'])
        monkeypatch.setattr(registry,'get',lambda n:extra if n=='temp-like' else get(n))
        assert second.agent_run_result(session,run)['result']=='reply-first'
        live=second.agent_run_start(session,'second')['run_id']
        other=tmp_path/'another-dir';other.mkdir();_with_rule(second,other)
        assert finished(second,session,live)['result']=='reply-second'
    finally:second.shutdown()


def test_tightened_cwd_rule_rejects_history_with_reason(workspace,tmp_path):
    from tiancheng_mcp.policy import AccessPolicy,AccessRule
    from tiancheng_mcp.durable_runtime import RuntimeAuthorityError
    session,run=_historical_run(workspace,tmp_path)
    second=enabled(workspace,tmp_path)
    try:
        second.access_policy=AccessPolicy(workspace,[AccessRule(workspace,'read')])
        with pytest.raises(RuntimeAuthorityError,match=r'reason=authority_rule_changed') as caught:
            second.agent_run_result(session,run)
        assert caught.value.reason=='authority_rule_changed'
    finally:second.shutdown()


def test_profile_change_rejects_history_with_reason(workspace,tmp_path,monkeypatch):
    import dataclasses
    session,run=_historical_run(workspace,tmp_path)
    second=enabled(workspace,tmp_path)
    try:
        registry=second.agent_profiles;get=registry.get
        changed=dataclasses.replace(get('fake-default'),provider_profile='changed-profile')
        monkeypatch.setattr(registry,'get',lambda n:changed if n=='fake-default' else get(n))
        with pytest.raises(PermissionError,match=r'reason=profile_changed'):
            second.agent_run_result(session,run)
    finally:second.shutdown()


def test_legacy_scope_is_rejected_with_reason(workspace,tmp_path):
    instance=enabled(workspace,tmp_path)
    try:
        with pytest.raises(PermissionError,match=r'reason=legacy_authority'):
            instance._authorize_runtime_result({'policy':'old-global-hash'})
    finally:instance.shutdown()


def test_file_job_binds_only_rules_on_its_path(workspace,tmp_path):
    (workspace/'a').mkdir();(workspace/'b').mkdir();(workspace/'a'/'x.txt').write_text('x',encoding='utf-8')
    first=enabled(workspace,tmp_path)
    first.run_with_fallback('list_dir','a',lambda:first.list_dir('a',1))
    job=first.jobs.list()['jobs'][0]['job_id'];first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        _with_rule(second,workspace/'b');second.allow_exec=False
        assert second.job_result(job)['state']=='succeeded'
        _with_rule(second,workspace/'a')
        with pytest.raises(PermissionError,match=r'reason=authority_rule_changed'):second.job_result(job)
    finally:second.shutdown()


def test_exec_disabled_rejects_process_history_with_reason(workspace,tmp_path):
    first=enabled(workspace,tmp_path)
    started=first.start_process('python',['-c','print("done")'],max_runtime_seconds=20)
    process=started['process_id']
    for _ in range(200):
        if not first.process_status(process)['running']:break
        time.sleep(.05)
    first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        assert second.process_status(process)['historical']
        second.allow_exec=False
        with pytest.raises(PermissionError,match=r'reason=exec_disabled'):second.process_status(process)
    finally:second.shutdown()


def test_disabling_an_absolute_path_command_rejects_its_history(workspace,tmp_path):
    write=lambda **doc:(tmp_path/'commands.json').write_text(json.dumps({'schema_version':1,'preset':'unrestricted',**doc}),encoding='utf-8')
    write()
    first=enabled(workspace,tmp_path)
    process=first.start_process(sys.executable,['-c','print("done")'],max_runtime_seconds=20)['process_id']
    for _ in range(200):
        if not first.process_status(process)['running']:break
        time.sleep(.05)
    first.shutdown()
    write(disable=['node'])
    second=enabled(workspace,tmp_path)
    try:assert second.process_status(process)['historical']
    finally:second.shutdown()
    write(disable=[Path(sys.executable).stem])
    third=enabled(workspace,tmp_path)
    try:
        with pytest.raises(PermissionError,match='COMMAND_DISABLED'):
            third.start_process(sys.executable,['-c','print(2)'],max_runtime_seconds=20)
        with pytest.raises(PermissionError,match=r'reason=command_policy_changed'):third.process_status(process)
    finally:third.shutdown()
