"""``records recent`` lists the newest calls of all runs from the project's request index."""
from __future__ import annotations

from tiancheng_mcp.control_api import records_recent
from tiancheng_mcp.execution_events import EventSink
from tiancheng_mcp.execution_store import ExecutionStore
from tiancheng_mcp.execution_view import report_lines


def _call(store: ExecutionStore, tool: str, outcome: str) -> None:
    sink = EventSink(store)
    context = sink.begin_invocation(tool)
    sink.emit(context, 'tool', 'received')
    sink.emit(context, 'tool', 'completed', {}, operation_outcome=outcome)


def test_recent_comes_from_the_index_newest_first_and_only_for_the_projects_own_records(tmp_path) -> None:
    project = tmp_path / 'project'
    root = project / 'state' / 'execution-records'
    first = ExecutionStore(root, producer_origin='supervisor')
    _call(first, 'list_dir', 'succeeded')
    assert first.close() == 'drained'
    second = ExecutionStore(root, producer_origin='supervisor')  # a later tc start
    _call(second, 'run_command', 'failed')
    _call(second, 'read_text', 'succeeded')
    assert second.close() == 'drained'
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    config = {'workspace': str(workspace), 'observability': {'mode': 'summary', 'storageRoot': str(root)}}

    report = records_recent.recent(project, None, config, root, limit=50, filters={})
    assert report['source'] == 'request_index' and not report['scan_incomplete']
    tools = [call['tool'] for call in report['calls']]  # the second start's two calls share one clock tick
    assert set(tools[:2]) == {'read_text', 'run_command'} and tools[2] == 'list_dir'
    assert report['calls'][0]['run_id'] == second.run_id and report['total'] == 3
    failed = records_recent.recent(project, None, config, root, limit=50, filters={'status': 'failed'})
    assert [call['tool'] for call in failed['calls']] == ['run_command']
    assert records_recent.recent(project, None, config, root, limit=1, filters={'tool': 'list_dir'})['calls'][0][
        'run_id'] == first.run_id
    text = '\n'.join(report_lines('recent', report))
    assert '合计 3 条' in text and text.index('read_text') < text.index('list_dir')

    # Records outside the project's state folder, or a filter the index lacks: the caller scans instead.
    elsewhere = tmp_path / 'other'
    assert records_recent.recent(elsewhere, None, config, root, limit=50, filters={}) is None
    assert records_recent.recent(project, None, config, root, limit=50, filters={'provider': 'x'}) is None
    assert not (elsewhere / 'state').exists()
