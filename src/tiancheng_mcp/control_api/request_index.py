"""Control-plane request index: a derived, rebuildable cache of execution-record facts.

Execution records are read only through ``ExecutionQuery``'s fragment
readers; the service's own files are never written, locked for writing or
recovered. The index lives in ``state_dir/control-plane/request-index/`` and
is the control plane's only write. Deleting that directory loses nothing.

Each ``catch_up`` call is one budgeted round. Work is cut into fragments, one
reader call each, and every fragment commits its own transaction together
with its progress, so a round that runs out of time resumes exactly where it
stopped. Scheduling, eviction and reconciliation follow the frozen C2-4b
design (§3.3, §3.4, §3.6, §6). Storage helpers live in ``request_index_db``,
the per-phase readers in ``request_phases`` and call derivation in
``request_derive``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from ..execution_paths import FileLock, private_open, validate_private
from ..execution_query import ExecutionQuery
from .request_derive import _epoch, call_title, derive, job_title, unsettled  # noqa: F401 (re-exported)
from .request_index_db import (  # noqa: F401 (re-exported)
    _DATABASE, _SCHEMA, _SIDECARS, _UNREAD, SCHEMA_VERSION, IndexUnavailable, _busy, _coverage, _evicted, _get,
    _refresh_issue, _set, _transaction, _trusted, index_directory)
from .request_phases import SegmentPhases
from .request_runs import refresh_runs

_ROUND_SECONDS = 0.5
_DISCOVERY_SECONDS = 0.05
_DISCOVERY_LIMIT = 2048
_RECONCILE_SECONDS = 600
_STAGES = ('tail', 'backlog', 'reconcile')
_SHARES = {'tail': 0.5, 'backlog': 0.25, 'reconcile': 0.25}
_SUMMARY = re.compile(r'summary-[0-9]{6}\.jsonl\Z')

# A producer is new until its manifest is read, live while its writer may still
# append (or liveness is unknown), closed once nothing more can arrive, settled
# when closed and fully read, and gone when discovery no longer lists it.
_ELIGIBLE = {'tail': "state='live'",
             'backlog': "state IN ('new','closed','gone')",
             # A settled producer stays eligible until its reconcile cycle ends,
             # although its diff already moved listed_epoch forward.
             'reconcile': "state='settled' AND (listed_epoch<? OR phase!='manifest')"}


class _Round:
    def __init__(self, seconds: float) -> None:
        self.deadline = time.monotonic() + seconds
        self.rebuilt = self.discovered = self.retention_changed = False
        self.visited: set[str] = set()


class RequestIndex:
    def __init__(self, directory: Path, query: ExecutionQuery, *, clock=time.time) -> None:
        self.directory, self.query, self.clock = directory, query, clock
        self.path = directory / _DATABASE
        self._lock = threading.Lock()
        # Measured duration of the last fragment of each kind; a fragment is
        # not started when the remaining window cannot fit the last one.
        self._cost: dict[str, float] = {}
        # The last snapshot's calls and links with their (build_id, calls_version):
        # pages read while the index stands still reuse them.
        self._view: tuple[tuple, dict] | None = None
        self.phases = SegmentPhases(query, clock)

    # ------------------------------------------------------------ rounds

    def catch_up(self, seconds: float = _ROUND_SECONDS) -> dict:
        """Advance the index by one budgeted round; never waits for another writer.

        Busy (another thread or control plane holds ``index.lock``) is not an
        error: the caller reads what is there and reports the index as behind.
        """
        if type(seconds) not in (int, float) or not 0 < seconds <= _ROUND_SECONDS:
            raise ValueError('Index budget outside supported range')
        if not self._lock.acquire(blocking=False):
            return {'caught_up': False, 'behind': ['index_busy'], 'build_id': None, 'wrote': False}
        try:
            try:
                validate_private(self.directory, directory=True)
                lock = FileLock(self.directory / 'index.lock').acquire(0)
            except BlockingIOError:
                return {'caught_up': False, 'behind': ['index_busy'], 'build_id': None, 'wrote': False}
            except (OSError, ValueError):
                raise IndexUnavailable('request_index_unreadable') from None
            try:
                run = _Round(seconds)
                db = self._connect(run)
                try:
                    return self._round(db, run)
                except sqlite3.DatabaseError as error:
                    if _busy(error):
                        raise IndexUnavailable('request_index_unreadable') from None
                    db.close()
                    self._discard()  # a damaged index is rebuilt from the records next round
                    return {'caught_up': False, 'behind': ['index_rebuilt'], 'build_id': None, 'wrote': True}
                finally:
                    db.close()
            finally:
                lock.release()
        finally:
            self._lock.release()

    def snapshot(self) -> dict | None:
        """Every call and link from one read transaction, for one page (§3.5).

        WAL keeps this view fixed while another round commits. ``None`` when
        no index has been built yet. ``incomplete`` says the records
        themselves have gaps: read issues, recorded losses or partial calls.
        """
        db = self._reader()
        if db is None:
            return None
        try:
            version = (_get(db, 'build_id'), _get(db, 'calls_version', 0))
            cached = self._view
            if cached is None or cached[0] != version:
                calls = [dict(row) for row in db.execute('SELECT * FROM calls')]
                cached = self._view = (version, {
                    'build_id': version[0],
                    'calls': calls,
                    'by_id': {call['invocation_id']: call for call in calls},
                    # Page keys for request_merge.plan: the digest stands for the content.
                    'keys': [(c['row'], 'call', c['invocation_id'], c['updated'], c['digest']) for c in calls],
                    'links': {(row[0], row[1]): row[2] for row in db.execute('SELECT * FROM links')},
                })
            return {
                **cached[1],
                'incomplete': db.execute(
                    'SELECT EXISTS(SELECT 1 FROM producers WHERE read_issue>0) OR EXISTS(SELECT 1 FROM losses)'
                    ' OR EXISTS(SELECT 1 FROM calls WHERE partial=1)').fetchone()[0] == 1,
                'gap_through': self._gap_through(db),
            }
        except sqlite3.DatabaseError:
            raise IndexUnavailable('request_index_unreadable') from None
        finally:
            db.close()  # never committed: query_only, and the read transaction ends here

    def _gap_through(self, db: sqlite3.Connection) -> float | None:
        """The latest time a gap in the records may reach, or None without one (C2-4b-2 §2.4).

        A write or read gap of a producer reaches no later than its close; an
        open producer's reaches now. A partial call's lost receipt precedes
        its last kept event. Evictions are bounded by ``evicted_through``.
        """
        now = self.clock()
        reached = [_get(db, 'evicted_through'),
                   db.execute('SELECT max(updated) FROM calls WHERE partial=1').fetchone()[0]]
        lossy = {row[0] for row in db.execute('SELECT DISTINCT producer_id FROM losses')}
        for producer in db.execute('SELECT producer_id, closed, closed_at, health, read_issue, listing, unreadable'
                                   ' FROM producers'):
            health = json.loads(producer['health'] or '{}')
            if (producer['producer_id'] in lossy or producer['read_issue'] or producer['unreadable']
                    or producer['listing'] is not None
                    or health.get('dropped_summary') != 0 or health.get('write_failure_count') != 0):
                closed = producer['closed'] and producer['closed_at'] is not None
                reached.append(producer['closed_at'] if closed else now)
        return max((value for value in reached if value is not None), default=None)

    def call(self, invocation_id: str) -> dict | None:
        """One call row with all its facts, from one read transaction, for its detail (C2-4b-2 §3.2).

        ``None`` when the index has no such call or none was built yet.
        """
        db = self._reader()
        if db is None:
            return None
        try:
            row = db.execute('SELECT * FROM calls WHERE invocation_id=?', (invocation_id,)).fetchone()
            if row is None:
                return None
            facts = [dict(fact) for fact in db.execute(
                'SELECT * FROM facts WHERE invocation_id=? ORDER BY occurred_at, producer_id, seq', (invocation_id,))]
            return {'call': dict(row), 'facts': facts}
        except sqlite3.DatabaseError:
            raise IndexUnavailable('request_index_unreadable') from None
        finally:
            db.close()

    def runs(self) -> dict | None:
        """Runs newest first, their producers and per-run call counts (key None: legacy), from one read."""
        db = self._reader()
        if db is None:
            return None
        try:
            return {'runs': [dict(row) for row in db.execute('SELECT * FROM runs ORDER BY run_id DESC')],
                    'attempts': [dict(row) for row in db.execute(
                        'SELECT producer_id, record_run, origin, started_at, closed, closed_at, live, health,'
                        " unreadable, read_issue FROM producers WHERE record_run IS NOT NULL AND state!='gone'"
                        ' ORDER BY producer_id')],
                    'counts': {row[0]: (row[1], row[2]) for row in db.execute(
                        "SELECT record_run, count(*), sum(state='failed') FROM calls GROUP BY record_run")}}
        except sqlite3.DatabaseError:
            raise IndexUnavailable('request_index_unreadable') from None
        finally:
            db.close()

    def _reader(self) -> sqlite3.Connection | None:
        """A query-only connection inside a read transaction; ``None`` before this version built an index."""
        try:
            validate_private(self.directory, directory=True)
            if not self.path.exists():
                return None
            validate_private(self.path)
            db = sqlite3.connect(self.path, timeout=1, isolation_level=None, check_same_thread=False)
        except (OSError, ValueError, sqlite3.DatabaseError):
            raise IndexUnavailable('request_index_unreadable') from None
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('BEGIN')
            if db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION:
                return db
        except sqlite3.DatabaseError:
            db.close()
            raise IndexUnavailable('request_index_unreadable') from None
        db.close()
        return None  # not built by this version yet; the next round rebuilds it

    def _connect(self, run: _Round) -> sqlite3.Connection:
        """Open, or rebuild: a different schema is cleared in place, a damaged file is replaced."""
        for attempt in (0, 1):
            db = None
            try:
                db = self._open()
                if db.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
                    self._reset(db)
                    run.rebuilt = True
                return db
            except sqlite3.DatabaseError as error:
                if db is not None:
                    db.close()
                if _busy(error) or attempt:
                    raise IndexUnavailable('request_index_unreadable') from None
                self._discard()
                run.rebuilt = True
            except (OSError, ValueError):
                if db is not None:
                    db.close()
                raise IndexUnavailable('request_index_unreadable') from None
        raise AssertionError('unreachable')

    def _open(self) -> sqlite3.Connection:
        if not self.path.exists():
            with private_open(self.path):
                pass
        for name in (_DATABASE, *_SIDECARS):
            if (self.directory / name).exists():
                validate_private(self.directory / name)
        db = sqlite3.connect(self.path, timeout=0, isolation_level=None, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA trusted_schema=OFF')
            if db.execute('PRAGMA journal_mode=WAL').fetchone()[0].lower() != 'wal':
                raise sqlite3.DatabaseError('Request index requires WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            for name in _SIDECARS:
                if (self.directory / name).exists():
                    validate_private(self.directory / name)
        except BaseException:
            db.close()
            raise
        return db

    def _discard(self) -> None:
        for name in (_DATABASE, *_SIDECARS):
            try:
                (self.directory / name).unlink(missing_ok=True)
            except OSError:
                raise IndexUnavailable('request_index_unreadable') from None

    def _reset(self, db: sqlite3.Connection) -> None:
        """Clear in place under a new build id, so every earlier cursor stops matching."""
        db.execute('BEGIN IMMEDIATE')
        try:
            tables = [row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            for table in tables:
                db.execute('DROP TABLE "{}"'.format(table.replace('"', '""')))
            for statement in _SCHEMA:
                db.execute(statement)
            for key, value in (('build_id', uuid.uuid4().hex), ('source_identity', None),
                               ('retention_seen', None), ('epoch', 0), ('pending_epoch', 0),
                               ('last_reconcile', self.clock()), ('next_stage', 0),
                               ('discovery_after', None)):
                _set(db, key, value)
            db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
            db.execute('COMMIT')
        except BaseException:
            db.execute('ROLLBACK')
            raise

    def _round(self, db: sqlite3.Connection, run: _Round) -> dict:
        try:
            identity = self._identity()
            retention = self.query.retention()
        except (OSError, ValueError):
            raise IndexUnavailable('execution_records_unreadable') from None
        previous = _get(db, 'source_identity')
        if previous is not None and previous != identity:
            self._reset(db)
            run.rebuilt = True
        with _transaction(db):
            _set(db, 'source_identity', identity)
            seen = _get(db, 'retention_seen')
            if previous is None or run.rebuilt:
                _set(db, 'retention_seen', retention)
                if retention['generation'] != 0:
                    # removed before this index existed
                    self._evicted(db, retention['last_evicted_at'] or self.clock())
            elif seen != retention:
                self._mark_pending(db, retention)
                self._derive(db, unsettled(db))
            # Periodic reconciliation catches segments removed without a
            # retention update (the store deletes before it writes the report).
            if (not self._eligible(db, 'reconcile')
                    and self.clock() - _get(db, 'last_reconcile') >= _RECONCILE_SECONDS):
                _set(db, 'epoch', _get(db, 'epoch') + 1)
                _set(db, 'last_reconcile', self.clock())
        try:
            self._discover(db, run)
            refresh_runs(db, self.query.root, self.clock())
        except (OSError, ValueError):
            raise IndexUnavailable('execution_records_unreadable') from None
        first = _get(db, 'next_stage') % len(_STAGES)
        order = _STAGES[first:] + _STAGES[:first]
        active = [s for s in order if s != 'reconcile' or self._eligible(db, 'reconcile')]
        remaining = run.deadline - time.monotonic()
        share = sum(_SHARES[s] for s in active)
        waiting = []
        if remaining > 0:
            for stage in active:
                window = time.monotonic() + remaining * _SHARES[stage] / share
                if self._stage(db, run, stage, min(window, run.deadline), guaranteed=True):
                    waiting.append(stage)
        for stage in waiting:  # leftover budget, in the same order
            if time.monotonic() < run.deadline:
                self._stage(db, run, stage, run.deadline, guaranteed=False)
        with _transaction(db):
            _set(db, 'next_stage', (first + 1) % len(_STAGES))
        behind = self._behind(db, run)
        return {'caught_up': not behind, 'behind': behind, 'build_id': _get(db, 'build_id'), 'wrote': True}

    def _identity(self) -> list:
        def stat(path: Path) -> list | None:
            try:
                info = os.stat(path, follow_symlinks=False)
            except FileNotFoundError:
                return None
            return [info.st_dev, info.st_ino]
        root = self.query.root
        return [os.path.normcase(str(root)), stat(root), stat(root / 'producers'), stat(root / 'runs')]

    def _retention(self) -> dict | None:
        try:
            return self.query.retention()
        except (OSError, ValueError):
            return None  # unreadable never passes for unchanged

    def _evicted(self, db: sqlite3.Connection, bound: float) -> None:
        _evicted(db, bound)

    def _derive(self, db: sqlite3.Connection, invocations: set[str]) -> None:
        derive(db, invocations)

    def _retention_evicted(self, db: sqlite3.Connection, seen: dict | None, retention: dict | None) -> None:
        """Bound what was removed between two retention reports (C2-4b-2 §2.4).

        Only the maintenance pass removes records, a whole run at a time, and
        its report says when the newest removed run ended: nothing removed is
        newer than that (or than now, without it). No removal order is assumed.
        """
        if not _trusted(retention):
            return  # behind as retention_unknown; the next readable report is compared with this one
        if retention['generation'] == 0 or _trusted(seen) and all(
                retention[key] == seen[key] for key in ('generation', 'removed_segments_total')):
            return
        self._evicted(db, retention['last_evicted_at'] or self.clock())

    def _mark_pending(self, db: sqlite3.Connection, retention: dict | None) -> None:
        """Every move of ``retention_seen`` records what it evicted, in the same transaction."""
        self._retention_evicted(db, _get(db, 'retention_seen'), retention)
        epoch = _get(db, 'epoch') + 1
        _set(db, 'epoch', epoch)
        _set(db, 'pending_epoch', epoch)
        _set(db, 'retention_seen', retention)

    def _behind(self, db: sqlite3.Connection, run: _Round) -> list[str]:
        def exists(sql: str, *args) -> bool:
            return db.execute(f'SELECT EXISTS({sql})', args).fetchone()[0] == 1
        checks = (
            ('index_rebuilt', run.rebuilt),
            ('discovery_incomplete', not run.discovered),
            ('producers_pending', exists("SELECT 1 FROM producers WHERE state IN ('new','gone')")),
            ('runs_pending', exists('SELECT 1 FROM runs WHERE checked IS NULL')),
            ('eviction_pending', exists('SELECT 1 FROM segments WHERE pending_delete>0')),
            ('records_unread', exists(f'SELECT 1 FROM segments WHERE {_UNREAD}')),
            ('reconcile_pending', self._pending(db)),
            ('retention_unknown', not _trusted(_get(db, 'retention_seen'))),
            ('retention_changed', run.retention_changed),
        )
        return [reason for reason, failed in checks if failed]

    # --------------------------------------------------------- discovery

    def _discover(self, db: sqlite3.Connection, run: _Round) -> None:
        """List producer names from the saved position; a pass's set difference waits for its end."""
        stop = time.monotonic() + _DISCOVERY_SECONDS
        while True:
            listing = self.query.producer_names(after=_get(db, 'discovery_after'), limit=_DISCOVERY_LIMIT)
            runs = listing.get('runs') or {}
            with _transaction(db):
                for name in listing['names']:
                    db.execute('INSERT OR IGNORE INTO seen VALUES(?)', (name,))
                    if runs.get(name):
                        db.execute('INSERT OR IGNORE INTO runs(run_id) VALUES(?)', (runs[name],))
                    row = db.execute('SELECT state FROM producers WHERE producer_id=?', (name,)).fetchone()
                    if row is None:
                        db.execute("INSERT INTO producers(producer_id,state,phase,record_run)"
                                   " VALUES(?,'new','manifest',?)", (name, runs.get(name)))
                    elif row['state'] == 'gone':
                        # Listed again before its facts were purged: read it from
                        # the start; surviving facts are deduplicated by seq.
                        db.execute("UPDATE producers SET state='new',phase='manifest' WHERE producer_id=?", (name,))
                        db.execute('DELETE FROM segments WHERE producer_id=?', (name,))
                if listing['complete']:
                    db.execute("UPDATE producers SET state='gone',phase='purge' WHERE state!='gone'"
                               ' AND producer_id NOT IN (SELECT producer_id FROM seen)')
                    db.execute('DELETE FROM seen')
                    _set(db, 'discovery_after', None)
                elif listing['next_after'] is None:
                    # Truncated listing: no trustworthy order, start over next round.
                    db.execute('DELETE FROM seen')
                    _set(db, 'discovery_after', None)
                else:
                    _set(db, 'discovery_after', listing['next_after'])
            if listing['complete']:
                run.discovered = True
                return
            if listing['next_after'] is None or time.monotonic() >= stop:
                return

    # ------------------------------------------------------------ stages

    def _eligible(self, db: sqlite3.Connection, stage: str) -> list[str]:
        args = (_get(db, 'epoch'),) if stage == 'reconcile' else ()
        return [row[0] for row in db.execute(
            f'SELECT producer_id FROM producers WHERE {_ELIGIBLE[stage]} ORDER BY producer_id', args)]

    def _pick(self, db: sqlite3.Connection, run: _Round, stage: str) -> sqlite3.Row | None:
        """Continue the stage's producer mid-cycle, else rotate to the next one not yet visited."""
        candidates = [p for p in self._eligible(db, stage) if p not in run.visited]
        if not candidates:
            return None
        pointer = _get(db, 'rotate_' + stage)
        current = db.execute('SELECT * FROM producers WHERE producer_id=?', (pointer,)).fetchone()
        if pointer in candidates and current['phase'] != 'manifest':
            return current
        following = [p for p in candidates if pointer is None or p > pointer]
        chosen = (following or candidates)[0]
        return db.execute('SELECT * FROM producers WHERE producer_id=?', (chosen,)).fetchone()

    def _stage(self, db: sqlite3.Connection, run: _Round, stage: str, until: float, *, guaranteed: bool) -> bool:
        """Run fragments until the window closes; True while the stage still has work."""
        done = 0
        while True:
            producer = self._pick(db, run, stage)
            if producer is None:
                return False
            kind = producer['phase']
            started = time.monotonic()
            if (done or not guaranteed) and started + self._cost.get(kind, 0.0) > until:
                return True
            self._fragment(db, run, stage, producer, until)
            self._cost[kind] = time.monotonic() - started
            done += 1

    # --------------------------------------------------------- fragments

    def _fragment(self, db: sqlite3.Connection, run: _Round, stage: str, producer: sqlite3.Row,
                  until: float) -> None:
        """One reader call plus its transaction: facts, progress, quality and derived rows together."""
        pid, phase = producer['producer_id'], producer['phase']
        before = self._retention()
        write = getattr(self.phases, '_' + phase)(db, producer, before, until)
        db.execute('BEGIN IMMEDIATE')
        try:
            pending = self._pending(db)
            coverage = _coverage(db, pid)
            affected = set(write() or ())
            row = db.execute('SELECT phase FROM producers WHERE producer_id=?', (pid,)).fetchone()
            if row is not None:
                _refresh_issue(db, pid)
            if _coverage(db, pid) != coverage:
                # Liveness, health, read quality or a listing in progress changed:
                # this producer's unfinished calls may now be running or ended.
                affected |= unsettled(db, pid)
            after = self._retention()
            if before != after or after != _get(db, 'retention_seen'):
                # Commit anyway; the round is not caught up and a reconcile is due.
                self._mark_pending(db, after)
                run.retention_changed = True
            if self._pending(db) != pending:
                affected |= unsettled(db)
            _set(db, 'rotate_' + stage, pid)
            # Last, so derivation sees this fragment's read quality and reconcile state.
            self._derive(db, affected)
            db.execute('COMMIT')
        except BaseException:
            db.execute('ROLLBACK')
            raise
        if row is None or row['phase'] == 'manifest':
            run.visited.add(pid)


    def _pending(self, db: sqlite3.Connection) -> bool:
        """A reconcile is owed: some readable producer has no complete list of the current generation."""
        return db.execute("SELECT EXISTS(SELECT 1 FROM producers WHERE listed_epoch<? AND unreadable=0"
                          " AND state!='gone')", (_get(db, 'pending_epoch'),)).fetchone()[0] == 1
