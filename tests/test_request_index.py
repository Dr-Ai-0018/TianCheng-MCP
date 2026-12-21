from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import types

import pytest

from tiancheng_mcp import execution_query as query_module
from tiancheng_mcp.control_api import request_index as index_module, request_phases as phases_module, request_runs as runs_module
from tiancheng_mcp.control_api.request_index import IndexUnavailable, RequestIndex, index_directory
from tiancheng_mcp.execution_events import EventSink
from tiancheng_mcp.execution_paths import FileLock, atomic_json
from tiancheng_mcp.execution_query import ExecutionQuery
from tiancheng_mcp.execution_store import ExecutionStore, StoreLimits, encoded
from record_paths import producer_dir, producer_dirs


def closed_producer(root, calls=1, *, limits=None):
    store = ExecutionStore(root, limits=limits)
    sink = EventSink(store)
    for i in range(calls):
        context = sink.begin_invocation('index_fixture')
        sink.emit(context, 'tool', 'started')
        sink.emit(context, 'tool', 'completed', {'count': i}, operation_outcome='succeeded')
    wait_synced(store)  # close() waits at most 2 s; rotation on Windows can take longer
    assert store.close() == 'drained', store.health()
    return store.producer_id


def wait_synced(store):
    deadline = time.monotonic() + 30
    while store.health()['synced_seq'] < store.health()['observed_seq'] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert store.health()['synced_seq'] == store.health()['observed_seq'], store.health()


def build(tmp_path, root, clock=None):
    directory = index_directory(tmp_path / 'state', records_root=root)
    return RequestIndex(directory, ExecutionQuery(root), **({'clock': clock} if clock else {}))


def settle(index, rounds=50, seconds=0.5):
    for _ in range(rounds):
        report = index.catch_up(seconds)
        if report['caught_up']:
            return report
    pytest.fail(f'index did not catch up: {report}')


def rows(index, sql, *args):
    db = sqlite3.connect(index.path)
    try:
        return db.execute(sql, args).fetchall()
    finally:
        db.close()


def facts(index):
    return set(rows(index, 'SELECT producer_id, seq FROM facts'))


def expected_facts(root):
    """(producer, seq) of every summary line that carries an invocation id."""
    found = set()
    for path in root.rglob('summary-*.jsonl'):
        for line in path.read_bytes().splitlines():
            event = json.loads(line)
            if event.get('invocation_id'):
                found.add((event['producer_id'], event['seq']))
    return found


def bump_retention(root, generation):
    atomic_json(root / 'retention.json', encoded({'schema_version': 1, 'generation': generation,
                                                  'removed_segments_total': generation}))


def fake_time(monkeypatch):
    """One clock for the scheduler and the segment reader; real time keeps running for the store."""
    clock = [1000.0]
    fake = types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time, sleep=time.sleep)
    monkeypatch.setattr(index_module, 'time', fake)
    monkeypatch.setattr(query_module, 'time', fake)
    return clock


def charged(clock, function, seconds):
    def call(*args, **kwargs):
        clock[0] += seconds
        return function(*args, **kwargs)
    return call


# ------------------------------------------------------------ directory


def test_index_directory_is_private_inside_state_and_refuses_overlap(tmp_path):
    state = tmp_path / 'state'
    path = index_directory(state, records_root=state / 'records')
    assert path == state / 'control-plane' / 'request-index' and path.is_dir()
    for other in ({'records_root': state / 'control-plane'},
                  {'records_root': state / 'records', 'workspace': state},
                  {'records_root': state / 'records', 'history_root': path / 'nested'}):
        fresh = tmp_path / ('fresh-' + str(len(list(tmp_path.iterdir()))))
        other = {k: fresh / v.relative_to(state) if v != state else fresh for k, v in other.items()}
        with pytest.raises(PermissionError, match='overlaps'):
            index_directory(fresh, **other)
        assert not (fresh / 'control-plane').exists()
    shared = tmp_path / 'shared'
    (shared / 'control-plane').mkdir(parents=True, mode=0o755)
    with pytest.raises(PermissionError):
        index_directory(shared, records_root=shared / 'records')
    assert not (shared / 'control-plane' / 'request-index').exists()


