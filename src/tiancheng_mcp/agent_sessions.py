"""Agent session lifecycle and cache."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re
import threading
import time
from typing import Any

from .agents import AgentRunState, AgentSessionState, MAX_AGENT_SESSIONS, new_session_id
from .agent_runtime_support import AgentSessionCache
from .process_manager import iso_timestamp
from .agent_profile_rules import session_fields
from .providers import default_profile, profile_rules, run_options
from .security import WorkspaceSecurityError

@dataclass(frozen=True)
class AgentSessionsDependencies:
    agent_working_directory: Callable[..., Any]
    authorize_agent_runtime_home: Callable[..., Any]
    authorize_agent_cwd: Callable[..., Any]
    authorize_host_shell_session: Callable[..., Any]
    load_runtime_session: Callable[..., Any]
    prepare_agent_options: Callable[..., Any]
    refresh_agent_run: Callable[..., Any]
    require_agent_catalog: Callable[..., Any]
    save_runtime_session: Callable[..., Any]
    session_proxy_enabled: Callable[..., Any]
    profiles: Callable[..., Any]
    source_policy: Callable[..., Any]
    processes: Any
    store: Callable[..., Any]


class AgentSessions:
    def __init__(self, dependencies: AgentSessionsDependencies, cache: AgentSessionCache):
        self.dependencies = dependencies
        self.cache = cache
        # Serializes attach lookups so one native conversation binds once.
        self.bind_lock = threading.Lock()

    def agent_session_create(
        self,
        profile: str = default_profile(),
        cwd: str = ".",
        sandbox: str = "workspace-write",
        options: Mapping[str, Any] | None = None,
        use_proxy: bool = False,
    ) -> dict[str, Any]:
        selected = self.dependencies.profiles().get(profile)
        self.dependencies.profiles().require_capability(selected, "create")
        selected.validate_sandbox(sandbox)
        stored_cwd, policy_root = self.dependencies.authorize_agent_cwd(cwd, sandbox)
        self.dependencies.authorize_agent_runtime_home(selected)
        rules = profile_rules(selected.provider)
        normalized_defaults = run_options(selected.provider).normalize(options)
        if any(key.startswith("review_") for key in normalized_defaults):
            raise ValueError("review options are per-run and cannot be session defaults")
        session = AgentSessionState(
            session_id=new_session_id(),
            profile=selected.name,
            cwd=stored_cwd,
            sandbox=sandbox,
            proxy_enabled=self.dependencies.session_proxy_enabled(use_proxy),
            provider=selected.provider,
            runtime_home_isolated=rules.runtime_home(rules.options_of(selected)) is not None,
            profile_options=rules.session_options(selected),
            policy_root=policy_root,
            default_options=normalized_defaults,
        )
        self.dependencies.prepare_agent_options(session, session.default_options)
        self.dependencies.authorize_host_shell_session(session, selected)
        with self.cache.lock:
            self.evict_agent_session_cache_locked()
            if len(self.cache.sessions) >= MAX_AGENT_SESSIONS:
                raise RuntimeError(
                    f"At most {MAX_AGENT_SESSIONS} agent sessions may exist per MCP process"
                )
            self.dependencies.save_runtime_session(session)
            self.cache.sessions[session.session_id] = session
        return self.agent_session_payload(session)

    def agent_session_attach(
        self,
        conversation_ref: str,
        profile: str = default_profile(),
        sandbox: str = "workspace-write",
        options: Mapping[str, Any] | None = None,
        use_proxy: bool = False,
    ) -> dict[str, Any]:
        catalog = self.dependencies.require_agent_catalog()
        selected = self.dependencies.profiles().get(profile)
        self.dependencies.profiles().require_capability(selected, "attach")
        selected.validate_sandbox(sandbox)
        self.dependencies.authorize_agent_runtime_home(selected)
        rules = profile_rules(selected.provider)
        normalized_defaults = run_options(selected.provider).normalize(options)
        if any(key.startswith("review_") for key in normalized_defaults):
            raise ValueError("review options are per-run and cannot be session defaults")
        record = catalog.authorize_attachment(
            self.dependencies.source_policy(), conversation_ref
        )
        if record["provider"] != selected.provider:
            raise ValueError(
                "Agent conversation provider does not match the selected profile"
            )
        # Resume where the conversation actually ran: inside the workspace, or
        # inside a directory the access policy now covers.  Anything else stays
        # visible as metadata but cannot be attached.
        raw_cwd = record.get("cwd_absolute")
        if isinstance(raw_cwd, str) and raw_cwd:
            request_cwd = raw_cwd
        elif isinstance(record.get("cwd"), str):
            request_cwd = str(record["cwd"])
        else:
            raise PermissionError(
                "Agent conversation working directory is unavailable"
            )
        try:
            stored_cwd, policy_root = self.dependencies.authorize_agent_cwd(request_cwd, sandbox)
        except (PermissionError, WorkspaceSecurityError, FileNotFoundError) as exc:
            raise PermissionError(
                "Agent conversation working directory is not covered by the "
                "workspace or any enabled access-policy rule"
            ) from exc
        with self.bind_lock:
            existing = self.bound_session(selected.provider, str(record["native_session_id"]))
            if existing is not None:
                reused = self.reuse_bound_session(
                    existing, selected.name, sandbox,
                    normalized_defaults if options is not None else None, use_proxy,
                )
                changed = (existing.conversation_ref == record["conversation_ref"]
                           and existing.conversation_mark not in (None, record.get("file_mark")))
                if self.adopt_conversation(existing, record, stored_cwd, policy_root):
                    reused = {**self.agent_session_payload(existing), "reused": True}
                return {**reused, **({"conversation_changed_outside": True} if changed else {})}
            return self.create_attached_session(selected, rules, record, stored_cwd, policy_root, sandbox, normalized_defaults, use_proxy)

    def create_attached_session(self, selected, rules, record, stored_cwd, policy_root, sandbox, normalized_defaults, use_proxy):
        session = AgentSessionState(
            session_id=new_session_id(),
            profile=selected.name,
            cwd=stored_cwd,
            policy_root=policy_root,
            sandbox=sandbox,
            proxy_enabled=self.dependencies.session_proxy_enabled(use_proxy),
            provider=selected.provider,
            runtime_home_isolated=rules.runtime_home(rules.options_of(selected)) is not None,
            profile_options=rules.session_options(selected),
            native_session_id=str(record["native_session_id"]),
            conversation_ref=str(record["conversation_ref"]),
            source_id=str(record["source_id"]),
            default_options=normalized_defaults,
            conversation_mark=record.get("file_mark"),
        )
        self.dependencies.prepare_agent_options(session, session.default_options)
        self.dependencies.authorize_host_shell_session(session, selected)
        with self.cache.lock:
            self.evict_agent_session_cache_locked()
            if len(self.cache.sessions) >= MAX_AGENT_SESSIONS:
                raise RuntimeError(
                    f"At most {MAX_AGENT_SESSIONS} agent sessions may exist per MCP process"
                )
            self.dependencies.save_runtime_session(session)
            self.cache.sessions[session.session_id] = session
        return {**self.agent_session_payload(session), "reused": False}

    def reuse_bound_session(self, existing, profile, sandbox, defaults, use_proxy):
        """Return the session already bound to a conversation if the request agrees with it."""
        existing_defaults = existing.default_options
        if defaults is not None:
            try:
                existing_defaults = run_options(existing.provider).normalize(existing_defaults)
            except Exception:
                pass
        if (existing.profile != profile or existing.sandbox != sandbox
                or (defaults is not None and defaults != existing_defaults)
                or self.dependencies.session_proxy_enabled(use_proxy) != existing.proxy_enabled):
            raise ValueError(
                f"Agent conversation is already bound to session {existing.session_id} "
                "with different settings; use that session or close it first")
        return {**self.agent_session_payload(existing), "reused": True}

    def adopt_conversation(self, session, record, stored_cwd, policy_root) -> bool:
        """Watch a tc-started session's history file once it is attached by reference."""
        if session.conversation_ref is not None or (stored_cwd, policy_root) != (session.cwd, session.policy_root):
            return False  # a different cwd would fail the next run's binding recheck
        with session.lock:
            session.conversation_ref = str(record["conversation_ref"])
            session.source_id = str(record["source_id"])
            session.conversation_mark = record.get("file_mark")
            self.dependencies.save_runtime_session(session)
        return True

    def mark_conversation(self, session: AgentSessionState) -> None:
        """Remember the attached conversation file as tc left it after a run."""
        if session.conversation_ref is None:
            return
        try:
            session.conversation_mark = self.dependencies.require_agent_catalog().conversation_mark(
                self.dependencies.source_policy(), session.conversation_ref)
            self.dependencies.save_runtime_session(session)
        except Exception:
            # Best effort. Losing the mark can only cost a warning.
            pass

    def bound_session(self, provider: str, native_session_id: str) -> AgentSessionState | None:
        """The open session already bound to this native conversation, if any."""
        with self.cache.lock:
            for session in self.cache.sessions.values():
                if (session.provider == provider and session.native_session_id == native_session_id
                        and not (session.closed or session.logical_closed)):
                    return session
            known = set(self.cache.sessions)
        store = self.dependencies.store()
        offset = 0 if store is not None else None
        while offset is not None:
            page = store.list("session", limit=500, offset=offset)
            for saved in page["items"]:
                metadata = saved["metadata"]
                if (saved["id"] not in known and saved["state"] == "active"
                        and metadata.get("provider") == provider
                        and metadata.get("native_session_id") == native_session_id):
                    try:
                        return self.get_agent_session(saved["id"])
                    # A saved binding that can no longer be loaded cannot be resumed either.
                    except (OSError, ValueError, RuntimeError):
                        continue
            offset = page["next_offset"]
        return None

    @staticmethod
    def agent_session_payload(session: AgentSessionState) -> dict[str, Any]:
        active = sum(
            1
            for run in session.runs.values()
            if run.state in {"queued", "running"}
        )
        return {
            "session_id": session.session_id,
            "provider": session.provider,
            "profile": session.profile,
            "runtime_home_isolated": session.runtime_home_isolated,
            "cwd": session.cwd,
            # None means the workspace; otherwise the whitelisted rule root the
            # cwd is relative to, so the caller can tell where work lands.
            "cwd_policy_root": session.policy_root,
            "cwd_scope": "workspace" if session.policy_root is None else "access-policy",
            "sandbox": session.sandbox,
            **session_fields(profile_rules(session.provider), session.profile_options, session.sandbox),
            "proxy_enabled": session.proxy_enabled,
            "native_session_id": session.native_session_id,
            "origin": "catalog" if session.conversation_ref else "new",
            "conversation_ref": session.conversation_ref,
            "source_id": session.source_id,
            "options": run_options(session.provider).summarize(session.default_options),
            "codex_defaults": run_options(session.provider).summarize(session.default_options),  # deprecated-alias
            "closed": session.closed,
            "run_count": max(len(session.runs),session.historical_run_count),
            "active_run_count": active,
            "created_at": iso_timestamp(session.created_epoch),
            **({'historical':True,'live_control_available':False} if session.historical else {}),
        }

    def get_agent_session(self, session_id: str) -> AgentSessionState:
        if not isinstance(session_id, str) or not re.fullmatch(r"sess_[0-9a-f]{32}", session_id):
            raise ValueError("session_id is invalid")
        with self.cache.lock:
            session = self.cache.sessions.get(session_id)
            if session is None:
                if self.dependencies.store() is None:
                    raise FileNotFoundError("Agent session was not found in this MCP session")
                self.evict_agent_session_cache_locked()
                if len(self.cache.sessions) >= MAX_AGENT_SESSIONS:
                    raise RuntimeError('Agent session cache is full because all cached sessions have active runs')
                session = self.dependencies.load_runtime_session(session_id)
                self.cache.sessions[session_id] = session
        return session

    def evict_agent_session_cache_locked(self) -> int:
        """Drop only closed or historical sessions with no active run.

        Historical metadata remains durable; this is an in-memory control/cache
        budget, not a history retention policy.  Never evict a session that can
        still receive a live run or needs cancellation.
        """

        candidates = []
        for session_id, session in self.cache.sessions.items():
            active = any(run.state in {"queued", "running"} for run in session.runs.values())
            if not active and (session.historical or session.closed or session.logical_closed):
                candidates.append((session.created_epoch, session_id))
        candidates.sort()
        removed = 0
        while len(self.cache.sessions) >= MAX_AGENT_SESSIONS and candidates:
            _, session_id = candidates.pop(0)
            if self.cache.sessions.pop(session_id, None) is not None:
                removed += 1
        return removed

    def agent_session_list(self) -> dict[str, Any]:
        with self.cache.lock:
            sessions = list(self.cache.sessions.values())
        sessions.sort(key=lambda item: item.created_epoch, reverse=True)
        truncated=False
        skipped=0
        if self.dependencies.store() is not None:
            known={s.session_id for s in sessions}
            page=self.dependencies.store().list('session',limit=128)
            truncated=page['next_offset'] is not None
            for saved in page['items']:
                if saved['id'] not in known and saved['state']!='expired':
                    try:
                        # A list operation is a read-only view.  Do not fill the
                        # live session cache merely because history is large.
                        sessions.append(self.dependencies.load_runtime_session(saved['id']))
                    # Revoked authority or a deleted/replaced cwd hides that one entry only.
                    except (OSError,ValueError):skipped+=1
        return {"sessions": [self.agent_session_payload(item) for item in sessions], "count": len(sessions),
                **({'truncated':truncated,'unavailable_skipped':skipped}
                   if self.dependencies.store() is not None else {})}

    def agent_session_inspect(self, session_id: str) -> dict[str, Any]:
        return self.agent_session_payload(self.get_agent_session(session_id))

    def agent_session_close(self, session_id: str) -> dict[str, Any]:
        session = self.get_agent_session(session_id)
        with session.lock:
            with self.cache.lock:
                session.closed = True
                session.logical_closed = True
                runs = list(session.runs.values())
        for run in runs:
            self.dependencies.refresh_agent_run(session, run)
            if run.state in {"queued", "running"}:
                run.cancelled = True
                run.terminal_override = "cancelled"
                try:
                    self.dependencies.processes.stop(run.process_id, force=True)
                except (FileNotFoundError, RuntimeError):
                    pass
                self.dependencies.refresh_agent_run(session, run)
        self.dependencies.save_runtime_session(session)
        return self.agent_session_payload(session)

    def stop_revoked_host_shell_runs(self) -> int:
        """Apply a hot policy revocation to already running trusted shells."""

        with self.cache.lock:
            sessions = list(self.cache.sessions.values())
        stopped = 0
        for session in sessions:
            rules = profile_rules(session.provider)
            if not rules.host_shell(session.profile_options, session.sandbox):
                continue
            with session.lock:
                try:
                    profile = self.dependencies.profiles().get(session.profile)
                    self.dependencies.agent_working_directory(session)
                    self.dependencies.authorize_host_shell_session(session, profile)
                except (PermissionError, FileNotFoundError, ValueError, WorkspaceSecurityError):
                    for run in session.runs.values():
                        with run.lock:
                            if run.state not in {"queued", "running"}:
                                continue
                            run.cancelled = True
                            run.terminal_override = "cancelled"
                            run.state = "cancelled"
                            run.error_summary = rules.host_shell_revoked
                            run.ended_epoch = time.time()
                        try:
                            self.dependencies.processes.stop(run.process_id, force=True)
                        except (FileNotFoundError, RuntimeError):
                            pass
                        stopped += 1
        return stopped

    def shutdown(self) -> None:
        with self.cache.lock:
            sessions = list(self.cache.sessions.values())
            runs = [(session, run) for session in sessions for run in session.runs.values()]
        for session, run in runs:
            try:
                self.dependencies.refresh_agent_run(session, run)
            except Exception:
                pass
        with self.cache.lock:
            active_runs: list[tuple[AgentSessionState, AgentRunState]] = []
            for session in sessions:
                session.closed = True
                for run in session.runs.values():
                    if run.state in {"queued", "running"}:
                        run.terminal_override = "aborted_on_shutdown"
                        active_runs.append((session, run))
        for session, run in active_runs:
            try:
                self.dependencies.processes.stop(run.process_id, force=True)
                self.dependencies.refresh_agent_run(session, run)
            except Exception:
                run.state = "aborted_on_shutdown"
                run.ended_epoch = run.ended_epoch or time.time()
