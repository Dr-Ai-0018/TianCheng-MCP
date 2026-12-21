"""Built-in agent providers: the one list the shared core reads.

Agent integration is a built-in official feature, not a plugin. Each provider
owns its own modules (adapter, options, history, ...); the shared core finds
them only through this registry and never names a provider itself. Stage AG
moves identity, history, profile fields and environment into each provider
step by step; identity (id, display name, short label, executable) lives on
each adapter class and is read here, as are each provider's native history
home, executable discovery and profile rules.
"""
from __future__ import annotations

from ..agent_adapters import AgentAdapter, DiscoveryContext, HistoryHome
from ..agent_options import AgentOptions
from ..agent_profile_rules import ProfileRules
from ..agy_adapter import AgyAdapter
from ..claude_adapter import ClaudeCodeAdapter
from ..codex_adapter import CodexAdapter
from ..pi_adapter import PiAdapter

_BUILTIN_ADAPTERS = (CodexAdapter, ClaudeCodeAdapter, PiAdapter, AgyAdapter)
_BY_ID = {factory.provider: factory for factory in _BUILTIN_ADAPTERS}


def builtin_adapters() -> tuple[AgentAdapter, ...]:
    """Fresh adapter instances in registration order."""
    return tuple(factory() for factory in _BUILTIN_ADAPTERS)


def provider_ids() -> tuple[str, ...]:
    """Provider ids in registration order."""
    return tuple(_BY_ID)


def default_profile() -> str:
    """The default profile for session requests that omit one."""
    return CodexAdapter.default_profile_name


def default_profile_names() -> tuple[str, ...]:
    """The existing defaults recognized by routing and the local smoke command."""
    return (default_profile(), ClaudeCodeAdapter.default_profile_name)


def display_name(provider: str) -> str:
    """Full product name, e.g. for catalog listings. KeyError if unknown."""
    return _BY_ID[provider].display_name


def short_label(provider: str) -> str | None:
    """Short label for tables and request titles; None if unknown."""
    factory = _BY_ID.get(provider)
    return factory.short_label if factory else None


def command_name(provider: str) -> str:
    """Executable name looked up on PATH. KeyError if unknown."""
    return _BY_ID[provider].command


def history_home(provider: str) -> HistoryHome | None:
    """Where a provider keeps native history; None if it has no catalog."""
    factory = _BY_ID.get(provider)
    return factory.history_home if factory else None


def history_reader(provider: str) -> object | None:
    """The provider's catalog reader (FileHistory or SummaryHistory), or None."""
    factory = _BY_ID.get(provider)
    return factory.history_reader if factory else None


def catalog_provider_ids() -> tuple[str, ...]:
    """Providers whose native history the catalog can read, in order."""
    return tuple(pid for pid, factory in _BY_ID.items() if factory.history_home is not None)


def discover_commands(context: DiscoveryContext, *, exec_builtin: bool) -> dict[str, list[str]]:
    """Executable prefixes keyed by command name.

    ``exec_builtin=True`` returns providers that ordinary run_command also
    exposes; ``False`` returns the agent-only ones. Discovery errors propagate.
    """
    found: dict[str, list[str]] = {}
    for adapter in builtin_adapters():
        if adapter.exec_builtin is exec_builtin:
            prefix = adapter.discover_command(context)
            if prefix:
                found[adapter.command] = prefix
    return found


def exec_builtin_commands() -> frozenset[str]:
    """Agent CLI names that ordinary run_command also allows (tc's own policy)."""
    return frozenset(factory.command for factory in _BUILTIN_ADAPTERS if factory.exec_builtin)


def all_profile_rules() -> dict[str, ProfileRules]:
    """Each provider's profile rules keyed by provider id, in order."""
    return {pid: factory.profile_rules for pid, factory in _BY_ID.items()}


def profile_rules(provider: object) -> ProfileRules:
    """The provider's profile rules; an unknown provider has no extras."""
    factory = _BY_ID.get(provider) if isinstance(provider, str) else None
    return factory.profile_rules if factory else ProfileRules()


def profile_rules_for_command(command: object) -> ProfileRules:
    """Profile rules of the provider launched by this executable name."""
    for factory in _BUILTIN_ADAPTERS:
        if factory.command == command:
            return factory.profile_rules
    return ProfileRules()


def entry_pinned_commands() -> frozenset[str]:
    """Executables whose entry file is pinned at startup and rechecked each run."""
    return frozenset(factory.command for factory in _BUILTIN_ADAPTERS
                     if factory.capabilities.entry_change_error is not None)


def home_environment_names() -> tuple[str, ...]:
    """Variables that point a provider at its native home, passed through like HOME."""
    return tuple(name for factory in _BUILTIN_ADAPTERS
                 if (name := factory.profile_rules.home_env_name) is not None)


def run_options(provider: object) -> AgentOptions:
    """Run options of a provider; an unknown one accepts none."""
    factory = _BY_ID.get(provider) if isinstance(provider, str) else None
    return factory.run_options if factory else AgentOptions()


def run_actions() -> frozenset[str]:
    """Every run action some provider supports."""
    return frozenset().union(*(factory.run_options.actions for factory in _BUILTIN_ADAPTERS))


def options_input_type() -> object:
    """MCP schema type of run options: the union of the providers' declared types."""
    from typing import Union

    types = tuple(dict.fromkeys(
        factory.run_options.input_type for factory in _BUILTIN_ADAPTERS
        if factory.run_options.input_type is not None))
    return Union[types] if len(types) > 1 else types[0]
