"""Provider-owned profile rules: the shared profile code asks, never names one.

Each provider declares the extra settings its server-owned profiles carry
(file keys, ``AgentProfile`` attributes, validation, the local admin form).
The base class describes a provider with no extras, which is also what an
unknown provider gets, so the shared checks still run for it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .agent_preflight import validate_windows_home_preflight

DEFAULT_SANDBOXES = frozenset({"read-only", "workspace-write"})
AUTH_MODES = frozenset({"existing-login", "env"})
NO_DEFAULT = object()
"""File-key default meaning: any appearance outside the owning provider is an error."""

Field = Callable[..., str]
Output = Callable[[str], Any]


class ProfileRules:
    sandboxes: frozenset[str] = DEFAULT_SANDBOXES
    auth_modes: frozenset[str] = AUTH_MODES
    auth_error = "Invalid auth mode for agent profile {name}"
    form_auth_default = "existing-login"
    native_profile_label = "原生 profile 名称"
    # Environment variable that carries an explicit runtime home to the child.
    home_env_name: str | None = None
    home_field = "runtime_home"
    home_label = "runtime home"

    def file_fields(self, version: int) -> Mapping[str, object]:
        """Extra profile-file keys this provider owns, with their neutral default."""
        return {}

    def native_profile(self, version: int) -> str:
        """``provider_profile`` policy: ``required``, ``optional`` or ``forbidden``."""
        return "required"

    def option_defaults(self) -> Mapping[str, Any]:
        """``AgentProfile`` attributes this provider owns, with their defaults."""
        return {}

    def signature_defaults(self) -> Mapping[str, Any]:
        """Frozen legacy signature fields. Changing them invalidates saved sessions."""
        return {}

    def parse(self, raw: Mapping[str, Any], name: str, version: int) -> dict[str, Any]:
        """Validate this provider's file keys into its ``AgentProfile`` attributes."""
        return {}

    def check_profile(self, profile: Any) -> None:
        """Provider-specific invariants of a built ``AgentProfile``."""

    def options_of(self, values: Any) -> dict[str, Any]:
        """This provider's attributes from a profile object or a definition mapping."""
        get = values.get if isinstance(values, Mapping) else (
            lambda key, default: getattr(values, key, default))
        return {key: get(key, default) for key, default in self.option_defaults().items()}

    def runtime_home(self, options: Mapping[str, Any]) -> str | None:
        """An explicit, server-owned native home isolating this profile, if any."""
        return None

    def inspect_home(self, home: Path) -> str:
        """Fixed reason code of the Windows home preflight; ``not_verified`` passes."""
        return "not_applicable"

    def launch_details(self, prefix: list[str], environment: Mapping[str, str], *,
                       cwd: Path, profile_home: str | None) -> dict[str, Any]:
        """Extra allowlisted launch metadata (home, launcher identity); never argv."""
        return {}

    def signature_home(self, profile: Any) -> str:
        """The native home whose identity is part of a durable profile signature."""
        return str(Path.home() / ("." + profile.provider))

    # A host shell lets the agent run commands as the host user, outside its
    # file sandbox; only a provider that declares one can grant it.
    host_shell_label = "Agent host shell"
    host_shell_revoked = "Agent host shell permission revoked"

    # Profile settings frozen into a session; later runs must still match.
    session_option_keys: tuple[str, ...] = ()

    def session_options(self, profile: Any) -> dict[str, Any]:
        return {key: getattr(profile, key) for key in self.session_option_keys}

    # True when the agent runs workspace-write shell commands as the host user
    # (no sandbox of its own), so tc's exec policy for the working directory applies.
    writable_host_shell = False

    def host_shell(self, session_options: Mapping[str, Any], sandbox: str = "read-only") -> bool:
        """Whether a session with these frozen settings may run host commands."""
        return self.writable_host_shell and sandbox == "workspace-write"

    def session_summary(self, session_options: Mapping[str, Any], sandbox: str = "read-only") -> dict[str, Any]:
        """Extra non-sensitive session fields for MCP payloads."""
        return {}

    def summary(self, profile: Any) -> dict[str, Any]:
        """Extra non-sensitive fields for the public profile summary."""
        return {}

    def row(self, definition: Mapping[str, Any]) -> dict[str, Any]:
        """This provider's keys when a definition is written back to the file."""
        return {}

    def form(self, profile: dict[str, Any], field: Field, output: Output) -> Any:
        """Ask for this provider's settings; the result is passed to ``credential_names``."""
        profile["provider_profile"] = field(
            self.native_profile_label, profile.get("provider_profile", "local-default"))
        return None

    def credential_names(self, context: Any, profile: Mapping[str, Any]) -> tuple[list[str], str | None]:
        """Variable names (never values) the native config already expects."""
        return [], None

    def native_label(self, row: Mapping[str, Any]) -> str | None:
        return row.get("provider_profile") or None


def profile_file_fields(base: set[str], version: int,
                        rules_by_provider: Mapping[str, ProfileRules]) -> frozenset[str]:
    """Every key a profile entry of this file version may carry."""
    return frozenset(base).union(*(rules.file_fields(version) for rules in rules_by_provider.values()))


def check_foreign_fields(raw: Mapping[str, Any], provider: str, name: str, version: int,
                         rules_by_provider: Mapping[str, ProfileRules]) -> None:
    """Reject another provider's file key unless it holds that key's neutral default."""
    for owner, rules in rules_by_provider.items():
        if owner == provider:
            continue
        for key, default in rules.file_fields(version).items():
            if key in raw and (default is NO_DEFAULT or raw[key] != default):
                raise ValueError(f"{key} requires provider={owner} for agent profile {name}")


def check_profile(profile: Any, rules_by_provider: Mapping[str, ProfileRules]) -> ProfileRules:
    """Shared ``AgentProfile`` invariants plus the owning provider's own."""
    own = rules_by_provider.get(profile.provider) or ProfileRules()
    known = frozenset().union(*(rules.option_defaults() for rules in rules_by_provider.values()))
    unknown = sorted(set(getattr(profile, "options", ())) - known)
    if unknown:
        raise TypeError("Unknown agent profile settings: " + ", ".join(unknown))
    validate_windows_home_preflight(
        profile.windows_home_preflight, runtime_home=own.runtime_home(own.options_of(profile)))
    for owner, rules in rules_by_provider.items():
        if owner == profile.provider:
            continue
        for key, default in rules.option_defaults().items():
            if getattr(profile, key, default) != default:
                raise ValueError(f"{key} requires provider={owner}")
    own.check_profile(profile)
    if not profile.allowed_sandboxes <= own.sandboxes:
        raise ValueError(
            f"{profile.provider} profiles currently support "
            f"{', '.join(sorted(own.sandboxes))} only")
    return own


# Pre-AG5 session payload keys every session carried; remove in 0.22.
_LEGACY_SESSION_FIELDS = {"claude_command_mode": "off", "claude_command_scope": "none"}  # deprecated-alias


def session_fields(rules: ProfileRules, session_options: Mapping[str, Any],
                   sandbox: str = "read-only") -> dict[str, Any]:
    """Host-capability fields of a session payload."""
    return {
        **_LEGACY_SESSION_FIELDS,
        "host_command_scope": "host-user" if rules.host_shell(session_options, sandbox) else "none",
        **rules.session_summary(session_options, sandbox),
    }
