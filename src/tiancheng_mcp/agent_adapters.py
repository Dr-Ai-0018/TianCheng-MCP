"""Provider-neutral local agent adapter contracts.

Adapters are server-owned. Callers select only a registered profile and may
provide provider-specific, schema-validated invocation options. They cannot
provide executable paths, pre-built argv, parsers, or arbitrary environment
maps. This keeps native CLI controls behind the same lifecycle boundary.

Each provider lives in its own module (``codex_adapter``, ``claude_adapter``,
``pi_adapter``, ``agy_adapter``); this module holds only what they share.
"""

from __future__ import annotations

from dataclasses import MISSING, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
import re
import shutil
import time
from types import MappingProxyType
from typing import Any, Mapping, Protocol, runtime_checkable

from .agent_profile_rules import DEFAULT_SANDBOXES, check_profile


MAX_AGENT_PROMPT_CHARS = 32_000
MAX_EVENT_SUMMARY_BYTES = 8 * 1024
MAX_EVENT_DATA_BYTES = 16 * 1024
NATIVE_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_SECRET_PATTERNS = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~-]+"), r"\1<redacted>"),
    (
        re.compile(r"(?i)((?:token|key|secret|password)\s*[=:]\s*)[^\s,;]+"),
        r"\1<redacted>",
    ),
    (re.compile(r"(?i)sk-[A-Za-z0-9_-]{8,}"), "<redacted>"),
    (re.compile(r"(?i)github_pat_[A-Za-z0-9_]{8,}"), "<redacted>"),
    (re.compile(r"(?i)gh[pousr]_[A-Za-z0-9]{8,}"), "<redacted>"),
    (re.compile(r"(?i)glpat-[A-Za-z0-9_-]{8,}"), "<redacted>"),
    (re.compile(r"(?i)xox[baprs]-[A-Za-z0-9-]{8,}"), "<redacted>"),
)


def _bounded_text(value: object, maximum: int) -> tuple[str, bool]:
    text = value if isinstance(value, str) else str(value)
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= maximum:
        return text, False
    clipped = encoded[:maximum].decode("utf-8", errors="ignore")
    return clipped, True


def redact_text(value: object, maximum: int = MAX_EVENT_SUMMARY_BYTES) -> tuple[str, bool]:
    text = value if isinstance(value, str) else str(value)
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return _bounded_text(text, maximum)


@dataclass(frozen=True)
class HistoryHome:
    """Where a provider keeps native history: ``<home>/<leaf>``.

    ``home`` is ``$env_name`` when set and non-blank, else ``~/<default_dir>``.
    """

    env_name: str | None
    default_dir: str
    leaf: str


@dataclass(frozen=True)
class DiscoveryContext:
    """What executable discovery may use; never a workspace executable."""

    workspace: Path
    node: list[str] | None = None
    configured_entry: str | None = None


def native_executable(name: str) -> list[str] | None:
    """A native executable on PATH; never a .cmd/.ps1 shim."""
    found = shutil.which(f"{name}.exe") or shutil.which(name)
    if found and Path(found).resolve().suffix.casefold() not in {".cmd", ".ps1"}:
        return [str(Path(found).resolve())]
    return None


@dataclass(frozen=True)
class AdapterCapabilities:
    create: bool = True
    attach: bool = False
    resume: bool = False
    discover: bool = False
    stream: bool = True
    cancel: bool = True
    steer: bool = False
    interaction: bool = False
    manual_approval: bool = False
    fork: bool = False
    review: bool = False
    # Internal launch constraints; the public capability document stays stable.
    single_run_session_error: str | None = None
    entry_change_error: str | None = None

    def as_dict(self) -> dict[str, bool]:
        return {
            "create": self.create,
            "attach": self.attach,
            "resume": self.resume,
            "discover": self.discover,
            "stream": self.stream,
            "cancel": self.cancel,
            "steer": self.steer,
            "interaction": self.interaction,
            "manual_approval": self.manual_approval,
            "fork": self.fork,
            "review": self.review,
        }


