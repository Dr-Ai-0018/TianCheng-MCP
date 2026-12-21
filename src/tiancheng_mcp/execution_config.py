"""Local capture policy. No caller-controlled paths or unlimited budgets."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import os
from pathlib import Path

# Per-day retention ended with the run layout: records are kept, and the maintenance pass
# warns and optionally cleans whole runs. Configs written before may still carry these keys.
RETIRED = frozenset({'summaryRetentionDays', 'detailRetentionDays'})


@dataclass(frozen=True)
class CaptureSettings:
    mode: str = 'summary'
    storage_root: str | None = None
    summary_max_mib: int = 256
    detail_max_mib: int = 128
    detail_window_minutes: int = 30
    # Store-wide upkeep (execution_maintenance): warn above this total; clean-up is opt-in.
    warn_total_mib: int = 1024
    auto_cleanup: bool = False

    @classmethod
    def parse(cls, document: object = None) -> 'CaptureSettings':
        names = {'mode': 'mode', 'storageRoot': 'storage_root', 'summaryMaxMiB': 'summary_max_mib',
                 'detailMaxMiB': 'detail_max_mib',
                 'detailWindowMinutes': 'detail_window_minutes', 'warnTotalMiB': 'warn_total_mib',
                 'autoCleanup': 'auto_cleanup'}
        if document is None:
            document = {}
        if not isinstance(document, dict) or set(document) - names.keys() - RETIRED:
            raise ValueError('Invalid observability fields')
        settings = cls(**{names[k]: v for k, v in document.items() if k in names})
        if settings.mode not in ('off', 'summary', 'detail'):
            raise ValueError('Capture mode must be off/summary/detail')
        for name, low, high in (('summary_max_mib', 16, 2048), ('detail_max_mib', 16, 1024),
                                ('detail_window_minutes', 1, 480), ('warn_total_mib', 64, 1024 * 1024)):
            value = getattr(settings, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError('Capture budget is outside its supported range')
        if type(settings.auto_cleanup) is not bool:
            raise ValueError('autoCleanup must be true or false')
        if settings.storage_root is not None:
            if (not isinstance(settings.storage_root, str) or not settings.storage_root
                    or not Path(settings.storage_root).is_absolute() or '\0' in settings.storage_root):
                raise ValueError('Capture storageRoot must be an absolute local path')
        return settings

    def document(self) -> dict:
        names = ('mode', 'storageRoot', 'summaryMaxMiB', 'detailMaxMiB', 'detailWindowMinutes', 'warnTotalMiB',
                 'autoCleanup')
        return {k: v for k, v in zip(names, asdict(self).values()) if v is not None}

    def root(self, project_root: Path) -> Path:
        if self.storage_root is not None:
            return Path(self.storage_root)
        if os.name == 'nt':
            return project_root / 'state' / 'execution-records'
        home = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
        if not home.is_absolute():
            raise ValueError('State home must be absolute')
        return home / 'tiancheng-mcp' / 'execution-records'