# ------------------------------------------------------------ catch-up


def test_catch_up_indexes_every_producer_and_is_idempotent(tmp_path):
    root = tmp_path / 'records'
    for _ in range(3):
        closed_producer(root, calls=2)
    index = build(tmp_path, root)
    first = index.catch_up()
    assert first['behind'][:1] == ['index_rebuilt'] and first['wrote']
    report = settle(index)
    assert facts(index) == expected_facts(root) and len(facts(index)) == 3 * 6
    assert {r[0] for r in rows(index, 'SELECT state FROM producers')} == {'settled'}
    assert rows(index, 'SELECT count(*) FROM segments WHERE read_offset<>size_listed') == [(0,)]
    again = index.catch_up()
    assert again['caught_up'] and again['build_id'] == report['build_id']
    assert facts(index) == expected_facts(root)
    assert rows(index, 'SELECT sum(read_issue) FROM producers') == [(0,)]


def test_appends_to_a_lexically_earlier_live_producer_are_picked_up(tmp_path):
    # The single-cursor reader skips a producer that sorts before the one it
    # stopped on; the index keeps a position per producer and segment.
    root = tmp_path / 'records'
    stores = sorted((ExecutionStore(root, limits=StoreLimits(sync_seconds=.02)) for _ in range(2)),
                    key=lambda s: s.producer_id)
    sinks = [EventSink(store) for store in stores]
    try:
        for sink in sinks:
            sink.emit(sink.begin_invocation('live_fixture'), 'tool', 'started')
        for store in stores:
            wait_synced(store)
        index = build(tmp_path, root)
        settle(index)
        assert {r[0] for r in rows(index, 'SELECT state FROM producers')} == {'live'}
        before = facts(index)
        context = sinks[0].begin_invocation('live_fixture')
        sinks[0].emit(context, 'tool', 'completed', operation_outcome='succeeded')
        wait_synced(stores[0])
        settle(index)
        added = facts(index) - before
        assert added and {p for p, _ in added} == {stores[0].producer_id}
        assert facts(index) == expected_facts(root)
    finally:
        for store in stores:
            store.close()
    settle(index)
    assert {r[0] for r in rows(index, 'SELECT state FROM producers')} == {'settled'}
    assert facts(index) == expected_facts(root)


def test_discovery_spans_rounds_and_removes_producers_only_after_a_full_pass(tmp_path, monkeypatch):
    root = tmp_path / 'records'
    producers = [closed_producer(root) for _ in range(6)]
    index = build(tmp_path, root)
    settle(index)
    clock = fake_time(monkeypatch)
    monkeypatch.setattr(index_module, '_DISCOVERY_LIMIT', 2)
    index.query.producer_names = charged(clock, index.query.producer_names, 0.03)
    removed = producers[0]
    shutil.rmtree(producer_dir(root, removed))
    report = index.catch_up()
    assert 'discovery_incomplete' in report['behind']
    # Two listings fit the 0.05 s discovery window; the pass is not over, so
    # nothing is removed yet, although the directory is already gone.
    assert rows(index, "SELECT state FROM producers WHERE producer_id=?", removed) != [('gone',)]
    assert any(p == removed for p, _ in facts(index))
    settle(index)
    assert rows(index, 'SELECT count(*) FROM producers WHERE producer_id=?', removed) == [(0,)]
    assert facts(index) == expected_facts(root)


def test_a_saturated_stage_cannot_starve_the_others(tmp_path, monkeypatch):
    root = tmp_path / 'records'
    now = [0.0]
    live = ExecutionStore(root, limits=StoreLimits(sync_seconds=.02))
    try:
        sink = EventSink(live)
        sink.emit(sink.begin_invocation('live_fixture'), 'tool', 'started')
        wait_synced(live)
        for _ in range(2):
            closed_producer(root)
        index = build(tmp_path, root, clock=lambda: now[0])
        settle(index)
        for _ in range(2):
            closed_producer(root)  # backlog: new producers
        now[0] += index_module._RECONCILE_SECONDS + 1  # reconcile: settled producers are due
        clock = fake_time(monkeypatch)
        seen = []
        original = index._fragment
        def fragment(db, run, stage, producer, until):
            seen.append(stage)
            clock[0] += 0.3  # every fragment overruns its window
            return original(db, run, stage, producer, until)
        monkeypatch.setattr(index, '_fragment', fragment)
        firsts = []
        for _ in range(3):
            seen.clear()
            index.catch_up()
            assert sorted(seen) == ['backlog', 'reconcile', 'tail'], seen
            firsts.append(seen[0])
        assert len(set(firsts)) == 3  # the first stage rotates every round
    finally:
        live.close()


