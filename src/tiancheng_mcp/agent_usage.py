"""Token usage of one agent run, in one shape for every provider.

Each CLI counts differently (Codex includes cached tokens in its input count,
Claude, Pi and agy do not; agy's final total spans the whole conversation).
Parsers translate their native reports into :meth:`UsageMeter.record` calls:

- ``input_tokens`` is every input token, cache reads and writes included, so
  ``cache_read_tokens / input_tokens`` is the cache hit rate;
- ``output_tokens`` includes reasoning; ``reasoning_tokens`` is that part;
- a field the CLI did not report is ``None``, never 0.

Reports with the same key replace each other (a step reported twice);
different keys add up.
"""

from __future__ import annotations

import re
from typing import Any

FIELDS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")


def count(value: object) -> int | None:
    """A token count, or None when the value is not a non-negative integer."""
    return value if type(value) is int and 0 <= value < 2**53 else None


def total(*parts: object) -> int | None:
    """Sum of the counts that are present; None when the first (base) count is missing."""
    base = count(parts[0]) if parts else None
    if base is None:
        return None
    return base + sum(c for c in map(count, parts[1:]) if c is not None)


class UsageMeter:
    def __init__(self, source: str) -> None:
        self.source = source
        self.model: str | None = None
        self._reports: dict[object, dict[str, int | None]] = {}

    def record(self, key: object = None, *, model: object = None, **counts: object) -> None:
        unknown = set(counts) - set(FIELDS)
        if unknown:
            raise ValueError(f"unknown usage fields: {sorted(unknown)}")
        report = {name: count(counts.get(name)) for name in FIELDS}
        if report["input_tokens"] is None and report["output_tokens"] is None:
            return
        self._reports[object() if key is None else key] = report
        self.note_model(model)

    def note_model(self, model: object) -> None:
        if isinstance(model, str) and _MODEL.fullmatch(model):
            self.model = model

    def as_dict(self) -> dict[str, Any] | None:
        if not self._reports:
            return None
        reports = list(self._reports.values())
        summed: dict[str, Any] = {}
        for name in FIELDS:
            values = [report[name] for report in reports]
            # Partly reported is not reported: a sum over some steps would mislead.
            summed[name] = None if any(value is None for value in values) else sum(values)
        return {**summed, "model": self.model, "source": self.source, "reports": len(reports)}
