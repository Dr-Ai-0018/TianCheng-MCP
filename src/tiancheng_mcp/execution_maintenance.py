"""Store-wide upkeep for execution records, kept off every write path.

One pass, run by whoever takes ``<root>/maintenance.lock`` without waiting
(in practice the tc supervisor, shortly after start and then every few hours):

1. seal: a writer or run whose ``owner.lock`` is free but whose cover still
   says open died without closing; it is marked ``closed_by='sweeper'`` and
   keeps a ``shutdown_incomplete`` flag so readers still report it;
2. measure: ``usage.json`` with total bytes, run and attempt counts, the
   oldest run and how many runs started in the last hour;
3. warn: above ``warnTotalMiB``, or a crash storm of new runs;
4. clean up, only with ``autoCleanup`` on: whole ended runs, oldest first,
   are first renamed to ``runs/.retired-<id>`` and deleted on the next pass.
   ``retention.json`` is updated before the rename, so readers (the request
   index) know records went away and how recent the newest of them was.

Every run and attempt folder is checked for links and private ACLs before it
is read; unsafe ones are reported and left alone. The legacy ``producers/``
folder is measured but never sealed or deleted.
"""
from __future__ import annotations

import os
from pathlib import Path
import threading
import time

from .execution_config import CaptureSettings
from .execution_events import utc
from .execution_layout import IDENTIFIER, LEGACY, RETIRED, RUNS
from .execution_paths import FileLock, atomic_json, validate_private
from .execution_store import encoded, read_json

USAGE = 'usage.json'
CRASH_STORM_RUNS = 30  # runs started within one hour
FIRST_DELAY_SECONDS = 60
INTERVAL_SECONDS = 6 * 3600


def _started(identifier: str) -> float:
    return int(identifier[:12], 16) / 1000


def _bytes(directory: Path) -> tuple[int, int]:
    """Total file size, and how many summary segments are among the files."""
    total = summaries = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.is_file(follow_symlinks=False):
                total += entry.stat(follow_symlinks=False).st_size
                summaries += entry.name.startswith('summary-')
    return total, summaries


def _seal(directory: Path, cover: str, **fields) -> bool:
    """Close a cover whose owner is gone; holding its lock keeps the owner from coming back."""
    try:
        lock = FileLock(directory / 'owner.lock', create=False, trusted=directory).acquire()
    except (OSError, ValueError):
        return False  # alive, or no lock yet: not ours to judge
    try:
        document = read_json(directory / cover)
        if document.get('closed') is not False:
            return False
        document.update(closed=True, closed_at=utc(), closed_by='sweeper', **fields)
        if isinstance(document.get('health'), dict):
            document['health'] = {**document['health'], 'shutdown_incomplete': True}
        atomic_json(directory / cover, encoded(document))
        return True
    finally:
        lock.release()


def _closed(directory: Path, cover: str) -> bool:
    try:
        return read_json(directory / cover).get('closed') is True
    except (OSError, ValueError):
        return False  # missing or unreadable: unknown, so not done


def _check_writers_quiet(directory: Path) -> None:
    """Raise unless every owner lock of the run can be taken right now.

    The locks are released before the rename (Windows cannot rename a folder
    with open files inside); a writer cannot join an ended run, and one that
    reopens its lock in between makes the rename fail on Windows.
    """
    held = []
    try:
        for name in ['', *sorted(n for n in os.listdir(directory) if IDENTIFIER.fullmatch(n))]:
            folder = directory / name if name else directory
            held.append(FileLock(folder / 'owner.lock', create=False, trusted=folder).acquire())
    finally:
        for lock in held:
            lock.release()


def _remove(directory: Path, depth: int = 1) -> None:
    """Delete a retired run: plain files and attempt folders only, never through a link."""
    validate_private(directory, directory=True)
    with os.scandir(directory) as entries:
        listed = list(entries)
    for entry in listed:
        if entry.is_symlink() or getattr(entry, 'is_junction', lambda: False)():
            raise PermissionError('Retired run contains a link')
        if entry.is_dir(follow_symlinks=False):
            if depth == 0:
                raise PermissionError('Unexpected nesting in a retired run')
            _remove(Path(entry.path), depth - 1)
        else:
            os.remove(entry.path)
    os.rmdir(directory)