def many_segments(root):
    """A closed producer with at least five summary segments; names of those holding facts come first."""
    limits = StoreLimits(segment_bytes=1400, sync_seconds=.02)
    producer = closed_producer(root, calls=4, limits=limits)
    paths = sorted(producer_dir(root, producer).glob('summary-*.jsonl'))
    assert len(paths) >= 5, paths
    with_facts = [p.name for p in paths if b'"invocation_id":"' in p.read_bytes()]
    assert len(with_facts) >= 2
    return producer, with_facts + [p.name for p in paths if p.name not in with_facts]


def test_segment_listing_resumes_across_rounds_and_diffs_only_when_complete(tmp_path, monkeypatch):
    # Third-version counterexample: the stage gets about 112 ms while the
    # producer's listing needs about 130 ms. Progress is kept between rounds.
    root = tmp_path / 'records'
    producer, names = many_segments(root)
    index = build(tmp_path, root)
    clock = fake_time(monkeypatch)
    monkeypatch.setattr(phases_module, '_STATS_BATCH', 1)
    cost = 0.13 / len(names)
    index.query.segment_stats = charged(clock, index.query.segment_stats, cost)
    index.catch_up(0.112)
    listing = json.loads(rows(index, 'SELECT listing FROM producers')[0][0])
    assert rows(index, 'SELECT phase FROM producers') == [('stats',)]
    assert 0 < listing['done'] < len(names)
    assert rows(index, 'SELECT count(*) FROM segments') == [(0,)]  # no diff from a partial list
    settle(index, seconds=0.112)
    assert facts(index) == expected_facts(root)

    # Evicting a settled producer's segment waits for one generation's full list.
    expected = expected_facts(root)
    (producer_dir(root, producer) / names[0]).unlink()
    bump_retention(root, 1)
    report = index.catch_up(0.112)
    assert not report['caught_up'] and 'reconcile_pending' in report['behind']
    assert rows(index, 'SELECT phase FROM producers') == [('stats',)]
    assert facts(index) == expected  # nothing deleted while the list is partial
    bump_retention(root, 2)  # retention moves mid-listing: the list is voided
    index.catch_up(0.112)
    listing = rows(index, 'SELECT listing, phase FROM producers')[0]
    assert listing[1] in ('names', 'stats') and facts(index) == expected
    if listing[0]:
        assert json.loads(listing[0])['retention']['generation'] == 2
    settle(index, seconds=0.112)
    assert facts(index) == expected_facts(root) and facts(index) < expected


# ------------------------------------------------------------ eviction


def test_settled_eviction_is_reconciled_and_silent_deletes_are_caught_periodically(tmp_path):
    root = tmp_path / 'records'
    producer, names = many_segments(root)
    now = [0.0]
    index = build(tmp_path, root, clock=lambda: now[0])
    settle(index)
    (producer_dir(root, producer) / names[0]).unlink()  # deleted, retention not yet written
    assert settle(index)['caught_up'] and facts(index) != expected_facts(root)
    now[0] += index_module._RECONCILE_SECONDS + 1
    settle(index)
    assert facts(index) == expected_facts(root)
    (producer_dir(root, producer) / names[1]).unlink()
    bump_retention(root, 1)
    assert 'reconcile_pending' in index.catch_up()['behind'] or facts(index) == expected_facts(root)
    settle(index)
    assert facts(index) == expected_facts(root)
    assert rows(index, 'SELECT state, read_issue FROM producers') == [('settled', 0)]


