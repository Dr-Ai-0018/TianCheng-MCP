from __future__ import annotations

import base64
import json
import time

import pytest

from tiancheng_mcp.execution_events import EventSink
from tiancheng_mcp.execution_paths import private_directory
from tiancheng_mcp.execution_query import ExecutionQuery
from tiancheng_mcp.execution_store import ExecutionStore
from tiancheng_mcp import execution_query as query_module
from record_paths import producer_dir, producer_dirs


def populated(tmp_path, producers=6):
    root = tmp_path / 'records'
    expected = set()
    for i in range(producers):
        store = ExecutionStore(root)
        sink = EventSink(store)
        context = sink.begin_invocation('query_fixture')
        sink.emit(context, 'tool', 'started')
        sink.emit(context, 'tool', 'completed', {'count': i}, operation_outcome='succeeded')
        expected.add(context.operation_id)
        assert store.close() == 'drained', store.health()
    return root, expected


def delayed_metadata(monkeypatch):
    clock = [0.0]
    original = query_module.validate_private
    def checked(*args, **kwargs):
        clock[0] += 0.006
        return original(*args, **kwargs)
    monkeypatch.setattr(query_module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(query_module, 'validate_private', checked)
    return clock


def test_metadata_budget_resumes_without_missing_or_repeating_events(tmp_path, monkeypatch):
    root, expected = populated(tmp_path)
    delayed_metadata(monkeypatch)
    query = ExecutionQuery(root)
    cursor = None
    identities = []
    operations = set()
    for _ in range(20):
        page = query.page(cursor=cursor, seconds=0.05)
        identities.extend(e['event_id'] for e in page['items'])
        operations.update(e['operation_id'] for e in page['items'] if e['operation_id'])
        assert not page['cursor_gap']
        if not page['next_cursor']:
            assert not page['scan_incomplete']
            break
        assert page['scan_incomplete']
        assert page['next_cursor'] != cursor
        cursor = page['next_cursor']
    else:
        pytest.fail('metadata cursor did not finish')
    assert operations == expected
    assert len(identities) == len(set(identities)) == 6 * 5


def test_inventory_only_timeout_has_cursor_and_cannot_claim_complete(tmp_path, monkeypatch):
    root, _ = populated(tmp_path, 1)
    clock = delayed_metadata(monkeypatch)
    query = ExecutionQuery(root)
    page = query.page(seconds=0.01)
    assert page['items'] == [] and page['scan_incomplete']
    state = json.loads(base64.urlsafe_b64decode(page['next_cursor']))
    assert state['segment'] is None and state['offset'] == 0
    clock[0] = 0
    resumed = query.page(cursor=page['next_cursor'], seconds=0.5)
    assert len(resumed['items']) == 5 and not resumed['scan_incomplete']
    with pytest.raises(ValueError, match='binding'):
        query.page({'tool': 'another'}, page['next_cursor'])


def test_status_is_paged_and_bound_separately_from_history(tmp_path, monkeypatch):
    root, _ = populated(tmp_path)
    delayed_metadata(monkeypatch)
    query = ExecutionQuery(root)
    cursor = None
    found = 0
    total = 0
    for _ in range(20):
        status = query.status(cursor=cursor, seconds=0.05)
        found += status['segment_count']
        total += status['bytes']['summary']
        assert status['counts_scope'] == 'scanned_page'
        if not status['next_cursor']:
            assert not status['scan_incomplete']
            break
        assert status['scan_incomplete']
        with pytest.raises(ValueError):
            query.page(cursor=status['next_cursor'])
        cursor = status['next_cursor']
    assert found == 6
    assert total == sum(p.stat().st_size for p in root.rglob('summary-*.jsonl'))


def test_export_refuses_unfinished_inventory_scan(tmp_path, monkeypatch):
    root, expected = populated(tmp_path, 1)
    query = ExecutionQuery(root)
    output = private_directory(tmp_path / 'export') / 'evidence.json'
    monkeypatch.setattr(query, 'page', lambda *a, **kw: {'items': [], 'quality': [],
        'scanned_bytes': 0, 'cursor_gap': False, 'scan_incomplete': True, 'next_cursor': None})
    with pytest.raises(ValueError, match='incomplete'):
        query.export(next(iter(expected)), output)
    assert not output.exists()


def test_inventory_cursor_rejects_offsets_and_foreign_store(tmp_path):
    root, _ = populated(tmp_path, 1)
    query = ExecutionQuery(root)
    producer = producer_dirs(root)[0]
    cursor = query._cursor(producer, 0, 0, {}, False, inventory=True)
    state = json.loads(base64.urlsafe_b64decode(cursor))
    state['offset'] = 1
    with pytest.raises(ValueError):
        query.page(cursor=base64.urlsafe_b64encode(json.dumps(state).encode()).decode())
    with pytest.raises(ValueError):
        ExecutionQuery(tmp_path / 'foreign').page(cursor=cursor)


def test_job_resource_resolves_original_operation_and_collisions_are_explicit(tmp_path):
    from dataclasses import replace
    root=tmp_path/'records'
    identities=[]
    for code in (0,7):
        store=ExecutionStore(root); sink=EventSink(store)
        context=replace(sink.begin_invocation('run_command'), resources={'job_id':'job_synthetic_collision'})
        sink.emit(context,'job','started')
        sink.emit(context,'job','completed',{'exit_code':code},operation_outcome='failed' if code else 'succeeded')
        sink.emit(sink.child(context),'process','completed',{'exit_code':code},operation_outcome='failed' if code else 'succeeded')
        assert store.close()=='drained'
        identities.append(context.operation_id)
    report=ExecutionQuery(root).show('job_synthetic_collision')
    assert report['ambiguous_matches'] and report['operation_outcome']=='unknown'
    assert {e['operation_id'] for e in report['resolved_operations']}==set(identities)
    assert {e['operation_outcome'] for e in report['resolved_operations']}=={'succeeded','failed'}
    assert ExecutionQuery(root).show(identities[1])['operation_outcome']=='failed'


def test_since_date_is_utc_and_offset_comparisons_work(tmp_path):
    root,_=populated(tmp_path,1)
    assert len(ExecutionQuery(root).page({'since':'2000-01-01'})['items'])==5
    assert len(ExecutionQuery(root).page({'since':'2000-01-01T00:00:00-10:00'})['items'])==5
    assert not ExecutionQuery(root).page({'since':'3000-01-01'})['items']


# Fragment readers for the control-plane request index (C2-4b-1).

def summary_segment(root):
    return next(p for p in root.rglob('summary-*.jsonl'))


def snapshot(root):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}