class _Pass:
    def __init__(self, root: Path, settings: CaptureSettings, current_run: str | None, budget: float):
        self.root, self.settings, self.current_run = root, settings, current_run
        self.deadline = time.monotonic() + budget
        self.ended: list[tuple[str, int, int, str]] = []  # (run_id, bytes, summaries, closed_at): clean-up candidates
        self.report = {'schema_version': 1, 'measured_at': utc(), 'total_bytes': 0, 'runs': 0,
                       'attempts': 0, 'legacy_producers': 0, 'oldest_run_at': None, 'runs_last_hour': 0,
                       'sealed': 0, 'unsafe': 0, 'retired': 0, 'deleted': 0, 'complete': True,
                       'warn_total_bytes': settings.warn_total_mib * 1024 * 1024,
                       'auto_cleanup': settings.auto_cleanup, 'warnings': []}

    def out_of_time(self) -> bool:
        if time.monotonic() > self.deadline:
            self.report['complete'] = False
        return not self.report['complete']

    def run(self) -> dict:
        runs = self.root / RUNS
        names = sorted(os.listdir(runs)) if runs.is_dir() else []
        for name in names:
            if name.startswith(RETIRED) and not self.out_of_time():
                try:
                    _remove(runs / name); self.report['deleted'] += 1
                except OSError:
                    self.report['unsafe'] += 1  # left in place; retried next pass
        for name in names:
            if IDENTIFIER.fullmatch(name) and not self.out_of_time():
                self.visit_run(runs / name)
        self.visit_legacy()
        self.warn()
        if self.settings.auto_cleanup and self.report['complete']:
            self.retire()
        atomic_json(self.root / USAGE, encoded(self.report))
        return self.report

    def visit_run(self, directory: Path) -> None:
        report, started = self.report, _started(directory.name)
        try:
            validate_private(directory, directory=True)
            size, summaries = _bytes(directory)
            writers_done = True
            for name in sorted(os.listdir(directory)):
                if IDENTIFIER.fullmatch(name):
                    attempt = directory / name
                    validate_private(attempt, directory=True)
                    size, summaries = (a + b for a, b in zip((size, summaries), _bytes(attempt)))
                    report['attempts'] += 1
                    report['sealed'] += _seal(attempt, 'manifest.json')
                    # A writer that joined may outlive the run's owner: still live, or unknown, is not done.
                    writers_done &= _closed(attempt, 'manifest.json')
            report['sealed'] += _seal(directory, 'run.json', end_reason='abandoned')
            cover = read_json(directory / 'run.json')
            ended = cover.get('closed') is True and writers_done
        except (OSError, ValueError):
            report['unsafe'] += 1
            return
        report['runs'] += 1
        report['total_bytes'] += size
        if report['oldest_run_at'] is None:
            report['oldest_run_at'] = started
        report['runs_last_hour'] += time.time() - started < 3600
        if ended and directory.name != self.current_run:
            self.ended.append((directory.name, size, summaries, cover.get('closed_at') or utc()))

    def visit_legacy(self) -> None:
        legacy = self.root / LEGACY
        if not legacy.is_dir():
            return
        for name in sorted(os.listdir(legacy)):
            if IDENTIFIER.fullmatch(name) and not self.out_of_time():
                try:
                    validate_private(legacy / name, directory=True)
                    self.report['total_bytes'] += _bytes(legacy / name)[0]
                    self.report['legacy_producers'] += 1
                except (OSError, ValueError):
                    self.report['unsafe'] += 1

    def warn(self) -> None:
        report = self.report
        if report['oldest_run_at'] is not None:
            report['oldest_run_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(report['oldest_run_at']))
        for code, hit in (('storage_over_threshold', report['total_bytes'] > report['warn_total_bytes']),
                          ('crash_storm', report['runs_last_hour'] > CRASH_STORM_RUNS),
                          ('unsafe_record_folders', report['unsafe'] > 0)):
            if hit:
                report['warnings'].append(code)

    def retire(self) -> None:
        """Rename the oldest ended runs until the total is back under the threshold."""
        report, runs, chosen, total = self.report, self.root / RUNS, [], self.report['total_bytes']
        for item in self.ended:
            if total <= report['warn_total_bytes']:
                break
            try:
                _check_writers_quiet(runs / item[0])
            except (OSError, ValueError):
                continue  # a writer is back or unknown: leave this run
            chosen.append(item)
            total -= item[1]
        if not chosen:
            return
        _announce_removal(self.root, sum(item[2] for item in chosen), max(item[3] for item in chosen))
        for run_id, size, _, _ in chosen:
            try:
                (runs / run_id).rename(runs / (RETIRED + run_id))
            except OSError:
                continue
            report['retired'] += 1
            report['total_bytes'] -= size


def _announce_removal(root: Path, summaries: int, newest: str) -> None:
    """Move ``retention.json`` to the next generation before records disappear.

    The removed segments are not named one by one, so readers bound the gap by
    ``last_evicted_at``: the newest end time among the removed runs.
    """
    path = root / 'retention.json'
    previous = read_json(path) if path.exists() else {}
    counters = [previous.get(key) if type(previous.get(key)) is int else 0
                for key in ('generation', 'removed_segments_total')]
    atomic_json(path, encoded({'schema_version': 1, 'generation': counters[0] + 1,
                               'removed_segments_total': counters[1] + summaries, 'last_evicted_at': newest}))


def maintain(root: Path, settings: CaptureSettings, *, current_run: str | None = None,
             budget_seconds: float = 30) -> dict | None:
    """One bounded pass; None when another process is already maintaining this root."""
    root = Path(root)
    try:
        lock = FileLock(root / 'maintenance.lock').acquire()
    except BlockingIOError:
        return None
    try:
        return _Pass(root, settings, current_run, budget_seconds).run()
    finally:
        lock.release()


def read_usage(root: Path) -> dict | None:
    """The last pass's report, or None before the first pass."""
    path = Path(root) / USAGE
    return read_json(path) if path.is_file() else None


def schedule(root: Path, settings: CaptureSettings, current_run: str, stop: threading.Event,
             on_report=None) -> threading.Thread:
    """Background passes for a tc run: once after a short delay, then periodically."""
    def loop():
        delay = FIRST_DELAY_SECONDS
        while not stop.wait(delay):
            try:
                report = maintain(root, settings, current_run=current_run)
                if report is not None and on_report is not None:
                    on_report(report)
            except Exception:
                pass  # upkeep never affects the service; the next pass retries
            delay = INTERVAL_SECONDS
    thread = threading.Thread(target=loop, name='execution-record-maintenance', daemon=True)
    thread.start()
    return thread
