"""Bounded per-process JSONL persistence. Observation faults never undo work.

Each writing process owns one folder inside one run (see ``execution_layout``).
It never reads, locks or deletes another run's or another process's files:
budgets are per process, and anything store-wide (usage, sealing abandoned
writers, optional clean-up) belongs to the separate maintenance pass.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid

from .execution_config import CaptureSettings
from .execution_events import KINDS, OUTCOMES, PHASES, label, redact_output, safe_resources, safe_result, safe_target, utc
from .execution_layout import RUN_KINDS, RUNS, new_id, run_directory
from .execution_paths import FileLock, atomic_json, private_directory, private_open, validate_private, validate_root

_SEGMENT = re.compile(r'(summary|detail)-[0-9]{6}\.jsonl\Z')
_UUID = re.compile(r'[a-f0-9]{32}\Z')
_FIELDS = {'operation_id', 'parent_operation_id', 'invocation_id', 'origin_invocation_id', 'resources',
           'kind', 'phase', 'tool', 'provider', 'target', 'origin', 'evidence', 'invocation_outcome',
           'operation_outcome', 'result', 'capture', 'detail_refs'}
_TERMINAL = ('completed', 'failed', 'denied', 'closed')


def encoded(document: dict) -> bytes:
    return (json.dumps(document, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')


def read_json(path: Path, maximum: int = 128 * 1024) -> dict:
    validate_private(path)
    with path.open('rb') as stream:
        raw = stream.read(maximum + 1)
    if len(raw) > maximum: raise ValueError('Record metadata exceeds its budget')
    value = json.loads(raw)
    if not isinstance(value, dict): raise ValueError('Invalid record metadata')
    return value


@dataclass(frozen=True)
class StoreLimits:
    # Internal test injection only; user configuration retains validated MiB
    # limits. Tiny values let real rotation/pressure tests stay inexpensive.
    segment_bytes: int = 5 * 1024 * 1024
    normal_items: int = 1024
    normal_bytes: int = 4 * 1024 * 1024
    critical_items: int = 256
    critical_bytes: int = 1024 * 1024
    # Per-process caps; None uses the configured summary/detail MiB.
    summary_bytes: int | None = None
    detail_bytes: int | None = None
    sync_seconds: float = 1.0
    # An unchanged manifest is still rewritten this often (a liveness hint).
    manifest_refresh_seconds: float = 300.0


# Health fields that move without changing what readers act on.
_VOLATILE_HEALTH = frozenset({'queue_depth', 'queue_bytes', 'observed_seq', 'written_seq', 'last_sync_time'})


def _health_key(health: dict) -> tuple:
    return tuple(sorted((k, v) for k, v in health.items() if k not in _VOLATILE_HEALTH))


class ExecutionStore:
    def __init__(self, root: Path, settings: CaptureSettings | None = None,
                 *, workspace: Path | None = None, limits: StoreLimits | None = None,
                 producer_origin: str = 'local_admin', run_id: str | None = None) -> None:
        """``run_id`` joins that run (a supervisor's); otherwise this process starts its own."""
        if producer_origin not in RUN_KINDS:
            raise ValueError('Invalid producer origin')
        self.producer_origin = producer_origin
        self.settings = settings or CaptureSettings()
        self.root = Path(os.path.abspath(root)) if self.settings.mode == 'off' else validate_root(root, workspace)
        self.limits = limits or StoreLimits()
        self.producer_id = new_id()
        self.run_id = run_id or new_id()
        self.directory = run_directory(self.root, self.run_id) / self.producer_id
        self.started = time.monotonic()
        self._condition = threading.Condition()
        self._normal, self._critical = deque(), deque()
        self._normal_bytes = self._critical_bytes = 0
        self._seq = self._written = self._synced = 0
        self._failures = self._dropped_summary = self._dropped_detail = 0
        self._last_error = None
        self._loss_pending = 0
        self._loss_first = self._loss_last = None
        self._stopping = self._closed = False
        self._available = False
        self._thread = None
        self._owner = self._run_owner = None
        self._files: dict[str, tuple[Path, object]] = {}
        self._numbers = {'summary': 0, 'detail': 0}
        self._used = {'summary': 0, 'detail': 0}
        self._summary_full = False  # once the summary cap is hit, losses are only counted
        self._segments: list[dict] = []
        self._last_sync = None
        self._published_key: tuple | None = None
        self._published_at = 0.0
        self._manifest = {'schema_version': 1, 'producer_id': self.producer_id, 'run_id': self.run_id,
                          'origin': producer_origin, 'mode': self.settings.mode, 'started_at': utc(),
                          'closed': False}
        if self.settings.mode == 'off': return
        try:
            self._open_run(run_id)
            private_directory(self.directory, self.root)
            self._owner = FileLock(self.directory / 'owner.lock').acquire()
            self._write_manifest()
            self._available = True
            self._thread = threading.Thread(target=self._writer, name='execution-record-writer', daemon=True)
            self._thread.start()
            self.publish(self._producer_event('started'))
        except Exception as exc:
            self.note_failure(type(exc).__name__)
            self._release_locks()

    def _open_run(self, requested: str | None) -> None:
        private_directory(self.root)  # an existing root must itself be private, not only runs/
        private_directory(self.root / RUNS, self.root)
        directory = run_directory(self.root, self.run_id)
        if requested is not None:
            try:
                validate_private(directory, directory=True)
                validate_private(directory / 'run.json')
                if read_json(directory / 'run.json').get('closed') is not False:
                    raise ValueError('Run already ended')  # a leftover process must not add to a finished run
                return
            except (OSError, ValueError):
                # The owner's run is missing or unusable: keep recording in a
                # run of our own rather than not at all.
                self.run_id = new_id()
                directory = run_directory(self.root, self.run_id)
                self.directory = directory / self.producer_id
                self._manifest['run_id'] = self.run_id
                self._manifest['run_join_failed'] = True
        private_directory(directory, self.root)
        self._run_owner = FileLock(directory / 'owner.lock').acquire()
        self._run = {'schema_version': 1, 'run_id': self.run_id, 'kind': self.producer_origin,
                     'owner_producer_id': self.producer_id, 'started_at': self._manifest['started_at'],
                     'closed': False}
        atomic_json(directory / 'run.json', encoded(self._run))

    def end_run(self, reason: str) -> None:
        """Record why the run ended, for the run's owner only; idempotent."""
        if self._run_owner is None or self._run.get('closed'):
            return
        try:
            self._run.update(closed=True, closed_at=utc(), end_reason=label(reason) or 'unknown')
            atomic_json(run_directory(self.root, self.run_id) / 'run.json', encoded(self._run))
        except Exception as exc:
            self.note_failure(type(exc).__name__)

    def _release_locks(self) -> None:
        for name in ('_owner', '_run_owner'):
            lock = getattr(self, name)
            if lock is not None:
                try: lock.release()
                except OSError: pass
                setattr(self, name, None)

    def _producer_event(self, phase: str, result: dict | None = None) -> dict:
        return {'operation_id': None, 'parent_operation_id': None, 'invocation_id': None,
            'kind': 'integrity' if phase == 'loss' else 'producer', 'phase': phase,
            'origin': {'channel': self.producer_origin}, 'evidence': 'observed',
            'invocation_outcome': 'unknown', 'operation_outcome': 'unknown',
            'result': result or {}, 'capture': {'mode': self.settings.mode, 'payload_truncated': False}}

    def note_failure(self, error: str) -> None:
        with self._condition:
            self._failures = min(self._failures + 1, 2**63 - 1)
            self._last_error = label(error) or 'ObservationError'

    def _project(self, payload: dict, channel: str) -> dict:
        allowed = _FIELDS if channel == 'summary' else {'operation_id', 'parent_operation_id', 'invocation_id',
            'kind', 'phase', 'stream', 'text', 'source_bytes', 'capture'}
        if not isinstance(payload, dict) or set(payload) - allowed:
            raise ValueError('Unexpected event payload')
        for key in ('operation_id', 'parent_operation_id', 'invocation_id', 'origin_invocation_id'):
            value = payload.get(key)
            if value is not None and (not isinstance(value, str) or not _UUID.fullmatch(value)):
                raise ValueError('Invalid observation identity')
        if payload.get('kind') not in KINDS or payload.get('phase') not in PHASES:
            raise ValueError('Invalid observation phase')
        capture = payload.get('capture', {})
        if not isinstance(capture, dict) or capture.get('mode') not in ('off', 'summary', 'detail'):
            raise ValueError('Invalid capture policy')
        result = {key: payload.get(key) for key in ('operation_id', 'parent_operation_id', 'invocation_id', 'kind', 'phase')}
        result['capture'] = {'mode': capture['mode'], 'payload_truncated': bool(capture.get('payload_truncated')),
                             'capture_disabled': bool(capture.get('capture_disabled'))}
        if channel == 'detail':
            if self.settings.mode != 'detail' or payload.get('stream') not in ('stdout', 'stderr') or not isinstance(payload.get('text'), str):
                raise ValueError('Invalid detail event')
            if time.monotonic() - self.started >= self.settings.detail_window_minutes * 60:
                return {}
            text, clipped = redact_output(payload['text'], 12 * 1024)
            result.update(stream=payload['stream'], text=text,
                          source_bytes=payload.get('source_bytes') if type(payload.get('source_bytes')) is int else 0)
            result['capture']['payload_truncated'] |= clipped
        else:
            if payload.get('operation_outcome', 'unknown') not in OUTCOMES:
                raise ValueError('Invalid operation outcome')
            origin = payload.get('origin', {})
            if not isinstance(origin, dict): raise ValueError('Invalid origin')
            result.update(origin={'channel': origin.get('channel') if origin.get('channel') in RUN_KINDS else 'mcp'},
                evidence=payload.get('evidence') if payload.get('evidence') in ('observed','inferred','unavailable') else 'unavailable',
                invocation_outcome=payload.get('invocation_outcome') if payload.get('invocation_outcome') in ('accepted','returned','error','unknown') else 'unknown',
                operation_outcome=payload.get('operation_outcome', 'unknown'), result=safe_result(payload.get('result')),
                resources=safe_resources(payload.get('resources')), target=safe_target(payload.get('target')),
                tool=label(payload.get('tool')), provider=label(payload.get('provider')),
                origin_invocation_id=payload.get('origin_invocation_id'), detail_refs=[])
        return result

    def publish(self, payload: dict, *, channel: str = 'summary') -> str:
        if self.settings.mode == 'off': return 'disabled'
        try:
            if channel not in ('summary', 'detail'): raise ValueError('Invalid event channel')
            event = self._project(payload, channel)
            if not event: return 'disabled'
            critical = channel == 'summary' and event['phase'] not in ('progress',)
            with self._condition:
                if self._stopping or not self._available:
                    self._drop(channel); return 'dropped'
                self._seq += 1
                event.update(schema_version=1, producer_id=self.producer_id, event_id=uuid.uuid4().hex,
                    seq=self._seq, occurred_at=utc(), recorded_at='0000-00-00T00:00:00.000000+00:00',
                    elapsed_ms=int((time.monotonic() - self.started) * 1000), channel=channel)
                raw = encoded(event)
                if len(raw) > (4096 if channel == 'summary' else 16384):
                    self._drop(channel, self._seq); return 'dropped'
                q = self._critical if critical else self._normal
                max_items = self.limits.critical_items if critical else self.limits.normal_items
                maximum = self.limits.critical_bytes if critical else self.limits.normal_bytes
                used = self._critical_bytes if critical else self._normal_bytes
                if len(q) >= max_items or used + len(raw) > maximum:
                    self._drop(channel, self._seq); return 'dropped'
                q.append((self._seq, channel, event, len(raw)))
                if critical: self._critical_bytes += len(raw)
                else: self._normal_bytes += len(raw)
                self._condition.notify_all()
            return 'accepted'
        except Exception as exc:
            self.note_failure(type(exc).__name__)
            with self._condition: self._drop(channel)
            return 'dropped'

    def _drop(self, channel: str, seq: int | None = None) -> None:
        if channel == 'detail': self._dropped_detail += 1
        else: self._dropped_summary += 1
        self._loss_pending += 1
        if seq is not None:
            self._loss_first = seq if self._loss_first is None else min(seq, self._loss_first)
            self._loss_last = seq if self._loss_last is None else max(seq, self._loss_last)

    def health(self) -> dict:
        with self._condition:
            return {'mode': self.settings.mode, 'producer_id': self.producer_id, 'run_id': self.run_id,
                'storage_available': self._available, 'queue_depth': len(self._normal) + len(self._critical),
                'queue_bytes': self._normal_bytes + self._critical_bytes,
                'dropped_summary': self._dropped_summary, 'dropped_detail': self._dropped_detail,
                'write_failure_count': self._failures, 'last_error_type': self._last_error,
                'observed_seq': self._seq, 'written_seq': self._written, 'synced_seq': self._synced,
                'last_sync_time': self._last_sync, 'shutdown_incomplete': self._stopping and not self._closed}

    def _write_manifest(self) -> None:
        health = self.health()
        if self._manifest['closed']:
            # This snapshot is committed atomically only after the final sync.
            health.update(storage_available=False, shutdown_incomplete=False)
        raw = encoded({**self._manifest, 'segments': self._segments, 'health': health})
        if len(raw) > 128 * 1024: raise RuntimeError('Producer manifest exceeds its budget')
        atomic_json(self.directory / 'manifest.json', raw)
        self._published_key, self._published_at = _health_key(health), time.monotonic()

    def _metadata_due(self) -> bool:
        return (self._published_key != _health_key(self.health())
                or time.monotonic() - self._published_at >= self.limits.manifest_refresh_seconds)

    def _cap(self, channel: str) -> int:
        configured = self.limits.summary_bytes if channel == 'summary' else self.limits.detail_bytes
        return configured if configured is not None else getattr(self.settings, channel + '_max_mib') * 1024 * 1024

    def _write_event(self, channel: str, event: dict) -> None:
        event = {**event, 'recorded_at': utc()}
        raw = encoded(event)
        if self._used[channel] + len(raw) > self._cap(channel):
            if channel == 'summary': self._summary_full = True
            raise RuntimeError('Record storage budget exhausted')
        current = self._files.get(channel)
        if current is None or current[1].tell() + len(raw) > self.limits.segment_bytes:
            if current:
                current[1].flush(); os.fsync(current[1].fileno()); current[1].close()
                self._files.pop(channel)
            self._numbers[channel] += 1
            if self._numbers[channel] > 999999: raise RuntimeError('Segment identifiers exhausted')
            path = self.directory / f'{channel}-{self._numbers[channel]:06d}.jsonl'
            # Rotation is rare: re-check the whole ancestor chain and the
            # folder's ACL, since it may have been swapped since start-up.
            validate_private(self.directory, directory=True)
            current = (path, private_open(path, trusted=self.directory))
            self._files[channel] = current
            self._segments.append({'name': path.name, 'channel': channel, 'first_seq': event['seq'], 'last_seq': event['seq']})
        handle = current[1]; handle.seek(0, os.SEEK_END); offset = handle.tell()
        try:
            handle.write(raw); handle.flush()
        except Exception:
            handle.seek(offset); handle.truncate(); raise
        self._used[channel] += len(raw)
        segment = next(s for s in self._segments if s['name'] == current[0].name)
        segment['last_seq'] = event['seq']
        with self._condition: self._written = event['seq']

    def _sync(self, *, metadata: bool) -> None:
        for _, handle in self._files.values(): handle.flush(); os.fsync(handle.fileno())
        with self._condition:
            self._synced = self._written; self._last_sync = utc()
        if metadata:
            self._write_manifest()

    def _next_item(self):
        with self._condition:
            if not self._normal and not self._critical:
                if self._stopping: return None, True
                self._condition.wait(timeout=self.limits.sync_seconds)
            candidates = [q for q in (self._normal, self._critical) if q]
            if not candidates: return None, False
            q = min(candidates, key=lambda q: q[0][0]); item = q.popleft()
            if q is self._critical: self._critical_bytes -= item[3]
            else: self._normal_bytes -= item[3]
            return item, False

    def _report_loss(self) -> None:
        with self._condition:
            # A loss event could not be stored either: publishing it would only
            # drop again and loop. The counts stay in health (manifest).
            if not self._loss_pending or self._stopping or self._summary_full: return
            pending, first, last = self._loss_pending, self._loss_first, self._loss_last
            self._loss_pending = 0; self._loss_first = self._loss_last = None
        outcome = self.publish(self._producer_event('loss', {'dropped_count': pending,
            'loss_first_seq': first, 'loss_last_seq': last}))
        if outcome != 'accepted':
            with self._condition:
                self._loss_pending += pending
                if first is not None: self._loss_first = first
                if last is not None: self._loss_last = last

    def _writer(self) -> None:
        synced_at = time.monotonic()
        try:
            while True:
                item, done = self._next_item()
                if done: break
                written = False
                try:
                    if item:
                        self._write_event(item[1], item[2])
                        written = True
                    due = time.monotonic() - synced_at >= self.limits.sync_seconds
                    if due or (item and item[2]['phase'] in _TERMINAL):
                        # An idle tick with nothing new writes nothing at all.
                        metadata = due and not self._stopping and self._metadata_due()
                        with self._condition: unsynced = self._written != self._synced
                        if unsynced or metadata: self._sync(metadata=metadata)
                        if due: synced_at = time.monotonic()
                except Exception as exc:
                    self.note_failure(type(exc).__name__)
                    if item and not written:
                        with self._condition: self._drop(item[1], item[0])
                    # Avoid a busy loop on a stalled/broken disk. The bounded
                    # admission queues keep producer calls independent.
                    time.sleep(min(0.05, self.limits.sync_seconds))
                self._report_loss()
            self._sync(metadata=False)
            self._manifest['closed'] = True
            self._manifest['closed_at'] = utc()
            self._write_manifest()
            with self._condition: self._closed = True
        except Exception as exc:
            self.note_failure(type(exc).__name__)
        finally:
            with self._condition:
                self._available = False
            for _, handle in self._files.values():
                try: handle.close()
                except OSError: pass
            if self._closed: self.end_run('closed')
            self._release_locks()

    def close(self, deadline_seconds: float = 2) -> str:
        if self.settings.mode == 'off': return 'drained'
        budget = max(0, min(deadline_seconds, 2))
        with self._condition:
            already = self._stopping
        if not already: self.publish(self._producer_event('closed'))
        with self._condition:
            self._stopping = True; self._condition.notify_all()
        if self._thread: self._thread.join(timeout=budget)
        else: self._release_locks()
        return 'drained' if self._closed else 'incomplete'
