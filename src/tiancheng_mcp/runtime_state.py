"""Private transactional runtime history; never serializes executable objects."""
from __future__ import annotations

from dataclasses import dataclass, asdict
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from .execution_paths import FileLock, private_directory, private_open, validate_private, validate_root


@dataclass(frozen=True)
class PersistenceSettings:
    enabled: bool = False
    metadata_seconds: int = 7 * 86400
    result_seconds: int = 86400
    idempotency_seconds: int = 7 * 86400
    tombstone_seconds: int = 7 * 86400
    max_records: int = 4096
    result_bytes: int = 32 * 1024 * 1024
    database_bytes: int = 128 * 1024 * 1024

    @classmethod
    def parse(cls, doc=None):
        doc = {} if doc is None else doc
        if not isinstance(doc, dict) or set(doc) - set(asdict(cls())):
            raise ValueError('Invalid persistence configuration fields')
        settings = cls(**doc)
        if not isinstance(settings.enabled, bool):
            raise ValueError('Persistence enabled must be boolean')
        for key, value in asdict(settings).items():
            if key != 'enabled' and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
                raise ValueError(f'Persistence {key} must be a positive integer')
        if (settings.result_seconds > settings.metadata_seconds or
                settings.idempotency_seconds > settings.metadata_seconds or
                settings.database_bytes < 1024*1024 or settings.result_bytes > settings.database_bytes//2):
            raise ValueError('Persistence retention/capacity budgets are inconsistent')
        return settings

    def document(self):
        return asdict(self)


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':'), sort_keys=True).encode()


def recovery_actions(state: str, availability: str | None = None) -> list[str]:
    """Describe safe caller actions without granting a retry or replay."""

    if state in {'interrupted', 'outcome_unknown'}:
        return ['inspect', 'start_new_request']
    if availability in {'expired', 'unavailable', 'not_captured'}:
        return ['inspect', 'start_new_request']
    if availability == 'available':
        return ['read_result']
    return ['inspect']


def default_state_directory(workspace: Path, project_root: Path | None = None, *, environment=None) -> Path:
    if os.name == 'nt':
        base=(project_root or Path(__file__).resolve().parents[2])/'state'
    else:
        source = os.environ if environment is None else environment
        base=Path(source.get('XDG_STATE_HOME') or Path.home()/'.local/state')
        if not base.is_absolute():raise ValueError('XDG_STATE_HOME must be absolute')
        base=base/'tiancheng-mcp'
    namespace=hashlib.sha256(os.path.normcase(str(workspace.resolve())).encode()).hexdigest()[:24]
    return base/'runtime-state'/namespace


