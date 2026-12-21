"""The model a Codex turn actually ran on, from Codex's own session file.

``codex exec --json`` names no model, but Codex writes a ``turn_context`` row
(with ``model`` and ``effort``) at the start of every turn into
``<CODEX_HOME>/sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl``. The last
such row when a turn completes is that turn's. Nothing else is read.
"""

from __future__ import annotations

import json
from pathlib import Path

from .agent_adapters import NATIVE_SESSION_ID

# The row type sits right after the timestamp; never parse other (possibly huge) rows.
_MARKER = b'"type":"turn_context"'
_HEAD = 256


def rollout_file(home: Path, native_id: str) -> Path | None:
    if not NATIVE_SESSION_ID.fullmatch(native_id):
        return None
    found = list((home / "sessions").glob(f"*/*/*/rollout-*-{native_id}.jsonl"))
    return found[0] if len(found) == 1 else None


def last_turn_model(home: Path | None, native_id: str | None) -> str | None:
    if home is None or not native_id:
        return None
    try:
        path = rollout_file(home, native_id)
        if path is None:
            return None
        model = None
        with path.open("rb") as handle:
            for line in handle:
                if _MARKER not in line[:_HEAD]:
                    continue
                try:
                    payload = json.loads(line).get("payload")
                except (ValueError, AttributeError):
                    continue
                if isinstance(payload, dict) and isinstance(payload.get("model"), str):
                    model = payload["model"]
        return model
    except OSError:
        return None
