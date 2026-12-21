"""Where execution records live: one folder per run, one per writing process.

    <root>/runs/<run_id>/run.json             the run's cover, written by its owner only
    <root>/runs/<run_id>/owner.lock           held while the run's owner is alive
    <root>/runs/<run_id>/<producer_id>/       one writing process (an "attempt")
    <root>/producers/<producer_id>/           legacy flat layout, read only
    <root>/runs/.retired-<run_id>/            ended run awaiting deletion (execution_maintenance)

Both identifiers are 32 lowercase hex characters. New ones start with the
creation time in milliseconds, so a directory listing sorts by time. A writer
only ever creates or touches its own run (or the run it was told to join) and
its own producer folder; nothing here reads other runs.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import time

RUNS = 'runs'
LEGACY = 'producers'
RETIRED = '.retired-'
RUN_ENV = 'TIANCHENG_RUN_ID'
RUN_KINDS = ('supervisor', 'mcp', 'local_admin')
IDENTIFIER = re.compile(r'[a-f0-9]{32}\Z')
# Listing bounds keep one reader call indivisible and cheap.
MAX_RUNS = 65536
MAX_ATTEMPTS = 1024


def new_id() -> str:
    """Time-ordered identifier: 12 hex digits of epoch milliseconds, then 20 random."""
    return f'{int(time.time() * 1000) & (2**48 - 1):012x}{secrets.token_hex(10)}'


def run_from_environment(environ=os.environ) -> str | None:
    value = environ.get(RUN_ENV)
    return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else None


def run_directory(root: Path, run_id: str) -> Path:
    if not IDENTIFIER.fullmatch(run_id):
        raise ValueError('Invalid run identifier')
    return root / RUNS / run_id


def _names(directory: Path, limit: int) -> tuple[list[str], int, bool]:
    names, unexpected, truncated = [], 0, False
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= limit:
                truncated = True
                break
            if IDENTIFIER.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                names.append(entry.name)
            elif (entry.name not in ('run.json', 'owner.lock') and not entry.name.endswith('.tmp')
                  and not entry.name.startswith(RETIRED)):
                unexpected += 1
    return names, unexpected, truncated


def producers(root: Path) -> tuple[dict[str, tuple[Path, str | None]], int, bool]:
    """``{producer_id: (directory, run_id or None for legacy)}``, unexpected count, truncated.

    Only directory listings: no manifests, locks or ACL queries. Callers
    validate each directory before they read it.
    """
    found: dict[str, tuple[Path, str | None]] = {}
    unexpected, truncated = 0, False
    legacy = root / LEGACY
    if legacy.is_dir():
        names, extra, cut = _names(legacy, 2048)
        unexpected += extra; truncated |= cut
        for name in names:
            found[name] = (legacy / name, None)
    runs = root / RUNS
    if runs.is_dir():
        run_names, extra, cut = _names(runs, MAX_RUNS)
        unexpected += extra; truncated |= cut
        for run in run_names:
            names, extra, cut = _names(runs / run, MAX_ATTEMPTS)
            unexpected += extra; truncated |= cut
            for name in names:
                found.setdefault(name, (runs / run / name, run))
    return found, unexpected, truncated
