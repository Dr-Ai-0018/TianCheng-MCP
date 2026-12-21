"""Calls and links derived from indexed facts (C2-4b design §4.1–4.5).

Pure functions over the index connection, run inside the caller's transaction.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import re
import sqlite3

from .contract import map_request_state
from .request_index_db import _get, _set

_TOOL_ENDS = ('completed', 'failed', 'denied', 'cancelled')
_JOB_ENDS = ('completed', 'cancelled', 'expired')
_RESPONSES = ('handoff', 'response_delivered', 'response_failed')  # title precedence
_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')


def derive(db: sqlite3.Connection, invocations: set[str]) -> None:
    """Recompute calls and links for these invocations, inside the fragment's transaction (§4.1–4.4).

    A reused job's terminal events belong to its creator, so calls that
    reuse a job of these invocations are recomputed too. A call keeps its
    row number when recomputed, so a state that flips and flips back
    within a round leaves pages valid.
    """
    invocations = set(invocations)
    changed = False
    for invocation in list(invocations):
        # Links outlive the creator's deleted facts until this pass removes
        # them, so an evicted job end still reaches the calls that reused it.
        invocations |= {row[0] for row in db.execute(
            "SELECT c.invocation_id FROM facts f JOIN calls c ON c.reused_job_id=f.job_id"
            " WHERE f.invocation_id=? AND f.kind='job'"
            " UNION SELECT c.invocation_id FROM links l JOIN calls c ON c.reused_job_id=l.object_id"
            " WHERE l.creator_invocation_id=? AND l.object_kind='job'", (invocation, invocation))}
    for invocation in sorted(invocations):
        facts = db.execute('SELECT * FROM facts WHERE invocation_id=? ORDER BY occurred_at, producer_id, seq',
                           (invocation,)).fetchall()
        if not facts:
            changed |= db.execute('DELETE FROM calls WHERE invocation_id=?', (invocation,)).rowcount > 0
            changed |= db.execute('DELETE FROM links WHERE creator_invocation_id=?', (invocation,)).rowcount > 0
            continue
        for kind, object_id in _created(facts):
            # The first creator written stays; a later claim never rewrites it.
            changed |= db.execute('INSERT OR IGNORE INTO links VALUES(?,?,?)',
                                  (kind, object_id, invocation)).rowcount > 0
        row = (invocation, *_call(db, facts))
        digest = hashlib.sha256(json.dumps(row, separators=(',', ':')).encode()).hexdigest()[:32]
        old = db.execute('SELECT digest, row FROM calls WHERE invocation_id=?', (invocation,)).fetchone()
        if old is None or old['digest'] != digest:
            db.execute('DELETE FROM calls WHERE invocation_id=?', (invocation,))
            db.execute('INSERT INTO calls VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (*row, digest, None if old is None else old['row']))
            changed = True
    if changed:
        # Snapshots reuse their calls and links until this moves.
        _set(db, 'calls_version', _get(db, 'calls_version', 0) + 1)


def _call(db: sqlite3.Connection, facts: list[sqlite3.Row]) -> tuple:
    """One invocation's call columns after `invocation_id`, decided layer by layer (§4.3, §4.4)."""
    own = [fact for fact in facts if fact['origin_invocation_id'] is None]
    received = next((fact for fact in own if fact['kind'] == 'tool' and fact['phase'] == 'received'), None)
    if received is not None:
        root = received['operation_id']
    else:
        root = next((fact['operation_id'] for fact in own if fact['kind'] == 'tool'
                     and fact['parent_operation_id'] is None and fact['phase'] in ('started', *_TOOL_ENDS)), None)
    evidence = [fact for fact in own if root is not None and fact['operation_id'] == root
                and fact['kind'] in ('tool', 'job')]
    responses = {}
    for fact in facts:
        if fact['kind'] == 'tool' and fact['phase'] in _RESPONSES:
            responses.setdefault(fact['phase'], fact)
    reused = next((fact['job_id'] for fact in facts if fact['kind'] == 'job' and fact['phase'] == 'reused'
                   and fact['origin_invocation_id'] is not None), None)
    partial = received is None
    started = None if partial else received['occurred_at']
    tool = next((fact['tool'] for fact in evidence if fact['tool']), None) or next(
        (fact['tool'] for fact in facts if fact['tool']), None)
    tool = tool if tool and _CODE.match(tool) else 'tool_call'
    origin = (received or facts[0])['origin']
    response = next((phase for phase in _RESPONSES if phase in responses), None)

    def unsettled() -> tuple:
        liveness = _liveness(db, facts, partial)
        if liveness == 'live':
            return 'running', None, None
        return 'outcome_unknown', 'server_restart' if liveness == 'ended' else 'outcome_not_recorded', None

    unknown = ('outcome_unknown', 'outcome_not_recorded', None)
    if reused is not None:
        job_end = db.execute("SELECT * FROM facts WHERE job_id=? AND kind='job' AND phase IN (?,?,?)"
                             ' AND origin_invocation_id IS NULL ORDER BY occurred_at LIMIT 1',
                             (reused, *_JOB_ENDS)).fetchone()
        if 'response_delivered' in responses:
            outcome = (*_terminal(job_end), responses['response_delivered']['occurred_at']) if job_end else unknown
        elif 'handoff' in responses:
            outcome = ((*_terminal(job_end), max(job_end['occurred_at'], responses['handoff']['occurred_at']))
                       if job_end else unsettled())
        elif 'response_failed' in responses:
            outcome = unknown
        else:
            outcome = unsettled()
    elif not evidence and not responses:
        outcome = unknown  # A1: only child operations are left
    elif tool_end := next((fact for fact in evidence if fact['kind'] == 'tool' and fact['phase'] in _TOOL_ENDS),
                          None):
        outcome = (*_terminal(tool_end), tool_end['occurred_at'])  # B1
    elif 'handoff' in responses and (job_end := next(
            (fact for fact in evidence if fact['kind'] == 'job' and fact['phase'] in _JOB_ENDS), None)):
        outcome = (*_terminal(job_end), job_end['occurred_at'])  # B2
    elif 'response_failed' in responses or 'response_delivered' in responses:
        outcome = unknown  # C1, C2: a response without a recorded terminal state
    else:
        outcome = unsettled()  # C3–C5
    state, reason, finished = outcome
    duration = None
    if finished is not None and started is not None:
        elapsed = _epoch(finished) - _epoch(started)
        duration = round(elapsed * 1000) if elapsed >= 0 else None
    created = started if not partial else facts[0]['occurred_at']
    run = db.execute('SELECT record_run FROM producers WHERE producer_id=?',
                     ((received or facts[0])['producer_id'],)).fetchone()
    return (_epoch(facts[-1]['occurred_at']), created, tool, origin, state, reason, finished, duration, root,
            reused, response, int(partial), None if run is None else run[0])