def test_a_same_size_replacement_is_found_by_the_periodic_reconcile(tmp_path):
    root = tmp_path / 'records'
    producer = closed_producer(root, calls=2)
    path = next(producer_dir(root, producer).glob('summary-*.jsonl'))
    lines = path.read_bytes().splitlines(keepends=True)
    now = [0.0]
    index = build(tmp_path, root, clock=lambda: now[0])
    settle(index)
    path.write_bytes(b''.join(reversed(lines)))  # same name, same size, another first event
    assert path.stat().st_size == len(b''.join(lines))
    settle(index)
    assert rows(index, 'SELECT rereads FROM segments') == [(0,)]  # no listing can see it
    now[0] += index_module._RECONCILE_SECONDS + 1
    settle(index)
    assert rows(index, 'SELECT rereads, first_event_id FROM segments') == [
        (1, json.loads(lines[-1])['event_id'])]
    assert facts(index) == expected_facts(root)
    assert rows(index, 'SELECT state, read_issue, verify_after FROM producers') == [('settled', 1, None)]


def test_malformed_retention_counters_never_stand_for_a_stable_generation(tmp_path):
    root = tmp_path / 'records'
    producer, names = many_segments(root)
    index = build(tmp_path, root)
    settle(index)
    expected = facts(index)
    atomic_json(root / 'retention.json', encoded({'schema_version': 1, 'generation': 'one',
                                                  'removed_segments_total': 1}))
    (producer_dir(root, producer) / names[0]).unlink()
    for _ in range(10):
        report = index.catch_up()
        assert not report['caught_up'] and 'retention_unknown' in report['behind']
    assert facts(index) == expected  # no generation, so absence proves no eviction
    bump_retention(root, 1)
    settle(index)
    assert facts(index) == expected_facts(root) and facts(index) < expected


def test_derivation_sees_the_fragment_read_quality_and_coverage_changes(tmp_path, monkeypatch):
    root = tmp_path / 'records'
    producer = closed_producer(root)
    path = next(producer_dir(root, producer).glob('summary-*.jsonl'))
    path.write_bytes(path.read_bytes() + b'{"not": "an event"}\n')
    index = build(tmp_path, root)
    seen = []
    def derive(db, invocations):
        issue = db.execute('SELECT read_issue FROM producers WHERE producer_id=?', (producer,)).fetchone()
        seen.append((set(invocations), issue[0] if issue else None))
    monkeypatch.setattr(index, '_derive', derive)
    settle(index)
    read = [issue for invocations, issue in seen if invocations]
    assert read == [1]  # the read that counted the corrupt line, seen by its own derivation

    # An unsettled call whose producer gains a read issue is handed over even
    # though none of its facts changed.
    invocation = rows(index, 'SELECT invocation_id FROM facts LIMIT 1')[0][0]
    db = sqlite3.connect(index.path)
    db.execute("INSERT INTO calls(invocation_id, updated, state, digest) VALUES(?, 0, 'running', '')", (invocation,))
    db.commit()
    db.close()
    seen.clear()
    path.write_bytes(path.read_bytes() + b'still not an event\n')
    bump_retention(root, 1)
    settle(index)
    handed = [issue for invocations, issue in seen if invocation in invocations]
    # Handed over when the reconcile became owed, when it was settled, and
    # when the new corrupt line raised the producer's read issue to 2.
    assert handed[-1] == 2 and len(handed) >= 3


def test_fact_deletion_is_chunked_and_unfinished_eviction_is_a_read_issue(tmp_path, monkeypatch):
    root = tmp_path / 'records'
    producer = closed_producer(root, calls=3)
    index = build(tmp_path, root)
    settle(index)
    monkeypatch.setattr(phases_module, '_DELETE_BATCH', 2)
    clock = fake_time(monkeypatch)
    original = index._fragment
    def fragment(*args):
        clock[0] += 0.2
        return original(*args)
    monkeypatch.setattr(index, '_fragment', fragment)
    next(producer_dir(root, producer).glob('summary-*.jsonl')).unlink()
    bump_retention(root, 1)
    observed = []
    for _ in range(40):
        report = index.catch_up()
        observed.append((report['behind'], rows(index, 'SELECT read_issue FROM producers')))
        if report['caught_up']:
            break
    pending = [issue for behind, issue in observed if 'eviction_pending' in behind]
    assert len(pending) >= 2 and all(issue[0][0] >= 1 for issue in pending)
    assert facts(index) == set()
    assert rows(index, 'SELECT read_issue FROM producers') == [(0,)]