@dataclass(frozen=True, init=False)
class AgentProfile:
    name: str
    provider: str
    command: str
    provider_profile: str
    # One provider credential may be bound to this server-owned profile.  The
    # value is resolved privately by the service and only injected into this
    # profile's child process; it is never supplied by an MCP caller.
    credential_env: str | None = None
    # Authentication selection is server-owned. ``existing-login`` reuses
    # only the launcher's safe login-state environment; ``env`` injects the
    # single named credential above.
    auth_mode: str = "existing-login"
    allowed_sandboxes: frozenset[str] = DEFAULT_SANDBOXES
    # Default hard lifetime for one Agent run. MCP callers may request a
    # different per-run value, but the service enforces a server-owned ceiling.
    max_runtime_seconds: int = 3600
    max_output_bytes: int = 512 * 1024

    # Opt-in legacy Windows state screening, not the effective native backend.
    windows_home_preflight: str = "none"
    # Provider-owned settings (each provider's ``profile_rules.option_defaults``
    # keys, e.g. an isolated native home or a host capability). They come only
    # from the server-owned profile file, never from an MCP request, and read
    # as attributes; an absent one reads as its provider's default.
    options: Mapping[str, Any] = field(default_factory=dict)

    def __init__(self, *args: Any, options: Mapping[str, Any] | None = None, **kwargs: Any) -> None:
        names = [item.name for item in fields(self) if item.name != "options"]
        if len(args) > len(names):
            raise TypeError("AgentProfile got too many positional arguments")
        values = dict(zip(names, args))
        provider_options = dict(options or {})
        for key, value in kwargs.items():
            if key in values:
                raise TypeError(f"AgentProfile got multiple values for {key}")
            (values if key in names else provider_options)[key] = value
        for item in fields(self):
            if item.name == "options":
                continue
            if item.name in values:
                value = values[item.name]
            elif item.default is not MISSING:
                value = item.default
            elif item.default_factory is not MISSING:
                value = item.default_factory()
            else:
                raise TypeError(f"AgentProfile is missing {item.name}")
            object.__setattr__(self, item.name, value)
        object.__setattr__(self, "options", MappingProxyType(provider_options))
        self.__post_init__()

    def __post_init__(self) -> None:
        # Provider rules live with each provider; the registry imports this module.
        from .providers import all_profile_rules

        check_profile(self, all_profile_rules())

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name == "options":
            raise AttributeError(name)
        from .providers import all_profile_rules

        for rules in all_profile_rules().values():
            defaults = rules.option_defaults()
            if name in defaults:
                return self.options.get(name, defaults[name])
        raise AttributeError(name)

    def __hash__(self) -> int:
        return hash((self.name, self.provider, self.command, self.provider_profile,
                     tuple(sorted(self.options.items()))))

    def signature_fields(self) -> dict[str, Any]:
        """Every setting as one flat mapping, including frozen legacy defaults.

        Durable profile signatures hash this; it keeps the flat shape the
        profile had before provider settings moved into ``options``.
        """
        from .providers import all_profile_rules

        flat: dict[str, Any] = {}
        for rules in all_profile_rules().values():
            flat.update(rules.signature_defaults())
        flat.update({item.name: getattr(self, item.name) for item in fields(self) if item.name != "options"})
        flat.update(self.options)
        return flat

    def validate_sandbox(self, sandbox: str) -> str:
        if sandbox not in self.allowed_sandboxes:
            raise ValueError(
                f"sandbox must be one of: {', '.join(sorted(self.allowed_sandboxes))}"
            )
        return sandbox


@dataclass(frozen=True)
class NormalizedEvent:
    seq: int
    type: str
    summary: str
    data: dict[str, Any]
    truncated: bool = False
    created_epoch: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "type": self.type,
            "summary": self.summary,
            "data": self.data,
            "truncated": self.truncated,
            "created_at": datetime.fromtimestamp(self.created_epoch, UTC).isoformat(),
        }


def notify_observation(parser, event_type: str, metadata: dict) -> None:
    callback = getattr(parser, 'source_observer', None)
    if callback is not None:
        try:
            callback(event_type, metadata)
        except Exception:
            pass


