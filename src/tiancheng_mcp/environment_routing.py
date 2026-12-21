"""Host-owned variable sources and independent MCP/Agent destinations.

Values stay in memory: neither command arguments nor diagnostics contain them.
Unlisted variables retain the launcher's existing inheritance behavior.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re

from .execution_environment import (
    WINDOWS_INSTALLATION_NAMES, normalize_name, user_environment_names, validate_names,
)

SOURCES = ("process", "dotenv", "windows_user")
_PROFILE = re.compile(r"[a-z][a-z0-9-]{0,63}")
_FIXED_RESERVED = ("TIANCHENG_WORKSPACE", "TIANCHENG_PYTHON", "TIANCHENG_RUN_ID")


def _reserved() -> set[str]:
    return {n.upper() for n in (*user_environment_names(), *WINDOWS_INSTALLATION_NAMES,
                                *_FIXED_RESERVED)}


def source_names(value: object) -> tuple[str, ...]:
    if (not isinstance(value, (list, tuple)) or not value or len(value) > len(SOURCES)
            or any(not isinstance(n, str) or n not in SOURCES for n in value)
            or len(set(value)) != len(value)):
        raise ValueError("Sources must be an ordered, nonempty selection of process, dotenv, windows_user")
    return tuple(value)


@dataclass(frozen=True)
class VariableRoute:
    name: str
    sources: tuple[str, ...]
    mcp: bool
    agent_profiles: tuple[str, ...]

    def document(self) -> dict:
        return {"name": self.name, "sources": list(self.sources),
                "targets": {"mcp": self.mcp, "agent_profiles": list(self.agent_profiles)}}


@dataclass(frozen=True)
class RoutingPolicy:
    credential_sources: tuple[str, ...] = SOURCES
    rules: tuple[VariableRoute, ...] = ()

    @classmethod
    def parse(cls, value: object = None) -> RoutingPolicy:
        if value is None:
            value = {}
        if not isinstance(value, dict) or set(value) - {"credential_sources", "rules"}:
            raise ValueError("environmentRouting accepts only credential_sources and rules")
        sources = source_names(value.get("credential_sources", list(SOURCES)))
        rows = value.get("rules", [])
        if not isinstance(rows, list) or len(rows) > 32:
            raise ValueError("Environment routing accepts at most 32 rules")
        rules = []
        seen = set()
        reserved = _reserved()
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"name", "sources", "targets"}:
                raise ValueError("A variable route requires name, sources and targets")
            name = validate_names([row["name"]])[0]
            if name.upper() in reserved:
                raise PermissionError("Location and launcher-owned variables cannot be routed")
            if normalize_name(name) in seen:
                raise ValueError("Duplicate variable route")
            seen.add(normalize_name(name))
            targets = row["targets"]
            if (not isinstance(targets, dict) or set(targets) != {"mcp", "agent_profiles"}
                    or not isinstance(targets["mcp"], bool)):
                raise ValueError("Route targets require mcp boolean and agent_profiles array")
            profiles = targets["agent_profiles"]
            if (not isinstance(profiles, list) or len(profiles) > 64
                    or any(not isinstance(p, str) or _PROFILE.fullmatch(p) is None for p in profiles)
                    or len(set(profiles)) != len(profiles)):
                raise ValueError("Agent targets must be distinct profile names; wildcards are not supported")
            rules.append(VariableRoute(name, source_names(row["sources"]), targets["mcp"], tuple(profiles)))
        return cls(sources, tuple(rules))

    def document(self) -> dict:
        return {"credential_sources": list(self.credential_sources),
                "rules": [rule.document() for rule in self.rules]}

    @property
    def revision(self) -> str:
        return hashlib.sha256(json.dumps(self.document(), sort_keys=True).encode()).hexdigest()


def windows_user_value(name: str) -> str | None:
    """Query exactly one declared name; never enumerate the user's secrets."""
    if os.name != "nt":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, kind = winreg.QueryValueEx(key, name)
    except (FileNotFoundError, ImportError):
        return None
    if kind not in {winreg.REG_SZ, winreg.REG_EXPAND_SZ} or not isinstance(value, str):
        return None
    return value if value and "\x00" not in value else None


