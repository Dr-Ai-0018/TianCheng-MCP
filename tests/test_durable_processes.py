import time
import pytest
from tiancheng_mcp import process_manager
from tiancheng_mcp.service import TianChengService
from test_processes import _wait_for_exit


def enabled(workspace,tmp_path):
    return TianChengService(workspace,tmp_path/'audit',allow_exec=True,
        persistence_config={'enabled':True},runtime_state_directory=tmp_path/'runtime')


def test_process_history_output_and_idempotency_survive_restart(workspace,tmp_path):
    first=enabled(workspace,tmp_path)
    args=['-c',"from pathlib import Path; Path('count.txt').write_text('one'); print('kept-output')"]
    process=first.start_process('python',args,idempotency_key='process-once')['process_id']
    _wait_for_exit(first,process);first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        status=second.process_status(process)
        assert status['historical'] and not status['running'] and status['pid'] is None
        assert status['state']=='exited'
        output=second.process_output(process)
        assert 'kept-output' in output['stdout']
        assert output['result_projection']['cursor_scope']=='persistent_projection'
        assert second.start_process('python',args,idempotency_key='process-once')['process_id']==process
        assert second.processes.slots.active_count==0
        assert second.list_processes()['count']==1
        with pytest.raises(PermissionError,match='old PIDs'):second.stop_process(process)
        with pytest.raises(PermissionError):second.process_input(process,'must not reach a PID')
        with pytest.raises(ValueError,match='different operation'):
            second.start_process('python',['-c','print(2)'],idempotency_key='process-once')
        assert (workspace/'count.txt').read_text()=='one'
    finally:second.shutdown()


def test_process_intent_failure_does_not_spawn_and_snapshot_failure_does_not_stop_drain(workspace,tmp_path,monkeypatch):
    instance=enabled(workspace,tmp_path)
    try:
        original=instance.runtime_store.reserve_task
        def fail(*args,**kwargs):raise OSError('storage unavailable')
        monkeypatch.setattr(instance.runtime_store,'reserve_task',fail)
        with pytest.raises(OSError):
            instance.start_process('python',['-c',"open('forbidden.txt','w').write('bad')"])
        assert not (workspace/'forbidden.txt').exists() and instance.processes.slots.active_count==0
        monkeypatch.setattr(instance.runtime_store,'reserve_task',original)
        monkeypatch.setattr(instance,'_save_runtime_process',fail)
        process=instance.start_process('python',['-c',"print('x'*70000)"])['process_id']
        _wait_for_exit(instance,process)
        assert instance.process_output(process,max_bytes=100000)['stdout_bytes_total']>=70000
        assert instance.runtime_state_health()['service_error_type']=='OSError'
    finally:instance.shutdown()


def test_unconfirmed_process_history_cannot_control_reused_pid(workspace,tmp_path,monkeypatch):
    first=enabled(workspace,tmp_path)
    process='f'*32
    metadata=first._runtime_process_intent(process,'python','.',60)
    metadata['status']['pid']=1234
    first.runtime_store.reserve_task('process',process,metadata)
    first.shutdown()
    second=enabled(workspace,tmp_path)
    try:
        monkeypatch.setattr(process_manager,'_stop_running',lambda *a,**k:pytest.fail('old PID controlled'))
        assert second.process_status(process)['state']=='outcome_unknown'
        assert second.process_status(process)['historical_pid']==1234
        with pytest.raises(PermissionError):second.stop_process(process)
        with pytest.raises(PermissionError):second.process_input(process,'bad')
    finally:second.shutdown()


def test_small_persistence_budget_keeps_live_output_and_terminal_history(workspace,tmp_path):
    def open_instance():
        return TianChengService(workspace,tmp_path/'audit',allow_exec=True,
            persistence_config={'enabled':True,'result_bytes':128},runtime_state_directory=tmp_path/'runtime')
    first=open_instance()
    process=first.start_process('python',['-c',"print('x'*2048)"])['process_id']
    _wait_for_exit(first,process)
    assert len(first.process_output(process)['stdout'])>=2048
    first.shutdown()
    second=open_instance()
    try:
        status=second.process_status(process)
        assert status['state']=='exited' and status['result_availability']=='not_captured'
        assert status['result_unavailable_reason']=='persistent_byte_budget'
    finally:second.shutdown()