def test_truncated_or_replaced_segments_are_read_again(tmp_path):
    root = tmp_path / 'records'
    producer = closed_producer(root, calls=2)
    path = next(producer_dir(root, producer).glob('summary-*.jsonl'))
    original = path.read_bytes()
    lines = original.splitlines(keepends=True)
    index = build(tmp_path, root)
    settle(index)
    path.write_bytes(lines[1:] + b''.join(lines) if False else b''.join(lines[1:] + lines))
    bump_retention(root, 1)
    settle(index)  # larger file, different first event: replaced under the same name
    assert facts(index) == expected_facts(root)
    assert rows(index, 'SELECT rereads FROM segments') == [(1,)]
    path.write_bytes(lines[0])
    bump_retention(root, 2)
    settle(index)  # shorter than the saved offset: truncated
    assert facts(index) == expected_facts(root)
    assert rows(index, 'SELECT rereads FROM segments') == [(2,)]
    assert rows(index, 'SELECT read_issue FROM producers') == [(2,)]


def test_corrupt_lines_are_kept_as_read_issues(tmp_path):
    root = tmp_path / 'records'
    producer = closed_producer(root)
    path = next(producer_dir(root, producer).glob('summary-*.jsonl'))
    path.write_bytes(path.read_bytes() + b'{"not": "an event"}\n')
    index = build(tmp_path, root)
    settle(index)
    for _ in range(3):
        index.catch_up()
    assert rows(index, 'SELECT corrupt_lines FROM segments') == [(1,)]
    assert rows(index, 'SELECT state, read_issue FROM producers') == [('settled', 1)]
    assert facts(index) == expected_facts(root)


def test_an_over_long_line_is_a_read_issue_and_does_not_block_catch_up(tmp_path):
    root = tmp_path / 'records'
    producer = closed_producer(root)
    path = next(producer_dir(root, producer).glob('summary-*.jsonl'))
    expected = expected_facts(root)
    last = path.read_bytes().splitlines(keepends=True)[-1]
    path.write_bytes(path.read_bytes() + b'x' * 40000 + b'\n' + last)
    index = build(tmp_path, root)
    settle(index, seconds=0.5)
    assert facts(index) == expected
    assert rows(index, 'SELECT state FROM producers') == [('settled',)]
    assert rows(index, 'SELECT read_issue FROM producers')[0][0] >= 1


def test_skipping_an_over_long_line_resumes_from_the_saved_recovery_offset(tmp_path):
    root = tmp_path / 'records'
    producer = closed_producer(root)
    path = next(producer_dir(root, producer).glob('summary-*.jsonl'))
    expected = expected_facts(root)
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b''.join(lines[:-1]) + b'x' * 100000 + b'\n' + lines[-1])
    index = build(tmp_path, root)
    original = index.query.read_segment
    saved = []
    def small(*args, **kwargs):
        saved.append(kwargs.get('recovery_offset'))
        return original(*args, **{**kwargs, 'max_bytes': 20000})
    index.query.read_segment = small
    settle(index)
    resumed = [offset for offset in saved if offset is not None]
    # Each fragment committed its position inside the line and the next one
    # resumed there, without a gap or a repeat.
    assert len(resumed) >= 3 and resumed == sorted(set(resumed))
    assert facts(index) == expected
    assert rows(index, 'SELECT corrupt_lines, recovery_offset, tail FROM segments') == [(1, None, None)]
    assert rows(index, 'SELECT state, read_issue FROM producers') == [('settled', 1)]


def test_unreadable_manifest_is_a_read_issue_and_does_not_block_catch_up(tmp_path):
    root = tmp_path / 'records'
    good, bad = closed_producer(root), closed_producer(root)
    (producer_dir(root, bad) / 'manifest.json').write_bytes(b'not json')
    index = build(tmp_path, root)
    settle(index)
    assert rows(index, 'SELECT unreadable, read_issue FROM producers WHERE producer_id=?', bad) == [(1, 1)]
    assert {p for p, _ in facts(index)} == {good}


