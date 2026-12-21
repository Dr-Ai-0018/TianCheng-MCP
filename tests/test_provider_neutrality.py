"""Provider-neutrality guard for the shared core (stage AG).

Agent integration is built in, but the shared core must not name a provider:
each provider's differences live in its own modules and reach the core through
``tiancheng_mcp.providers``. Shared modules that still name one are listed below
with the number of lines that do. A count may only shrink, and when it shrinks
the number here must be lowered too. When it reaches zero, remove the entry.
Stage AG is done when this table is empty.

A line counts when its code (comments and docstrings ignored) has an
identifier containing codex/claude/agy, a Pi routing field, a string that is
exactly a provider id or starts with that id followed by a hyphen, or an
identifier-like string key such as "codex_options".

Lines that must keep a provider name by design carry a ``# deprecated-alias``
comment. They are not counted above; ALIAS_LINES registers them per file with
the reason and when they go, and must match exactly.
"""
from __future__ import annotations

import io
from pathlib import Path
import re
import tokenize

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "tiancheng_mcp"

# Paths relative to tiancheng_mcp/ that a provider owns.
PROVIDER_OWNED = {
    "agy_adapter.py", "agy_catalog.py", "agy_commands.py", "agy_profile.py", "claude_adapter.py", "claude_approvals.py", "claude_catalog.py", "claude_commands.py", "claude_options.py", "pi_commands.py",
    "claude_profile.py", "codex_adapter.py", "codex_approvals.py", "codex_catalog.py", "codex_home_check.py", "codex_native_env.py",
    "codex_options.py", "codex_profile.py",
    "pi_adapter.py", "pi_profile.py",
}
PROVIDER_OWNED_DIRS = {"providers"}

_PROVIDER_IDS = {"codex", "claude-code", "claude", "agy", "pi"}
_PROVIDER_PREFIXES = tuple(f"{provider}-" for provider in _PROVIDER_IDS)
_NAME = re.compile(r"codex|claude|agy|^pi_(provider|model)$", re.IGNORECASE)
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# path relative to tiancheng_mcp/ -> lines naming a provider
NAMED_LINES: dict[str, int] = {}

ALIAS_MARK = "deprecated-alias"
# path -> (marked lines, reason and removal)
ALIAS_LINES = {
    "agent_profile_rules.py": (1, "pre-AG5 session payload keys claude_command_mode/claude_command_scope; remove in 0.22"),
    "agent_run_refresh.py": (2, "pre-AG5 output keys codex_options/codex_action; remove in 0.22"),
    "agent_run_start.py": (2, "pre-AG5 output keys codex_options/codex_action; remove in 0.22"),
    "agent_sessions.py": (1, "pre-AG5 output key codex_defaults; remove in 0.22"),
    "durable_runtime.py": (1, "reads pre-AG5c session records (codex_defaults); remove once those records have expired"),
    "service.py": (1, "pre-AG5 reload_access_policy key revoked_claude_runs; remove in 0.22"),
    "tools_agents.py": (8, "pre-AG5 MCP parameters codex_defaults/codex_options/codex_action; remove in 0.22"),
}


def _owned(relative: Path) -> bool:
    return relative.as_posix() in PROVIDER_OWNED or relative.parts[0] in PROVIDER_OWNED_DIRS


def _string_value(token: str) -> str | None:
    match = re.fullmatch(r"[rbuRBU]{0,2}(['\"])(.*)\1", token, re.DOTALL)
    return match.group(2) if match else None


def _named_lines(text: str, *, aliases: bool = False) -> int:
    lines: set[int] = set()
    marked: set[int] = set()
    previous = tokenize.NEWLINE
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type == tokenize.COMMENT and ALIAS_MARK in token.string:
            marked.add(token.start[0])
        if token.type == tokenize.NAME and _NAME.search(token.string):
            lines.add(token.start[0])
        elif token.type == tokenize.STRING and previous not in {tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT}:
            value = _string_value(token.string)
            if value and (value in _PROVIDER_IDS or value.startswith(_PROVIDER_PREFIXES)
                          or (_KEY.fullmatch(value) and _NAME.search(value))):
                lines.add(token.start[0])
        if token.type not in {tokenize.NL, tokenize.COMMENT}:
            previous = token.type
    return len(lines & marked) if aliases else len(lines - marked)


def _measure() -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE)
        if "__pycache__" in relative.parts or _owned(relative):
            continue
        count = _named_lines(path.read_text(encoding="utf-8"))
        if count:
            counts[relative.as_posix()] = count
    return counts


def test_shared_core_does_not_name_new_providers() -> None:
    measured = _measure()
    problems = []
    for name, count in sorted(measured.items()):
        allowed = NAMED_LINES.get(name)
        if allowed is None:
            problems.append(f"{name} names a provider on {count} lines; move that into the provider's module")
        elif count > allowed:
            problems.append(f"{name} grew to {count} provider-named lines (listed at {allowed}); it may only shrink")
        elif count < allowed:
            problems.append(f"{name} shrank to {count} provider-named lines; lower its listed count from {allowed}")
    for name in sorted(set(NAMED_LINES) - set(measured)):
        problems.append(f"{name} no longer names a provider; remove it from the list")
    assert problems == [], "\n".join(problems)


def test_counter_ignores_comments_and_docstrings() -> None:
    text = '"""Codex docs."""\n# codex comment\nx = "codex"\ncodex_home = 1\ny = "pipe"\n'
    assert _named_lines(text) == 2


def test_counter_counts_provider_id_prefixes() -> None:
    assert _named_lines('profile = "codex-default"\nother = "pi-custom"\ntext = "piping-test"\n') == 2


def test_provider_owned_paths_match_from_package_root() -> None:
    assert _owned(Path("codex_adapter.py"))
    assert _owned(Path("providers/registry.py"))
    assert not _owned(Path("shared/codex_adapter.py"))
    assert not _owned(Path("shared/providers/registry.py"))


def test_alias_lines_are_registered() -> None:
    measured = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE)
        if "__pycache__" in relative.parts or _owned(relative):
            continue
        count = _named_lines(path.read_text(encoding="utf-8"), aliases=True)
        if count:
            measured[relative.as_posix()] = count
    assert measured == {name: count for name, (count, _reason) in ALIAS_LINES.items()}


def test_alias_marker_only_hides_its_own_line() -> None:
    text = "codex_options = 1  # deprecated-alias\ncodex_action = 2\n"
    assert _named_lines(text) == 1
    assert _named_lines(text, aliases=True) == 1
