"""Find producer folders in a records root, whatever the layout (runs/<run>/<id> or legacy producers/<id>)."""
from __future__ import annotations

from pathlib import Path

from tiancheng_mcp.execution_layout import producers


def producer_dir(root: Path, producer_id: str) -> Path:
    return producers(root)[0][producer_id][0]


def producer_dirs(root: Path) -> list[Path]:
    return sorted((path for path, _ in producers(root)[0].values()), key=lambda path: path.name)