def read_dotenv(path: Path | None, names: tuple[str, ...]) -> dict[str, str]:
    """Read selected names only; invalid unselected entries do not become env."""
    if path is None or not names or not path.exists():
        return {}
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("Environment file must be a bounded regular file")
    selected = {normalize_name(n): n for n in names}
    result = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        match = re.fullmatch(r"\s*([A-Za-z_][A-Za-z0-9_()]*)\s*=\s*(.*?)\s*", line)
        if not match or normalize_name(match[1]) not in selected:
            continue
        name = selected[normalize_name(match[1])]
        if name in result:
            raise ValueError("Duplicate selected variable in environment file")
        value = match[2]
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if "\x00" in value:
            raise ValueError("Environment value cannot contain NUL")
        result[name] = value
    return result


@dataclass(repr=False)
class RoutingRuntime:
    policy: RoutingPolicy
    env_file: Path | None = None
    process: Mapping[str, str] | None = field(default=None, repr=False)
    user_lookup: Callable[[str], str | None] = field(default=windows_user_value, repr=False)
    _values: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _status: dict[str, dict] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        parent = os.environ if self.process is None else self.process
        # Retain only declared names, never the complete parent environment.
        self.process = {normalize_name(r.name): parent[n]
                        for r in self.policy.rules
                        if (r.mcp or r.agent_profiles) and "process" in r.sources for n in parent
                        if normalize_name(n) == normalize_name(r.name)}
        for rule in self.policy.rules:
            if not rule.mcp and not rule.agent_profiles:
                self._status[rule.name] = {"status": "disabled", "source": None}
                continue
            value, source = self.resolve(rule.name, rule.sources)
            if value is not None:
                self._values[rule.name] = value
            self._status[rule.name] = {"status": "available" if value is not None else "missing",
                                       "source": source}

    def resolve(self, name: str, sources: tuple[str, ...], *,
                dotenv: Mapping[str, str] | None = None) -> tuple[str | None, str | None]:
        process = self.process if any(normalize_name(r.name) == normalize_name(name)
                                     for r in self.policy.rules) else os.environ
        for source in sources:
            if source == "process":
                value = next((v for n, v in process.items() if normalize_name(n) == normalize_name(name)), None)
            elif source == "dotenv":
                selected = read_dotenv(self.env_file, (name,)) if dotenv is None else dotenv
                value = next((v for n, v in selected.items()
                              if normalize_name(n) == normalize_name(name)), None)
            else:
                value = self.user_lookup(name)
            if value is not None:
                return value, source
        return None, None

    def apply_mcp(self, target: MutableMapping[str, str] | None = None) -> None:
        target = os.environ if target is None else target
        for rule in self.policy.rules:
            self._remove(target, rule.name)
            if rule.mcp and rule.name in self._values:
                target[rule.name] = self._values[rule.name]

    def apply_agent(self, target: MutableMapping[str, str], profile: str) -> None:
        for rule in self.policy.rules:
            self._remove(target, rule.name)
            if profile in rule.agent_profiles and rule.name in self._values:
                target[rule.name] = self._values[rule.name]

    def has_rule(self, name: str) -> bool:
        return any(normalize_name(r.name) == normalize_name(name) for r in self.policy.rules)

    def unknown_profiles(self, declared: set[str]) -> list[str]:
        return sorted({p for r in self.policy.rules for p in r.agent_profiles} - declared)

    @staticmethod
    def _remove(target: MutableMapping[str, str], name: str) -> None:
        for existing in list(target):
            if normalize_name(existing) == normalize_name(name):
                del target[existing]

    @property
    def secret_values(self) -> tuple[str, ...]:
        return tuple(v for v in self._values.values() if v)

    def summary(self, *, include_rules: bool = True) -> dict:
        result = {"policy_revision": self.policy.revision,
                "credential_sources": list(self.policy.credential_sources),
                "rule_count": len(self.policy.rules)}
        if include_rules:
            result["rules"] = [{**r.document(), **self._status[r.name]} for r in self.policy.rules]
        return result