# ------------------------------------------------------------ rebuild


def test_source_identity_change_rebuilds_under_a_new_build_id(tmp_path):
    root = tmp_path / 'records'
    closed_producer(root)
    index = build(tmp_path, root)
    first = settle(index)['build_id']
    root.rename(tmp_path / 'records-old')
    fresh = closed_producer(root)
    report = index.catch_up()
    assert 'index_rebuilt' in report['behind'] and report['build_id'] != first
    settle(index)
    assert {p for p, _ in facts(index)} == {fresh} and facts(index) == expected_facts(root)


def test_schema_change_and_damage_rebuild_in_place(tmp_path):
    root = tmp_path / 'records'
    closed_producer(root, calls=2)
    index = build(tmp_path, root)
    first = settle(index)['build_id']
    db = sqlite3.connect(index.path)
    db.execute('PRAGMA user_version=99')
    db.close()
    report = index.catch_up()
    assert 'index_rebuilt' in report['behind'] and report['build_id'] != first
    second = settle(index)['build_id']
    assert facts(index) == expected_facts(root)
    with open(index.path, 'r+b') as stream:
        stream.write(b'not a database at all' * 8)
    report = index.catch_up()
    assert 'index_rebuilt' in report['behind']
    third = settle(index)['build_id']
    assert third not in (first, second) and facts(index) == expected_facts(root)


# ------------------------------------------------------------ concurrency and transactions


def test_busy_index_lock_reads_nothing_new_and_writes_nothing(tmp_path):
    root = tmp_path / 'records'
    closed_producer(root)
    index = build(tmp_path, root)
    settle(index)
    closed_producer(root)
    stamp = index.path.stat().st_mtime_ns, facts(index)
    holder = FileLock(index.directory / 'index.lock').acquire()
    try:
        assert index.catch_up() == {'caught_up': False, 'behind': ['index_busy'], 'build_id': None, 'wrote': False}
    finally:
        holder.release()
    assert (index.path.stat().st_mtime_ns, facts(index)) == stamp
    settle(index)
    assert facts(index) == expected_facts(root)


def test_a_failed_fragment_rolls_back_and_replays_to_the_same_index(tmp_path, monkeypatch):
    root = tmp_path / 'records'
    for _ in range(3):
        closed_producer(root, calls=2)
    index = build(tmp_path, root)
    calls = [0]
    def derive(db, invocations):
        calls[0] += 1
        if invocations and calls[0] > 4:
            raise RuntimeError('derivation failed mid-fragment')
    monkeypatch.setattr(index, '_derive', derive)
    with pytest.raises(RuntimeError):
        settle(index)
    partial = rows(index, 'SELECT producer_id, name, read_offset FROM segments')
    for producer, name, offset in partial:  # every saved offset matches committed facts
        assert {s for p, s in facts(index) if p == producer} <= {s for p, s in expected_facts(root) if p == producer}
    monkeypatch.undo()
    settle(index)
    clean = build(tmp_path / 'clean', root)
    settle(clean)
    assert facts(index) == facts(clean) == expected_facts(root)
    assert (rows(index, 'SELECT producer_id, name, read_offset, corrupt_lines, rereads FROM segments ORDER BY 1, 2')
            == rows(clean, 'SELECT producer_id, name, read_offset, corrupt_lines, rereads FROM segments ORDER BY 1, 2'))


def test_the_budget_charges_commits_and_derivation(tmp_path, monkeypatch):
    root = tmp_path / 'records'
    for _ in range(4):
        closed_producer(root)
    index = build(tmp_path, root)
    clock = fake_time(monkeypatch)
    monkeypatch.setattr(index, '_derive', lambda db, invocations: clock.__setitem__(0, clock[0] + 0.2 * bool(invocations)))
    index.catch_up()
    assert index._cost['read'] >= 0.2
    # Three reads with derivation fill a 0.5 s round; most producers wait.
    assert rows(index, 'SELECT count(DISTINCT producer_id) FROM facts')[0][0] <= 3
    settle(index)
    assert facts(index) == expected_facts(root)