class RuntimeStore:
    """One writer per workspace-bound namespace, bounded reads and durable intents.

    JSON metadata and JSON result blobs share a transaction, so a terminal result
    reference never points at an uncommitted external file. SQLite rollback
    journals are covered by the private directory and a separate peak budget.
    """
    KINDS = frozenset({'session','run','job','process','media','artifact'})

    def __init__(self, root: Path, workspace: Path, settings: PersistenceSettings):
        self.settings = settings
        self.root = private_directory(validate_root(root, workspace))
        self.generation = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._closed = False
        self._last_error = None
        self._last_error_code = None
        self._last_cleanup = 0
        self._owner = FileLock(self.root/'runtime.lock').acquire()
        self._db = None
        self._mono = time.monotonic()
        self._anchor = time.time()
        try:
            self.path = self.root/'runtime.sqlite3'
            with private_open(self.path): pass
            self._identity = (self.path.stat().st_dev, self.path.stat().st_ino)
            for suffix in ('-journal','-wal','-shm'):
                sidecar = Path(str(self.path)+suffix)
                if sidecar.exists(): validate_private(sidecar)
            self._db = sqlite3.connect(self.path, timeout=.25, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            version = self._db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0,1): raise ValueError('Unsupported runtime state schema; original database preserved')
            self._db.execute('PRAGMA journal_mode=DELETE')
            self._db.execute('PRAGMA synchronous=FULL')
            self._db.execute('PRAGMA trusted_schema=OFF')
            if self._db.execute('PRAGMA quick_check(1)').fetchone()[0] != 'ok':
                raise ValueError('Runtime state is corrupt; original database preserved')
            size = self._db.execute('PRAGMA page_size').fetchone()[0]
            if self._db.execute('PRAGMA page_count').fetchone()[0]*size>settings.database_bytes:
                raise ValueError('Existing runtime database exceeds configured capacity')
            self._db.execute(f'PRAGMA max_page_count={max(1,settings.database_bytes//size)}')
            self._db.executescript('''
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS objects (
                    kind TEXT NOT NULL, id TEXT NOT NULL, parent TEXT, state TEXT NOT NULL,
                    generation TEXT NOT NULL, metadata BLOB NOT NULL, body BLOB, body_sha256 TEXT,
                    result_expires REAL, expires REAL NOT NULL, tombstone_until REAL NOT NULL,
                    updated REAL NOT NULL, PRIMARY KEY(kind,id));
                CREATE INDEX IF NOT EXISTS object_parent ON objects(kind,parent,updated);
                CREATE TABLE IF NOT EXISTS idempotency (
                    key TEXT PRIMARY KEY, operation TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    job_id TEXT NOT NULL, expires REAL NOT NULL);
                PRAGMA user_version=1;
            ''')
            identity = workspace.stat()
            binding = json.dumps([os.path.normcase(str(workspace.resolve())), identity.st_dev, identity.st_ino])
            previous = self._db.execute("SELECT value FROM meta WHERE key='workspace'").fetchone()
            if previous and previous[0] != binding:
                raise PermissionError('Runtime state belongs to a different workspace identity')
            clock = self._db.execute("SELECT value FROM meta WHERE key='clock'").fetchone()
            self._anchor = max(self._anchor, float(clock[0]) if clock else self._anchor)
            with self._db:
                self._db.execute("INSERT OR IGNORE INTO meta VALUES ('workspace',?)", (binding,))
                self._db.execute("INSERT OR IGNORE INTO meta VALUES ('namespace',?)", (uuid.uuid4().hex,))
            self.namespace = self._db.execute("SELECT value FROM meta WHERE key='namespace'").fetchone()[0]
            self.recovered = self._recover()
            self.cleanup()
        except BaseException:
            if self._db is not None: self._db.close()
            self._owner.release()
            raise

    def now(self):
        return max(time.time(), self._anchor + time.monotonic() - self._mono)

    def _check(self):
        if self._closed: raise RuntimeError('Runtime state owner is closed')
        validate_private(self.root,directory=True)
        validate_private(self.path)
        info = self.path.stat()
        if (info.st_dev,info.st_ino) != self._identity:
            raise PermissionError('Runtime state file identity changed')

    def _recover(self):
        recovered = 0
        with self._lock, self._db:
            cursor = self._db.execute("SELECT kind,id,state,metadata FROM objects WHERE state IN ('queued','starting','running')")
            for row in cursor:
                metadata = json.loads(row['metadata'])
                state = 'interrupted' if row['state']=='queued' else 'outcome_unknown'
                metadata.update(state=state, last_known_state=row['state'], recovery_reason='server_restart')
                if 'status' in metadata:
                    metadata['status'].update(state=state, result_available=False, finished_at=self.now())
                self._db.execute('UPDATE objects SET state=?,metadata=?,generation=? WHERE kind=? AND id=?',
                    (state,encode(metadata),self.generation,row['kind'],row['id']))
                recovered += 1
            self._clock()
        return recovered

    def _clock(self):
        self._db.execute("INSERT OR REPLACE INTO meta VALUES ('clock',?)", (str(self.now()),))

    def _write(self, kind, object_id, metadata, body, parent, state, ttl):
        if kind not in self.KINDS or not isinstance(object_id,str) or not 1<=len(object_id)<=128:
            raise ValueError('Invalid persistent object identity')
        raw = encode(metadata)
        if len(raw)>256*1024: raise ValueError('Runtime metadata exceeds byte budget')
        payload = encode(body) if body is not None else None
        if payload is not None and len(payload)>self.settings.result_bytes:
            raise ValueError('Runtime result exceeds persistent byte budget')
        old = self._db.execute('SELECT state,expires,result_expires,tombstone_until FROM objects WHERE kind=? AND id=?',
                               (kind,object_id)).fetchone()
        if old is None and self._db.execute('SELECT count(*) FROM objects').fetchone()[0]>=self.settings.max_records:
            self._last_error_code = 'RUNTIME_CAPACITY_REACHED'
            raise RuntimeError('Runtime record capacity reached; retention policy must reclaim space')
        now = self.now()
        active = {'queued','starting','running','active'}
        refresh = state in active or old is not None and old['state'] in active
        expiry = (old['expires'] if old and not refresh else
                  now+(ttl if ttl is not None else self.settings.metadata_seconds))
        body_expiry = old['result_expires'] if old else None
        if payload is not None and body_expiry is None:
            body_expiry=min(expiry,now+self.settings.result_seconds)
        tombstone = expiry+self.settings.tombstone_seconds
        self._db.execute('''INSERT OR REPLACE INTO objects VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
            (kind,object_id,parent,state,self.generation,raw,payload,
             hashlib.sha256(payload).hexdigest() if payload is not None else None,
             body_expiry,expiry,tombstone,now))
        self._clock()

    def put(self, kind, object_id, metadata, body=None, *, parent=None, state='complete', ttl=None):
        with self._lock:
            self._check()
            if self.now()-self._last_cleanup>=60:self.cleanup()
            try:
                with self._db: self._write(kind,object_id,metadata,body,parent,state,ttl)
            except Exception as exc:
                self._last_error=type(exc).__name__
                if self._last_error_code is None:
                    self._last_error_code = 'RUNTIME_WRITE_FAILED'
                raise

    def reserve_job(self, object_id, metadata, key=None, fingerprint=None):
        return self.reserve_task('job',object_id,metadata,key,fingerprint)

    def lookup_intent(self,key,operation,fingerprint):
        if key is None:return None
        if not isinstance(key,str) or not 1<=len(key)<=128:
            raise ValueError('idempotency_key must be 1-128 characters')
        with self._lock:
            self._check()
            previous=self._db.execute('SELECT * FROM idempotency WHERE key=? AND expires>?',
                (hashlib.sha256(key.encode()).hexdigest(),self.now())).fetchone()
            if previous is None:return None
            if (previous['operation'],previous['fingerprint'])!=(operation,fingerprint):
                raise ValueError('idempotency_key was already used for a different operation')
            return previous['job_id']

    def reserve_task(self,kind,object_id,metadata,key=None,fingerprint=None):
        with self._lock:
            self._check()
            if self.now()-self._last_cleanup>=60:self.cleanup()
            with self._db:
                existing=self.lookup_intent(key,metadata['operation'],fingerprint)
                if existing is not None:return existing
                if kind == 'run':
                    parent = metadata.get('session_id')
                    session = self._db.execute("SELECT state FROM objects WHERE kind='session' AND id=?", (parent,)).fetchone()
                    if session is None or session['state'] == 'closed':
                        raise PermissionError('Agent session is missing or closed')
                    active = self._db.execute("SELECT 1 FROM objects WHERE kind='run' AND parent=? AND state IN ('queued','starting','running')", (parent,)).fetchone()
                    if active:
                        raise RuntimeError('Only one active run is allowed per agent session')
                hashed = hashlib.sha256(key.encode()).hexdigest() if key is not None else None
                self._write(kind,object_id,metadata,None,metadata.get('session_id'),
                            'queued' if kind=='job' else 'starting',None)
                if hashed:
                    self._db.execute('INSERT OR REPLACE INTO idempotency VALUES (?,?,?,?,?)',
                        (hashed,metadata['operation'],fingerprint,object_id,self.now()+self.settings.idempotency_seconds))
                return None

    def get(self, kind, object_id, *, body=True):
        with self._lock:
            self._check()
            row = self._db.execute('SELECT kind,id,parent,state,generation,metadata,expires,result_expires,body_sha256,'
                'length(body) AS size FROM objects WHERE kind=? AND id=?',(kind,object_id)).fetchone()
            if row is None: raise FileNotFoundError('Unknown persistent object')
            result = dict(row)
            result['metadata'] = json.loads(result['metadata'])
            result['body'] = None
            now = self.now()
            if row['expires']<=now:
                result.update(state='expired',availability='expired')
            elif row['result_expires'] is not None and row['result_expires']<=now:
                result['availability']='expired'
            elif row['size'] is None:
                result['availability']='not_captured'
            elif row['size']>self.settings.result_bytes:
                result['availability']='unavailable'
            else:
                result['availability']='available'
                if body:
                    raw = self._db.execute('SELECT body FROM objects WHERE kind=? AND id=?',(kind,object_id)).fetchone()[0]
                    if hashlib.sha256(raw).hexdigest()!=row['body_sha256']:
                        raise ValueError('Persistent result integrity check failed')
                    result['body']=json.loads(raw)
            result['actions'] = recovery_actions(result['state'], result['availability'])
            return result

    def list(self, kind, *, parent=None, limit=50, offset=0):
        if (kind not in self.KINDS or not isinstance(limit,int) or isinstance(limit,bool) or not 1<=limit<=500
                or isinstance(offset,bool) or not isinstance(offset,int) or not 0<=offset<=1_000_000):
            raise ValueError('Invalid runtime history page')
        with self._lock:
            self._check()
            where = 'kind=?' + (' AND parent=?' if parent is not None else '')
            args = (kind,parent) if parent is not None else (kind,)
            rows = self._db.execute(f'SELECT id FROM objects WHERE {where} ORDER BY updated DESC,id LIMIT ? OFFSET ?',
                                    (*args,limit+1,offset)).fetchall()
            return {'items':[self.get(kind,r[0],body=False) for r in rows[:limit]],
                    'next_offset':offset+limit if len(rows)>limit else None}

    def cleanup(self):
        with self._lock:
            self._check()
            now=self.now()
            with self._db:
                expired=self._db.execute('UPDATE objects SET body=NULL,body_sha256=NULL WHERE result_expires<=? AND body IS NOT NULL',
                                         (now,)).rowcount
                self._db.execute('DELETE FROM idempotency WHERE expires<=?',(now,))
                removed=self._db.execute('''DELETE FROM objects
                    WHERE tombstone_until<=?
                      AND state NOT IN ('queued','starting','running','active')
                      AND NOT EXISTS (
                          SELECT 1 FROM objects child
                          WHERE child.parent=objects.id
                            AND child.state IN ('queued','starting','running','active')
                      )''', (now,)).rowcount
                self._clock()
            self._last_cleanup=now
            return {'results_reclaimed':expired,'records_removed':removed}

    def health(self):
        now = self.now()
        rows = self._db.execute(
            'SELECT kind,state,count(*) AS count FROM objects GROUP BY kind,state'
        ).fetchall()
        records = self._db.execute('SELECT count(*) FROM objects').fetchone()[0]
        tombstones = self._db.execute(
            'SELECT count(*) FROM objects WHERE expires<=? AND tombstone_until>?'
            , (now, now)
        ).fetchone()[0]
        result_bytes = self._db.execute(
            'SELECT coalesce(sum(length(body)),0) FROM objects WHERE body IS NOT NULL'
        ).fetchone()[0]
        idempotency = self._db.execute('SELECT count(*) FROM idempotency WHERE expires>?', (now,)).fetchone()[0]
        database_bytes = self.path.stat().st_size
        reason = None
        if self._closed:
            reason = 'closed'
        elif records >= self.settings.max_records:
            reason = 'record_capacity'
        elif database_bytes >= self.settings.database_bytes:
            reason = 'database_capacity'
        return {'enabled':True,'available':not self._closed,'admission_ready':reason is None,
                'admission_reason':reason,'schema_version':1,'namespace':self.namespace,
                'generation':self.generation,'recovered_tasks':self.recovered,
                'last_error_type':self._last_error,'last_error_code':self._last_error_code,
                'database_bytes':database_bytes,'peak_journal_budget_bytes':2*self.settings.database_bytes,
                'capacity':{'records_used':records,'records_max':self.settings.max_records,
                            'records_remaining':max(0,self.settings.max_records-records),
                            'tombstones':tombstones,'result_bytes_used':result_bytes,
                            'result_bytes_max':self.settings.result_bytes,
                            'idempotency_keys':idempotency,
                            'database_bytes_used':database_bytes,
                            'database_bytes_max':self.settings.database_bytes,
                            'object_counts':[dict(row) for row in rows]},
                'actions':(['inspect_capacity','wait_for_retention_or_adjust_budget']
                            if reason in {'record_capacity','database_capacity'} else []),
                'settings':self.settings.document()}

    def close(self):
        with self._lock:
            if self._closed:return
            self._closed=True
            try:self._db.close()
            finally:self._owner.release()
