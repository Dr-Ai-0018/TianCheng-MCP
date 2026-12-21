"""One reader call per fragment, for each producer phase of the request index.

Each ``_<phase>`` method reads from ``ExecutionQuery`` outside any transaction
and returns ``write()``, which the scheduler runs inside the fragment's
transaction and which returns the invocations whose calls must be derived again.
Phases cycle manifest → names → stats → diff → delete → read → verify → finish;
a producer no longer listed goes through purge.
"""
from __future__ import annotations

import json
import sqlite3
import time

from ..execution_query import ExecutionQuery
from .request_index_db import _UNREAD, _evicted, _get, _trusted

_DELETE_BATCH = 2000
_STATS_BATCH = 32


class SegmentPhases:
    def __init__(self, query: ExecutionQuery, clock=time.time) -> None:
        self.query, self.clock = query, clock

    def _unreadable(self, db: sqlite3.Connection, pid: str) -> None:
        db.execute("UPDATE producers SET unreadable=1, listing=NULL, phase='finish',"
                   " state=CASE WHEN state IN ('new','settled') THEN 'closed' ELSE state END,"
                   " live=CASE WHEN state='live' THEN NULL ELSE live END WHERE producer_id=?", (pid,))

    def _manifest(self, db, producer, before, until):
        pid = producer['producer_id']
        try:
            manifest = self.query.producer_manifest(pid)
        except (OSError, ValueError):
            manifest = None

        def write():
            if manifest is None:
                self._unreadable(db, pid)
                return set()
            ended = manifest['closed'] or manifest['live'] is False
            state = ('settled' if producer['state'] == 'settled' else 'closed') if ended else 'live'
            # A change of liveness or health recomputes this producer's unfinished calls (_fragment).
            health = {**manifest['health'], 'shutdown_incomplete': manifest['shutdown_incomplete']}
            db.execute("UPDATE producers SET state=?, phase='names', closed=?, live=?, health=?, synced_seq_seen=?,"
                       ' unreadable=0, closed_at=?, origin=?, started_at=? WHERE producer_id=?',
                       (state, int(manifest['closed']), None if manifest['live'] is None else int(manifest['live']),
                        json.dumps(health), manifest['health']['synced_seq'], manifest['closed_at'],
                        manifest.get('origin'), manifest.get('started_at'), pid))
            return set()
        return write

    def _names(self, db, producer, before, until):
        pid = producer['producer_id']
        try:
            listed = self.query.segment_names(pid)
        except (OSError, ValueError):
            listed = None

        def write():
            if listed is None:
                self._unreadable(db, pid)
                return set()
            listing = {'names': listed['names'], 'retention': before, 'epoch': _get(db, 'epoch'),
                       'done': 0, 'stats': {}}
            db.execute('UPDATE producers SET listing=?, listing_truncated=?, verify_after=NULL, phase=?'
                       ' WHERE producer_id=?',
                       (json.dumps(listing), int(listed['truncated']),
                        'stats' if listed['names'] else 'diff', pid))
            return set()
        return write

    def _void(self, db: sqlite3.Connection, pid: str) -> None:
        """Retention moved during the listing: a set difference needs one generation's full list."""
        db.execute("UPDATE producers SET listing=NULL, phase='names' WHERE producer_id=?", (pid,))

    def _stats(self, db, producer, before, until):
        pid = producer['producer_id']
        listing = json.loads(producer['listing'])
        if before != listing['retention']:
            return lambda: self._void(db, pid)
        batch = listing['names'][listing['done']:listing['done'] + _STATS_BATCH]
        try:
            stats = self.query.segment_stats(pid, batch)
        except (OSError, ValueError):
            stats = None

        def write():
            if stats is None:
                self._unreadable(db, pid)
                return set()
            listing['stats'].update({item['name']: [item['state'], item['size'], item['mtime']] for item in stats})
            listing['done'] += len(batch)
            done = listing['done'] >= len(listing['names'])
            db.execute('UPDATE producers SET listing=?, phase=? WHERE producer_id=?',
                       (json.dumps(listing), 'diff' if done else 'stats', pid))
            return set()
        return write

    def _diff(self, db, producer, before, until):
        pid = producer['producer_id']
        listing = json.loads(producer['listing'])
        truncated = producer['listing_truncated'] == 1
        # Absence proves eviction only in a complete list of one known generation;
        # with unreadable or malformed retention counters nothing is deleted.
        complete = not truncated and _trusted(listing['retention'])

        def write():
            if before != listing['retention']:
                self._void(db, pid)
                return set()
            stats = listing['stats']
            newest = max(listing['names'], default=None)
            known = set()
            for segment in db.execute('SELECT * FROM segments WHERE producer_id=?', (pid,)).fetchall():
                name = segment['name']
                known.add(name)
                state, size, mtime = stats.get(name, [None, None, None])
                if state in (None, 'missing') and not complete:
                    continue
                if state in (None, 'missing'):
                    if not segment['pending_delete']:
                        # Gone before its retention report: the current report says nothing of
                        # when, so only a sealed segment's listed time bounds it, else now.
                        sealed = segment['final'] and segment['mtime_listed'] is not None
                        _evicted(db, segment['mtime_listed'] if sealed else self.clock())
                    db.execute('UPDATE segments SET pending_delete=1 WHERE producer_id=? AND name=?', (pid, name))
                elif state == 'unavailable':
                    db.execute('UPDATE segments SET unavailable=1 WHERE producer_id=? AND name=?', (pid, name))
                elif size < segment['read_offset']:
                    db.execute('UPDATE segments SET pending_delete=2, rereads=rereads+1, size_listed=?,'
                               ' unavailable=0 WHERE producer_id=? AND name=?', (size, pid, name))
                else:
                    db.execute('UPDATE segments SET size_listed=?, unavailable=0, mtime_listed=?, final=?'
                               ' WHERE producer_id=? AND name=?',
                               (size, mtime, int(bool(producer['closed']) or name != newest), pid, name))
            for name in listing['names']:
                state, size, mtime = stats[name]
                if name in known or state == 'missing':
                    continue
                db.execute('INSERT INTO segments(producer_id,name,size_listed,unavailable,mtime_listed,final)'
                           ' VALUES(?,?,?,?,?,?)', (pid, name, size or 0, int(state == 'unavailable'), mtime,
                                                    int(bool(producer['closed']) or name != newest)))
            pending = db.execute('SELECT EXISTS(SELECT 1 FROM segments WHERE producer_id=? AND pending_delete>0)',
                                 (pid,)).fetchone()[0]
            db.execute('UPDATE producers SET listing=NULL, phase=?,'
                       ' listed_epoch=CASE WHEN ? THEN ? ELSE listed_epoch END WHERE producer_id=?',
                       ('delete' if pending else 'read', int(complete), listing['epoch'], pid))
            return set()
        return write

    def _delete(self, db, producer, before, until):
        pid = producer['producer_id']

        def write():
            segment = db.execute('SELECT name, pending_delete FROM segments WHERE producer_id=? AND pending_delete>0'
                                 ' ORDER BY name LIMIT 1', (pid,)).fetchone()
            if segment is None:
                db.execute("UPDATE producers SET phase='read' WHERE producer_id=?", (pid,))
                return set()
            rows = db.execute('SELECT rowid, invocation_id FROM facts WHERE producer_id=? AND segment=? LIMIT ?',
                              (pid, segment['name'], _DELETE_BATCH)).fetchall()
            db.executemany('DELETE FROM facts WHERE rowid=?', [(row[0],) for row in rows])
            if len(rows) < _DELETE_BATCH:
                db.execute('DELETE FROM losses WHERE producer_id=? AND segment=?', (pid, segment['name']))
                if segment['pending_delete'] == 1:
                    db.execute('DELETE FROM segments WHERE producer_id=? AND name=?', (pid, segment['name']))
                else:  # truncated or replaced: read again from the start
                    db.execute('UPDATE segments SET pending_delete=0, read_offset=0, size_seen=0, first_event_id=NULL,'
                               ' tail=NULL, tail_size=NULL, recovery_offset=NULL WHERE producer_id=? AND name=?',
                               (pid, segment['name']))
            return {row[1] for row in rows}
        return write

    def _reread(self, db: sqlite3.Connection, pid: str, name: str) -> None:
        db.execute('UPDATE segments SET pending_delete=2, rereads=rereads+1 WHERE producer_id=? AND name=?', (pid, name))
        db.execute("UPDATE producers SET phase='delete' WHERE producer_id=?", (pid,))

    def _read(self, db, producer, before, until):
        pid = producer['producer_id']
        segment = db.execute(f'SELECT * FROM segments WHERE producer_id=? AND {_UNREAD} ORDER BY name LIMIT 1',
                             (pid,)).fetchone()
        if segment is None:
            following = 'verify' if producer['state'] == 'settled' else 'finish'
            return lambda: db.execute('UPDATE producers SET phase=? WHERE producer_id=?', (following, pid))
        name = segment['name']
        outcome = None
        # Skipping an over-long line resumes inside it; the reader hands out
        # that position only while it is skipping one.
        recovery = ({'recovery_offset': segment['recovery_offset']}
                    if segment['recovery_offset'] is not None else {})
        try:
            result = self.query.read_segment(pid, name, segment['read_offset'], deadline=until, **recovery)
        except FileNotFoundError:
            outcome = 'unavailable'  # the next listing decides whether it was evicted
        except PermissionError:
            outcome = 'unavailable'
        except ValueError:
            outcome = 'reread'  # shorter than the saved offset, or no longer a line start
        except OSError:
            outcome = 'unavailable'
        else:
            if (segment['read_offset'] and segment['first_event_id'] is not None
                    and result['first_event_id'] != segment['first_event_id']):
                outcome = 'reread'  # replaced under the same name

        def write():
            if outcome == 'unavailable':
                db.execute('UPDATE segments SET unavailable=1 WHERE producer_id=? AND name=?', (pid, name))
                return set()
            if outcome == 'reread':
                self._reread(db, pid, name)
                return set()
            affected = set()
            for event in result['events']:
                if event['kind'] == 'integrity' and event['phase'] == 'loss':
                    loss = event['result']
                    db.execute('INSERT OR IGNORE INTO losses VALUES(?,?,?,?,?,?)',
                               (pid, event['seq'], name, loss.get('loss_first_seq'), loss.get('loss_last_seq'),
                                loss.get('dropped_count')))
                if event['invocation_id'] is None:
                    continue
                resources = event['resources']
                db.execute('INSERT OR IGNORE INTO facts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                    pid, event['seq'], name, event['invocation_id'], event['operation_id'],
                    event['parent_operation_id'], event['origin_invocation_id'], event['kind'], event['phase'],
                    event['tool'], event['origin']['channel'], event['operation_outcome'],
                    event['invocation_outcome'], event['occurred_at'], resources.get('job_id'),
                    resources.get('process_id'), resources.get('process_owner'), resources.get('run_id'),
                    event['result'].get('scope') or event['target'].get('scope')))
                affected.add(event['invocation_id'])
            tail = result['tail']
            skipping = result.get('recovery_offset')
            if skipping is not None and skipping < result['size']:
                tail = None  # more of the over-long line is there to skip
            first = result['first_event_id'] if segment['read_offset'] == 0 else segment['first_event_id']
            listed = segment['size_listed']
            if not result['lines'] and tail is None and skipping is None:
                listed = min(listed, result['size'])  # shrank to the offset since it was listed
            db.execute('UPDATE segments SET read_offset=?, size_seen=max(size_seen,?), size_listed=?, first_event_id=?,'
                       ' corrupt_lines=corrupt_lines+?, tail=?, tail_size=?, recovery_offset=?'
                       ' WHERE producer_id=? AND name=?',
                       (result['offset'], result['size'], listed, first, result['corrupt_lines'], tail,
                        result['size'] if tail else None, skipping, pid, name))
            return affected
        return write

    def _verify(self, db, producer, before, until):
        """Settled producers: compare each read segment's first event id, one segment per fragment.

        A replacement of the same size under the same name changes nothing a
        listing can see; only its first line tells. A settled producer is
        visited by the reconcile stage, so the periodic reconcile finds it.
        """
        pid = producer['producer_id']
        segment = db.execute('SELECT * FROM segments WHERE producer_id=? AND name>? AND read_offset>0'
                             ' AND pending_delete=0 AND unavailable=0 ORDER BY name LIMIT 1',
                             (pid, producer['verify_after'] or '')).fetchone()
        if segment is None:
            return lambda: db.execute("UPDATE producers SET verify_after=NULL, phase='finish' WHERE producer_id=?",
                                      (pid,))
        name = segment['name']
        recovery = ({'recovery_offset': segment['recovery_offset']}
                    if segment['recovery_offset'] is not None else {})
        try:
            result = self.query.read_segment(pid, name, segment['read_offset'], max_events=1, deadline=until,
                                             **recovery)
        except ValueError:
            outcome = 'reread'  # the saved offset is no longer a line start
        except OSError:
            outcome = 'unavailable'
        else:
            outcome = 'reread' if result['first_event_id'] != segment['first_event_id'] else None

        def write():
            db.execute('UPDATE producers SET verify_after=? WHERE producer_id=?', (name, pid))
            if outcome == 'unavailable':
                db.execute('UPDATE segments SET unavailable=1 WHERE producer_id=? AND name=?', (pid, name))
            elif outcome == 'reread':
                self._reread(db, pid, name)
            return set()
        return write

    def _finish(self, db, producer, before, until):
        pid = producer['producer_id']

        def write():
            unread = db.execute(f'SELECT EXISTS(SELECT 1 FROM segments WHERE producer_id=? AND'
                                f' (pending_delete>0 OR {_UNREAD}))', (pid,)).fetchone()[0]
            settled = (producer['state'] in ('closed', 'settled') and not producer['unreadable']
                       and not producer['listing_truncated'] and not unread)
            state = 'settled' if settled else 'closed' if producer['state'] == 'settled' else producer['state']
            db.execute("UPDATE producers SET state=?, phase='manifest' WHERE producer_id=?", (state, pid))
            return set()
        return write

    def _purge(self, db, producer, before, until):
        pid = producer['producer_id']

        def write():
            rows = db.execute('SELECT rowid, invocation_id FROM facts WHERE producer_id=? LIMIT ?',
                              (pid, _DELETE_BATCH)).fetchall()
            db.executemany('DELETE FROM facts WHERE rowid=?', [(row[0],) for row in rows])
            if len(rows) < _DELETE_BATCH:
                for table in ('segments', 'losses', 'producers'):
                    db.execute(f'DELETE FROM {table} WHERE producer_id=?', (pid,))
            return {row[1] for row in rows}
        return write
