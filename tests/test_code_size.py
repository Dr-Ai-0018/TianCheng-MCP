"""Size guard for the source tree.

New code must stay under the caps.  Code already over a cap is listed below
with its current size.  It may only shrink, and when it shrinks the number
here must be lowered too, so it can't grow back.  Once it is under the cap,
remove its entry.
"""
from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
SUFFIXES = {".py", ".mjs", ".js", ".css", ".html"}

FILE_CAP = 800
CLASS_CAP = 500
FUNCTION_CAP = 100

# path relative to src/ -> lines
FILES_OVER = {
    "tiancheng_mcp/service.py": 4173,
    "tiancheng_mcp/tunnel_supervisor.py": 802,
}

# "path::Qualified.name" -> lines
CLASSES_OVER = {
    "tiancheng_mcp/agent_catalog.py::AgentCatalog": 615,
    "tiancheng_mcp/control_api/read_model.py::ReadModel": 613,
    "tiancheng_mcp/execution_query.py::ExecutionQuery": 547,
    "tiancheng_mcp/service.py::TianChengService": 3982,
}

FUNCTIONS_OVER = {
    "tiancheng_mcp/agent_catalog.py::AgentCatalog._refresh_locked": 292,
    "tiancheng_mcp/agent_catalog.py::AgentCatalog.list_records": 111,
    "tiancheng_mcp/agents.py::AgentProfileRegistry.__init__": 116,
    "tiancheng_mcp/control_api/schemas.py::check_invariants": 136,
    "tiancheng_mcp/control_api/server.py::_handler": 221,
    "tiancheng_mcp/service.py::TianChengService.__init__": 180,
    "tiancheng_mcp/service.py::TianChengService._search_text_rg": 142,
}


def _sources() -> list[Path]:
    return sorted(
        path for path in SRC.rglob("*")
        if path.is_file() and path.suffix in SUFFIXES and "__pycache__" not in path.parts
    )


def _measure() -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    files: dict[str, int] = {}
    classes: dict[str, int] = {}
    functions: dict[str, int] = {}
    for path in _sources():
        name = path.relative_to(SRC).as_posix()
        text = path.read_text(encoding="utf-8")
        files[name] = len(text.splitlines())
        if path.suffix != ".py":
            continue

        def walk(node: ast.AST, prefix: str) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.ClassDef):
                    classes[f"{name}::{prefix}{child.name}"] = child.end_lineno - child.lineno + 1
                    walk(child, f"{prefix}{child.name}.")
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    functions[f"{name}::{prefix}{child.name}"] = child.end_lineno - child.lineno + 1

        walk(ast.parse(text), "")
    return files, classes, functions


def _problems(kind: str, measured: dict[str, int], cap: int, listed: dict[str, int]) -> list[str]:
    problems = []
    for key, size in sorted(measured.items()):
        allowed = listed.get(key)
        if allowed is None:
            if size > cap:
                problems.append(f"{kind} {key} has {size} lines, over the {cap}-line cap; split it")
        elif size > allowed:
            problems.append(f"{kind} {key} grew to {size} lines (listed at {allowed}); it may only shrink")
        elif size <= cap:
            problems.append(f"{kind} {key} is now {size} lines, under the cap; remove it from the list")
        elif size < allowed:
            problems.append(f"{kind} {key} shrank to {size} lines; lower its listed size from {allowed}")
    for key in sorted(set(listed) - set(measured)):
        problems.append(f"{kind} {key} no longer exists; remove it from the list")
    return problems


def test_source_stays_within_size_caps() -> None:
    files, classes, functions = _measure()
    problems = (
        _problems("file", files, FILE_CAP, FILES_OVER)
        + _problems("class", classes, CLASS_CAP, CLASSES_OVER)
        + _problems("function", functions, FUNCTION_CAP, FUNCTIONS_OVER)
    )
    assert problems == [], "\n".join(problems)