def observe_parser_event(parser, event: NormalizedEvent, raw: dict) -> None:
    item = raw.get('item') if isinstance(raw.get('item'), dict) else {}
    kind = event.type
    metadata = {'source_seq': event.seq}
    if kind == 'command_completed':
        metadata.update(native_item_id=item.get('id'), exit_code=event.data.get('exit_code'),
                        state=event.data.get('status'))
    elif kind == 'command_started' or (raw.get('type') == 'item.started'
                                       and item.get('type') == 'command_execution'):
        kind = 'command_started'
        metadata['native_item_id'] = item.get('id')
    elif raw.get('type') == 'item.completed' and item.get('type') == 'file_change':
        kind = 'file_changed'
        changes = item.get('changes')
        metadata.update(native_item_id=item.get('id'), count=len(changes) if isinstance(changes, list) else None)
    notify_observation(parser, kind, metadata)


def synthetic_event(
    parser: Any, event_type: str, summary_value: object, data: dict[str, Any] | None = None
) -> NormalizedEvent:
    """A redacted tc-side event at the parser's next sequence number."""
    summary, summary_clipped = redact_text(summary_value)
    safe_data: dict[str, Any] = {}
    data_clipped = False
    for key, value in (data or {}).items():
        safe_value, clipped = redact_text(value, MAX_EVENT_DATA_BYTES)
        safe_data[str(key)] = safe_value
        data_clipped = data_clipped or clipped
    event = NormalizedEvent(parser.next_seq, event_type, summary, safe_data, summary_clipped or data_clipped)
    parser.next_seq += 1
    notify_observation(parser, event.type, {"source_seq": event.seq})
    return event


class RestoredRunParser:
    """Parser state for a run read back from storage; there is no native stream left."""

    def __init__(self) -> None:
        self.next_seq = 0
        self.native_session_id: str | None = None
        self.final_message: str | None = None

    def feed_line(self, line: str) -> NormalizedEvent | None:
        return None

    def synthetic_event(
        self, event_type: str, summary_value: object, data: dict[str, Any] | None = None
    ) -> NormalizedEvent:
        return synthetic_event(self, event_type, summary_value, data)


@runtime_checkable
class AgentEventParser(Protocol):
    next_seq: int
    native_session_id: str | None
    final_message: str | None

    def feed_line(self, line: str) -> NormalizedEvent | None: ...

    def synthetic_event(
        self,
        event_type: str,
        summary_value: object,
        data: dict[str, Any] | None = None,
    ) -> NormalizedEvent: ...


class ApprovalChannel:
    """Base of a parser whose run sends approval requests back to the caller.

    The shared runtime drives it through ``pending``, ``outgoing``,
    ``observation_delivery``, ``done``, ``failure_message``, ``stdin_closed``,
    ``approval_observer``, ``list_pending()``, ``respond()``, ``expire()``,
    ``fail()``, ``observation_delivery_failed()``, ``_observe_approval()`` and
    ``_withdraw_observation()``; the provider owns the wire protocol.
    """


@runtime_checkable
class AgentAdapter(Protocol):
    provider: str
    display_name: str
    short_label: str
    command: str
    capabilities: AdapterCapabilities
    history_home: HistoryHome | None
    # FileHistory or SummaryHistory (agent_catalog_metadata); None without a catalog.
    history_reader: Any
    profile_rules: Any  # agent_profile_rules.ProfileRules
    run_options: Any  # agent_options.AgentOptions
    # True when ordinary run_command also exposes this executable.
    exec_builtin: bool

    def discover_command(self, context: DiscoveryContext) -> list[str] | None: ...

    def profiles(self) -> tuple[AgentProfile, ...]: ...

    def probe(self, executable_prefix: list[str] | None) -> bool: ...

    def new_parser(self) -> AgentEventParser: ...

    def build_command(
        self,
        profile: AgentProfile,
        executable_prefix: list[str],
        *,
        prompt: str,
        cwd: str,
        sandbox: str,
        native_session_id: str | None = None,
        invocation_options: Mapping[str, Any] | None = None,
        action: str = "continue",
    ) -> list[str]: ...