def wait_synced(store):
    deadline = time.monotonic() + 5
    while store.health()['written_seq'] < store.health()['observed_seq'] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert store.health()['written_seq'] == store.health()['observed_seq'], store.health()


def test_producer_names_resume_in_lexical_order_and_skip_unexpected(tmp_path):
    root, _ = populated(tmp_path, 5)
    private_directory(root / 'producers' / 'not-a-producer')
    query = ExecutionQuery(root)
    expected = sorted(p.name for p in producer_dirs(root) if p.name != 'not-a-producer')
    seen = []; after = None
    for _ in range(5):
        listing = query.producer_names(after=after, limit=2)
        assert listing['unexpected'] == 1 and not listing['truncated']
        seen.extend(listing['names'])
        if listing['complete']:
            assert listing['next_after'] is None
            break
        after = listing['next_after']
        assert after == listing['names'][-1]
    assert seen == expected
    assert ExecutionQuery(tmp_path / 'missing').producer_names() == {
        'names': [], 'next_after': None, 'complete': True, 'unexpected': 0, 'truncated': False, 'available': False}
    for after in ('../escape', 'A' * 32, 7):
        with pytest.raises(ValueError):
            query.producer_names(after=after)
    for limit in (0, 2049, True):
        with pytest.raises(ValueError):
            query.producer_names(limit=limit)


def test_truncated_producer_listing_never_completes(tmp_path, monkeypatch):
    root, _ = populated(tmp_path, 3)
    real = query_module.os.scandir
    class Many:
        def __init__(self, path): self.inner = real(path)
        def __enter__(self): return self
        def __exit__(self, *exc): self.inner.close()
        def __iter__(self): return iter(list(self.inner) * 1000)
    monkeypatch.setattr(query_module.os, 'scandir', Many)
    listing = ExecutionQuery(root).producer_names(limit=2048)
    assert listing['truncated'] and not listing['complete']


