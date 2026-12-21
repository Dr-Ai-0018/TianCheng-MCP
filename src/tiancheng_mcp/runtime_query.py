"""Local metadata-only viewer: no owner acquisition, recovery or task execution."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time
import os
import hashlib
import uuid

from .execution_paths import validate_root, validate_private, private_open, checked_path
from .runtime_state import RuntimeStore, PersistenceSettings, recovery_actions


class RequestPageChanged(ValueError):
    """Rows belonging to a paginated range changed; the caller must reload it."""


class RuntimeQuery(RuntimeStore):
    def _write(self,*args,**kwargs):
        raise PermissionError('Runtime query is read-only')

    put = _write
    reserve_task = _write
    cleanup = _write
    _recover = _write

    def __init__(self,root:Path,workspace:Path,settings:PersistenceSettings):
        self.root=validate_root(root,workspace)
        validate_private(self.root,directory=True)
        self.path=self.root/'runtime.sqlite3'
        validate_private(self.path)
        for suffix in ('-journal','-wal','-shm'):
            sidecar=Path(str(self.path)+suffix)
            if sidecar.exists():validate_private(sidecar)
        info=self.path.stat()
        if info.st_size>settings.database_bytes:raise ValueError('Database exceeds query byte budget')
        # A read-only SQLite connection may still create WAL/SHM files. RuntimeStore
        # uses rollback journals; refuse other SQLite journal formats before connecting.
        with self.path.open('rb') as stream:header=stream.read(20)
        if header[:16]==b'SQLite format 3\0' and header[18:20]!=b'\x01\x01':
            raise ValueError('Unsupported runtime journal format for read-only queries')
        self._identity=(info.st_dev,info.st_ino)
        self._workspace=workspace
        self.settings=settings
        self._closed=False
        self._lock=threading.RLock()
        self._mono=time.monotonic();self._anchor=time.time()
        self._db=sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=.25,check_same_thread=False)
        self._db.row_factory=sqlite3.Row
        try:
            self._db.execute('PRAGMA query_only=ON')
            self._db.execute('PRAGMA trusted_schema=OFF')
            if self._db.execute('PRAGMA user_version').fetchone()[0]!=1:
                raise ValueError('Unsupported runtime schema')
            identity=workspace.stat()
            binding=json.dumps([os.path.normcase(str(workspace.resolve())),identity.st_dev,identity.st_ino])
            previous=self._db.execute("SELECT value FROM meta WHERE key='workspace'").fetchone()
            if previous is None or previous[0]!=binding:raise PermissionError('Workspace identity changed')
            clock=self._db.execute("SELECT value FROM meta WHERE key='clock'").fetchone()
            if clock:self._anchor=max(self._anchor,float(clock[0]))
        except BaseException:
            self._db.close()
            raise

    @staticmethod
    def summary(saved):
        meta=saved['metadata']
        return {'kind':saved['kind'],'id':saved['id'],'parent':saved['parent'],
            'state':saved['state'],'generation':saved['generation'],
            'result_availability':saved['availability'],'expires':saved['expires'],
            'recovery_reason':meta.get('recovery_reason'),
            'result_projection':meta.get('result_projection',{}),
            'actions':recovery_actions(saved['state'],saved['availability']),
            'live_control_available':False,'state_source':'last_committed',
            'runtime_online':'unknown'}

    def status(self):
        with self._lock:
            self._check()
            rows=self._db.execute('SELECT kind,state,count(*) AS count FROM objects GROUP BY kind,state').fetchall()
            now=self.now()
            records=self._db.execute('SELECT count(*) FROM objects').fetchone()[0]
            tombstones=self._db.execute(
                'SELECT count(*) FROM objects WHERE expires<=? AND tombstone_until>?',(now,now)
            ).fetchone()[0]
            result_bytes=self._db.execute(
                'SELECT coalesce(sum(length(body)),0) FROM objects WHERE body IS NOT NULL'
            ).fetchone()[0]
            idempotency=self._db.execute(
                'SELECT count(*) FROM idempotency WHERE expires>?',(now,)
            ).fetchone()[0]
            database_bytes=self.path.stat().st_size
            reason=None
            if records>=self.settings.max_records:reason='record_capacity'
            elif database_bytes>=self.settings.database_bytes:reason='database_capacity'
            return {'available':True,'admission_ready':reason is None,'admission_reason':reason,
                'schema_version':1,'database_bytes':database_bytes,
                'capacity':{'records_used':records,'records_max':self.settings.max_records,
                    'records_remaining':max(0,self.settings.max_records-records),
                    'tombstones':tombstones,'result_bytes_used':result_bytes,
                    'result_bytes_max':self.settings.result_bytes,'idempotency_keys':idempotency,
                    'database_bytes_used':database_bytes,'database_bytes_max':self.settings.database_bytes,
                    'object_counts':[dict(row) for row in rows]},
                'actions':(['inspect_capacity','wait_for_retention_or_adjust_budget']
                    if reason in {'record_capacity','database_capacity'} else []),
                'query_mode':'read_only','runtime_online':'unknown','recovery_performed':False,
                'counts':[dict(row) for row in rows]}

    def recent(self,kind,*,limit=50,offset=0):
        page=self.list(kind,limit=limit,offset=offset)
        return {'items':[self.summary(item) for item in page['items']],
                'next_offset':page['next_offset'],'query_mode':'read_only','runtime_online':'unknown'}

    def show(self,kind,object_id):
        return self.summary(self.get(kind,object_id,body=False))

    def _request_row(self,kind,object_id,updated,providers):
        row=self.get(kind,object_id,body=False)
        row['updated']=updated
        if kind=='run':
            if row['parent'] not in providers:
                try:providers[row['parent']]=self.get('session',row['parent'],body=False)['metadata'].get('provider')
                except FileNotFoundError:providers[row['parent']]=None
            row['provider']=providers[row['parent']]
        return row

    def requests(self,kinds,*,before=None,limit=50):
        """Metadata of several kinds, newest first by (updated, kind, id).

        A cursor binds the key to an insertion watermark and a digest of the rows
        it has yet to return. New inserts do not join this range, and writes to
        rows already returned (active runs and processes write often) leave it
        alone; an unreturned row that is updated or deleted invalidates it rather
        than being silently skipped because its mutable ``updated`` key moved.
        """
        kinds=tuple(kinds)
        if (not kinds or set(kinds)-self.KINDS or type(limit) is not int or not 1<=limit<=200
                or before is not None and (not isinstance(before,tuple) or len(before)!=7)):
            raise ValueError('Invalid runtime request page')
        marks=','.join('?'*len(kinds))
        after=' AND (updated<? OR updated=? AND (kind>? OR kind=? AND id>?))'
        def remaining(ceiling,key):
            digest=hashlib.sha256()
            for row in self._db.execute(f'SELECT rowid,kind,id,updated FROM objects WHERE kind IN ({marks}) '
                    f'AND rowid<=?{after} ORDER BY updated DESC,kind,id',(*kinds,ceiling,key[0],key[0],key[1],key[1],key[2])):
                digest.update(json.dumps(tuple(row),separators=(',',':')).encode()+b'\n')
            return digest.hexdigest()
        with self._lock:
            self._check()
            self._db.execute('BEGIN')  # keys and metadata share one read snapshot
            try:
                if before is None:
                    ceiling=self._db.execute(f'SELECT coalesce(max(rowid),0) FROM objects WHERE kind IN ({marks})',
                                             kinds).fetchone()[0]
                    total=self._db.execute(f'SELECT count(*) FROM objects WHERE kind IN ({marks}) AND rowid<=?',
                                           (*kinds,ceiling)).fetchone()[0]
                    snapshot_time=self.now()
                else:
                    ceiling,snapshot_time,total=before[3],before[5],before[6]
                    if remaining(ceiling,before[:3])!=before[4]:
                        raise RequestPageChanged('Request history changed; reload the list')
                where,args=f'kind IN ({marks}) AND rowid<=?',[*kinds,ceiling]
                if before is not None:
                    where+=after
                    args+=[before[0],before[0],before[1],before[1],before[2]]
                rows=self._db.execute(f'SELECT kind,id,updated FROM objects WHERE {where} '
                                      'ORDER BY updated DESC,kind,id LIMIT ?',(*args,limit+1)).fetchall()
                providers={};items=[]
                for row in rows[:limit]:
                    items.append(self._request_row(row['kind'],row['id'],row['updated'],providers))
                last=(rows[limit-1]['updated'],rows[limit-1]['kind'],rows[limit-1]['id']) if len(rows)>limit else None
                return {'items':items,'total':total,'snapshot_time':snapshot_time,
                        'next':(*last,ceiling,remaining(ceiling,last),snapshot_time,total) if last is not None else None}
            finally:
                self._db.rollback()  # end the read transaction; no recovery or writes

    def request_scan(self,kinds,choose):
        """Every request key in one read snapshot; ``choose(keys)`` picks the rows to load from that snapshot.

        Keys are ``(rowid, kind, id, updated)``. Agent-owned processes are left
        out here, before any page is chosen: their run stands for them. ``choose``
        returns ``(picked, result)`` where ``picked`` lists ``(kind, id, updated)``;
        its exceptions propagate.
        """
        kinds=tuple(kinds)
        if not kinds or set(kinds)-self.KINDS:raise ValueError('Invalid runtime request scan')
        marks=','.join('?'*len(kinds))
        with self._lock:
            self._check()
            self._db.execute('BEGIN')
            try:
                keys=[tuple(row[:4]) for row in self._db.execute(
                    "SELECT rowid,kind,id,updated,CASE WHEN kind='process' THEN metadata END"
                    f' FROM objects WHERE kind IN ({marks})',kinds)
                    if row[1]!='process' or json.loads(row[4]).get('owner')=='process']
                picked,result=choose(keys)
                providers={}
                rows={(kind,object_id):self._request_row(kind,object_id,updated,providers)
                      for kind,object_id,updated in picked}
                return {'rows':rows,'result':result}
            finally:
                self._db.rollback()

    def request(self,kind,object_id):
        with self._lock:
            self._check()
            self._db.execute('BEGIN')
            try:
                found=self._db.execute('SELECT updated FROM objects WHERE kind=? AND id=?',(kind,object_id)).fetchone()
                if found is None:raise FileNotFoundError('Unknown persistent object')
                return self._request_row(kind,object_id,found['updated'],{})
            finally:
                self._db.rollback()

    def backup(self,destination:Path):
        destination=checked_path(destination.absolute())
        validate_root(destination.parent,self._workspace)
        validate_private(destination.parent,directory=True)
        if destination.exists() or destination==self.path:
            raise FileExistsError('Backup requires a new private file')
        temporary=destination.with_name('.'+destination.name+'.'+uuid.uuid4().hex+'.tmp')
        try:
            with private_open(temporary):pass
            deadline=time.monotonic()+10
            page_size=self._db.execute('PRAGMA page_size').fetchone()[0]
            def progress(status,remaining,total):
                if time.monotonic()>deadline:raise TimeoutError('Backup budget exceeded')
                if total*page_size>self.settings.database_bytes:
                    raise ValueError('Backup exceeds bounded page budget')
            with self._lock:
                self._check()
                target=sqlite3.connect(temporary)
                try:
                    self._db.backup(target,pages=32,progress=progress,sleep=.01)
                    if target.execute('PRAGMA quick_check(1)').fetchone()[0]!='ok':
                        raise ValueError('Backup integrity check failed')
                finally:target.close()
            if temporary.stat().st_size>self.settings.database_bytes:
                raise ValueError('Backup exceeds configured byte budget')
            digest=hashlib.sha256()
            with temporary.open('rb') as stream:
                while block:=stream.read(1024*1024):digest.update(block)
            with private_open(temporary,'r+b') as stream:os.fsync(stream.fileno())
            validate_private(temporary)
            checked_path(destination)
            os.link(temporary,destination)  # Atomic publication, refuses overwrite.
            return {'saved':True,'bytes':destination.stat().st_size,'sha256':digest.hexdigest(),
                    'consistent_snapshot':True,'runtime_changed':False}
        finally:temporary.unlink(missing_ok=True)

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed=True;self._db.close()

    def __enter__(self):return self
    def __exit__(self,*args):self.close()