def _liveness(db: sqlite3.Connection, facts: list[sqlite3.Row], partial: bool) -> str:
    """'ended' when a writer is closed or gone, 'live' when every writer is alive and
    the call's coverage is complete on both the write and read side (§4.4), else 'unknown'."""
    pending = _get(db, 'pending_epoch', 0)
    verdict = 'live'
    for pid in sorted({fact['producer_id'] for fact in facts}):
        producer = db.execute('SELECT * FROM producers WHERE producer_id=?', (pid,)).fetchone()
        if producer is not None and (producer['closed'] or producer['live'] == 0):
            return 'ended'
        if producer is None or producer['live'] != 1 or partial:
            verdict = 'unknown'
            continue
        seqs = [fact['seq'] for fact in facts if fact['producer_id'] == pid]
        health = json.loads(producer['health'] or '{}')
        lost = db.execute('SELECT EXISTS(SELECT 1 FROM losses WHERE producer_id=? AND coalesce(first_seq,0)<=?'
                          ' AND coalesce(last_seq,?)>=?)', (pid, max(seqs), max(seqs), min(seqs))).fetchone()[0]
        if (lost or producer['read_issue'] or producer['listing'] is not None or producer['listed_epoch'] < pending
                or health.get('dropped_summary') != 0 or health.get('write_failure_count') != 0
                or not isinstance(health.get('synced_seq'), int) or health['synced_seq'] < max(seqs)):
            verdict = 'unknown'
    return verdict


def unsettled(db: sqlite3.Connection, pid: str | None = None) -> set[str]:
    """Calls without a confirmed terminal state, whose result can depend on coverage."""
    sql = "SELECT invocation_id FROM calls WHERE state IN ('running','outcome_unknown')"
    if pid is None:
        return {row[0] for row in db.execute(sql)}
    return {row[0] for row in db.execute(
        sql + ' AND invocation_id IN (SELECT invocation_id FROM facts WHERE producer_id=?)', (pid,))}


def _epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()


def _terminal(event: sqlite3.Row) -> tuple[str, str | None]:
    """A recorded tool or job terminal event as (state, state_reason); expired maps to cancelled."""
    if event['phase'] == 'denied':
        return 'failed', 'access_denied'
    state, reason = map_request_state('execution_outcome', event['operation_outcome'] or 'unknown')
    if state == 'running':  # a terminal event cannot leave the outcome pending
        return 'outcome_unknown', 'outcome_not_recorded'
    return state, reason


def _created(facts: list[sqlite3.Row]) -> list[tuple[str, str]]:
    """Objects this invocation created (§4.1). Reuse never creates anything."""
    created = []
    for fact in facts:
        if fact['origin_invocation_id'] is not None:
            continue
        if fact['kind'] == 'job' and fact['phase'] == 'queued' and fact['job_id']:
            created.append(('job', fact['job_id']))
        elif (fact['kind'] == 'process' and fact['phase'] == 'started' and fact['process_id']
              and fact['process_owner'] == 'process' and fact['parent_operation_id'] is not None):
            created.append(('process', fact['process_id']))
        elif (fact['kind'] == 'agent' and fact['phase'] in ('validated', 'started') and fact['run_id']
              and fact['parent_operation_id'] is not None):
            created.append(('run', fact['run_id']))
    return created


def call_title(tool: str, reused: bool) -> str:
    """Title of a call listed as tool_call (§4.5)."""
    return f'工具调用：{tool}（复用已有任务）' if reused else f'工具调用：{tool}'


def job_title(tool: str, response: str | None) -> str:
    """Title of a job row from its creating call's response evidence (§4.5)."""
    if response == 'handoff':
        return f'后台任务：{tool}'
    if response in ('response_delivered', 'response_failed'):
        return f'工具调用：{tool}'
    return f'任务：{tool}'