def test_manifest_and_segment_listing_bind_to_the_producer_directory(tmp_path, monkeypatch):
    root, _ = populated(tmp_path, 1)
    query = ExecutionQuery(root)
    producer = producer_dirs(root)[0].name
    manifest = query.producer_manifest(producer)
    assert manifest['closed'] and manifest['live'] is False and not manifest['shutdown_incomplete']
    health = manifest['health']
    assert health['dropped_summary'] == 0 and health['write_failure_count'] == 0
    assert health['synced_seq'] == health['written_seq'] > 0
    assert query.segment_names(producer) == {'names': ['summary-000001.jsonl'], 'truncated': False}
    stats = query.segment_stats(producer, ['summary-000001.jsonl', 'summary-000009.jsonl'])
    assert stats[0]['state'] == 'present' and stats[0]['size'] == summary_segment(root).stat().st_size
    assert stats[1] == {'name': 'summary-000009.jsonl', 'state': 'missing', 'size': None, 'mtime': None}
    assert stats[0]['mtime'] == summary_segment(root).stat().st_mtime
    assert manifest['closed_at'] is not None
    for names in ([], ['detail-000001.jsonl'], ['manifest.json'], ['summary-000001.jsonl'] * 33,
                  'summary-000001.jsonl'):
        with pytest.raises(ValueError):
            query.segment_stats(producer, names)
    # Binding failures are refused before any file is opened.
    def refuse(*args, **kwargs): raise AssertionError('file read before binding check')
    monkeypatch.setattr(query_module, 'read_json', refuse)
    monkeypatch.setattr(query_module, 'validate_private', refuse)
    for bad in ('../' + producer, producer.upper(), producer + '0', None):
        for call in (query.producer_manifest, query.segment_names):
            with pytest.raises(ValueError):
                call(bad)
        with pytest.raises(ValueError):
            query.read_segment(bad, 'summary-000001.jsonl', 0)
    for segment in ('detail-000001.jsonl', 'summary-1.jsonl', '../summary-000001.jsonl'):
        with pytest.raises(ValueError):
            query.read_segment(producer, segment, 0)
    for offset in (-1, 1.0, True):
        with pytest.raises(ValueError):
            query.read_segment(producer, 'summary-000001.jsonl', offset)


def test_manifest_identity_must_match_its_directory(tmp_path):
    root, _ = populated(tmp_path, 2)
    query = ExecutionQuery(root)
    first, second = sorted(p.name for p in producer_dirs(root))
    manifest = producer_dir(root, first) / 'manifest.json'
    document = json.loads(manifest.read_bytes())
    document['producer_id'] = second
    with manifest.open('r+b') as stream:
        stream.truncate(0)
        stream.write(json.dumps(document).encode())
    with pytest.raises(ValueError, match='manifest'):
        query.producer_manifest(first)
    assert query.producer_manifest(second)['producer_id'] == second


def test_read_segment_resumes_from_line_starts_without_gaps_or_repeats(tmp_path):
    root, _ = populated(tmp_path, 1)
    query = ExecutionQuery(root)
    segment = summary_segment(root)
    producer = segment.parent.name
    raw = segment.read_bytes()
    whole = query.read_segment(producer, segment.name, 0)
    assert whole['offset'] == whole['size'] == len(raw) and whole['tail'] is None
    assert whole['corrupt_lines'] == 0 and whole['lines'] == len(whole['events']) == raw.count(b'\n')
    first = whole['events'][0]['event_id']
    assert whole['first_event_id'] == first
    for limits in ({'max_events': 1}, {'max_bytes': 1}, {'max_bytes': 700}):
        identities = []; offset = 0
        while offset < len(raw):
            part = query.read_segment(producer, segment.name, offset, **limits)
            assert part['lines'] >= 1 and part['first_event_id'] == first
            assert raw[part['offset'] - 1:part['offset']] == b'\n'
            identities.extend(e['event_id'] for e in part['events'])
            offset = part['offset']
        assert identities == [e['event_id'] for e in whole['events']]
    expired = query.read_segment(producer, segment.name, 0, deadline=0)
    assert expired['lines'] == 1, 'an expired budget still makes one line of progress'
    assert query.read_segment(producer, segment.name, len(raw))['lines'] == 0
    with pytest.raises(ValueError, match='offset'):
        query.read_segment(producer, segment.name, len(raw) + 1)
    with pytest.raises(ValueError, match='offset'):
        query.read_segment(producer, segment.name, raw.index(b'\n'))
    for budget in ({'max_bytes': 256 * 1024 + 1}, {'max_events': 2001}, {'max_bytes': 0}):
        with pytest.raises(ValueError, match='budget'):
            query.read_segment(producer, segment.name, 0, **budget)