def test_retention_moving_during_a_round_is_not_caught_up(tmp_path):
    root = tmp_path / 'records'
    closed_producer(root)
    index = build(tmp_path, root)
    original = index.query.read_segment
    def read(*args, **kwargs):
        bump_retention(root, 7)
        return original(*args, **kwargs)
    index.query.read_segment = read
    report = None
    for _ in range(10):
        report = index.catch_up()
        if 'retention_changed' in report['behind']:
            break
    assert 'retention_changed' in report['behind'] and not report['caught_up']
    index.query.read_segment = original
    settle(index)
    assert facts(index) == expected_facts(root)


# ------------------------------------------------------------ read-only boundary


def test_the_index_never_writes_records_or_starts_a_store(tmp_path, monkeypatch):
    root = tmp_path / 'records'
    for _ in range(2):
        closed_producer(root, calls=2)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}
    def forbidden(*args, **kwargs): raise AssertionError('control plane touched the writer')
    for name in ('__init__', 'publish', '_write_event', 'close'):
        monkeypatch.setattr(ExecutionStore, name, forbidden)
    index = build(tmp_path, root)
    settle(index)
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()} == before
    assert not list((tmp_path / 'state').glob('control-plane/request-index/*.tmp'))
    assert os.path.commonpath([index.path, root]) != str(root)


def test_unreadable_records_are_reported_not_indexed(tmp_path, monkeypatch):
    root = tmp_path / 'records'
    closed_producer(root)
    index = build(tmp_path, root)
    def refuse(*args, **kwargs): raise PermissionError('acl')
    monkeypatch.setattr(index.query, 'producer_names', refuse)
    with pytest.raises(IndexUnavailable) as raised:
        index.catch_up()
    assert raised.value.reason == 'execution_records_unreadable'


def test_caught_up_index_derives_a_call_per_invocation(tmp_path):
    root = tmp_path / 'records'
    closed_producer(root, calls=3)
    index = build(tmp_path, root)
    settle(index)
    calls = rows(index, 'SELECT state, tool, partial FROM calls')
    assert sorted(calls) == [('completed', 'index_fixture', 0)] * 3
    assert {row[0] for row in rows(index, 'SELECT invocation_id FROM calls')} == {
        row[0] for row in rows(index, 'SELECT DISTINCT invocation_id FROM facts')}


def test_producers_and_calls_are_grouped_by_run_and_the_run_end_is_followed(tmp_path):
    root = tmp_path / 'records'
    owner = ExecutionStore(root, producer_origin='supervisor')
    attempt = ExecutionStore(root, producer_origin='mcp', run_id=owner.run_id)
    sink = EventSink(attempt)
    context = sink.begin_invocation('index_fixture')
    sink.emit(context, 'tool', 'started')
    sink.emit(context, 'tool', 'completed', {}, operation_outcome='succeeded')
    wait_synced(attempt)
    other = closed_producer(root)  # a store of its own: another run
    now = [time.time()]
    index = build(tmp_path, root, clock=lambda: now[0])
    try:
        settle(index)
        assert set(rows(index, 'SELECT producer_id, record_run, origin FROM producers')) >= {
            (owner.producer_id, owner.run_id, 'supervisor'), (attempt.producer_id, owner.run_id, 'mcp')}
        assert rows(index, 'SELECT record_run FROM calls WHERE invocation_id=?', context.invocation_id) == [
            (owner.run_id,)]
        assert rows(index, 'SELECT kind, closed, live FROM runs WHERE run_id=?', owner.run_id) == [
            ('supervisor', 0, 1)]
        attempt.close(); owner.end_run('window_closed'); owner.close()
        now[0] += runs_module.RECHECK_SECONDS + 1
        settle(index)
        assert rows(index, 'SELECT closed, end_reason, live FROM runs WHERE run_id=?', owner.run_id) == [
            (1, 'window_closed', 0)]
        assert len(rows(index, 'SELECT run_id FROM runs')) == 2 and other
    finally:
        attempt.close(); owner.close()