def test_read_segment_counts_corrupt_and_foreign_lines_and_stops_before_a_dead_tail(tmp_path):
    root, _ = populated(tmp_path, 1)
    query = ExecutionQuery(root)
    segment = summary_segment(root)
    producer = segment.parent.name
    valid = segment.read_bytes().splitlines(keepends=True)
    foreign = json.loads(valid[-1]); foreign['producer_id'] = 'f' * 32
    detail = json.loads(valid[-1]); detail['channel'] = 'detail'
    future = json.loads(valid[-1]); future['schema_version'] = 2
    with segment.open('ab') as stream:
        for line in (b'{not json\n', b'[' * 5000 + b'\n', json.dumps(foreign).encode() + b'\n',
                     json.dumps(detail).encode() + b'\n', json.dumps(future).encode() + b'\n', valid[1]):
            stream.write(line)
        complete = stream.tell()
        stream.write(valid[2].rstrip(b'\n'))
    report = query.read_segment(producer, segment.name, 0)
    assert report['corrupt_lines'] == 5
    assert len(report['events']) == len(valid) + 1
    assert report['tail'] == 'incomplete' and report['offset'] == complete
    resumed = query.read_segment(producer, segment.name, report['offset'])
    assert resumed['lines'] == 0 and resumed['tail'] == 'incomplete' and resumed['offset'] == complete


def append_recovery_fixture(segment, length, *, newline=True):
    event = json.loads(segment.read_bytes().splitlines()[1])
    event.update(event_id='a' * 32, invocation_id='b' * 32, operation_id='c' * 32,
                 seq=999, tool='after_overlong')
    with segment.open('ab') as stream:
        stream.write(b'x' * length)
        if newline:
            stream.write(b'\n' + json.dumps(event).encode() + b'\n')
    return event


def test_read_segment_skips_an_overlong_line_and_reads_the_next_event(tmp_path):
    root, _ = populated(tmp_path, 1)
    query = ExecutionQuery(root)
    segment = summary_segment(root)
    event = append_recovery_fixture(segment, query_module._LINE + 10)
    before = snapshot(root)
    report = query.read_segment(segment.parent.name, segment.name, 0)
    assert report['tail'] is None and report['recovery_offset'] is None
    assert report['corrupt_lines'] == 1
    assert report['offset'] == segment.stat().st_size
    assert report['events'][-1]['event_id'] == event['event_id']
    assert snapshot(root) == before


def test_read_segment_recovers_across_byte_and_time_limited_fragments(tmp_path):
    root, _ = populated(tmp_path, 1)
    query = ExecutionQuery(root)
    segment = summary_segment(root)
    start = segment.stat().st_size
    event = append_recovery_fixture(segment, 600 * 1024 + 17)
    raw = segment.read_bytes()
    before = snapshot(root)
    for budget in ({'max_bytes': 32 * 1024, 'max_events': 1}, {'deadline': 0}):
        offset, recovery, corrupt, ids = start, None, 0, []
        for _ in range(80):
            checkpoint = (offset, recovery)
            part = query.read_segment(segment.parent.name, segment.name, offset,
                                      recovery_offset=recovery, **budget)
            offset, recovery = part['offset'], part['recovery_offset']
            assert raw[offset - 1:offset] == b'\n'
            if 'max_bytes' in budget:
                assert part['bytes'] <= budget['max_bytes']
            if recovery is not None:
                assert offset == start and recovery > (checkpoint[1] or start)
                assert part['tail'] == 'overlong'
            corrupt += part['corrupt_lines']
            ids.extend(e['event_id'] for e in part['events'])
            if offset == len(raw):
                break
            assert (offset, recovery) != checkpoint
        else:
            pytest.fail('over-long recovery failed to finish within bounded fragments')
        assert recovery is None and corrupt == 1 and ids == [event['event_id']]
    assert snapshot(root) == before


def test_overlong_unfinished_tail_waits_then_recovers_after_append(tmp_path):
    root, _ = populated(tmp_path, 1)
    query = ExecutionQuery(root)
    segment = summary_segment(root)
    start = segment.stat().st_size
    event = append_recovery_fixture(segment, query_module._LINE + 10, newline=False)
    first = query.read_segment(segment.parent.name, segment.name, start)
    assert first['offset'] == start and first['recovery_offset'] == segment.stat().st_size
    assert first['tail'] == 'overlong' and first['corrupt_lines'] == 0
    waiting = query.read_segment(segment.parent.name, segment.name, start,
                                 recovery_offset=first['recovery_offset'])
    assert waiting['offset'] == start and waiting['recovery_offset'] == first['recovery_offset']
    assert waiting['bytes'] == 0 and waiting['tail'] == 'overlong'
    with segment.open('ab') as stream:
        stream.write(b'more\n' + json.dumps(event).encode() + b'\n')
    recovered = query.read_segment(segment.parent.name, segment.name, start,
                                   recovery_offset=waiting['recovery_offset'])
    assert recovered['recovery_offset'] is None and recovered['tail'] is None
    assert recovered['corrupt_lines'] == 1
    assert [e['event_id'] for e in recovered['events']] == [event['event_id']]


def test_recovery_requires_a_valid_offset_and_an_overlong_prefix(tmp_path):
    root, _ = populated(tmp_path, 1)
    query = ExecutionQuery(root)
    segment = summary_segment(root)
    start = segment.stat().st_size
    append_recovery_fixture(segment, 2 * query_module._LINE)
    for recovery in (-1, True, 1.0, start + 1, segment.stat().st_size + 1):
        with pytest.raises(ValueError, match='offset'):
            query.read_segment(segment.parent.name, segment.name, start, recovery_offset=recovery)
    with pytest.raises(ValueError, match='recovery'):
        query.read_segment(segment.parent.name, segment.name, 0,
                           recovery_offset=query_module._LINE + 1)
    # Recovery never relaxes the normal checkpoint's line-start requirement.
    with pytest.raises(ValueError, match='offset'):
        query.read_segment(segment.parent.name, segment.name, start + 1,
                           recovery_offset=start + query_module._LINE + 2)


def test_live_producer_appends_after_a_finished_read_are_picked_up(tmp_path):
    root = tmp_path / 'records'
    store = ExecutionStore(root)
    sink = EventSink(store)
    try:
        context = sink.begin_invocation('query_fixture')
        wait_synced(store)
        query = ExecutionQuery(root)
        producer = store.producer_id
        assert query.producer_manifest(producer)['live'] is True
        name = query.segment_names(producer)['names'][0]
        before = query.read_segment(producer, name, 0)
        assert before['tail'] is None and before['lines'] >= 2
        sink.emit(context, 'tool', 'completed', operation_outcome='succeeded')
        wait_synced(store)
        after = query.read_segment(producer, name, before['offset'])
        assert [e['phase'] for e in after['events']] == ['completed']
        assert after['first_event_id'] == before['first_event_id']
    finally:
        assert store.close() == 'drained'


def test_fragment_readers_never_write_or_start_a_store(tmp_path, monkeypatch):
    root, _ = populated(tmp_path, 2)
    before = snapshot(root)
    def forbidden(*args, **kwargs): raise AssertionError('control plane touched the writer')
    for name in ('__init__', 'publish', '_write_event', 'close'):
        monkeypatch.setattr(ExecutionStore, name, forbidden)
    query = ExecutionQuery(root)
    producers = query.producer_names()['names']
    assert len(producers) == 2
    for producer in producers:
        query.producer_manifest(producer)
        names = query.segment_names(producer)['names']
        query.segment_stats(producer, names)
        for name in names:
            query.read_segment(producer, name, 0)
    assert snapshot(root) == before
