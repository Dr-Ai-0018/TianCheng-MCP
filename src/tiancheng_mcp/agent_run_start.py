"""Agent launch orchestration."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from .agent_adapters import AgentProfile, AgentEventParser, ApprovalChannel
from .agent_options import check_action
from .agents import AgentRunState, AgentSessionState, MAX_AGENT_SESSIONS, MAX_AGENT_RUNS_PER_SESSION, new_run_id
from .agent_runtime_support import _bounded_int, MAX_AGENT_RUNTIME_SECONDS, AgentSessionCache
from .execution_events import CURRENT_OPERATION
from .execution_lifecycle import AgentObserver
from .process_manager import process_status
from .agent_profile_rules import session_fields
from .providers import profile_rules, run_actions, run_options
from .agent_run_refresh import changed_outside

@dataclass(frozen=True)
class PreparedAgentRun:
    profile: AgentProfile
    working_directory: Path
    runtime_home: Path | None
    effective_options: dict[str, Any]
    prepared_options: dict[str, Any]
    manual_approval: bool
    parser: AgentEventParser
    command: list[str]
    effective_max_runtime_seconds: int
    conversation_changed: bool = False


@dataclass(frozen=True)
class AgentRunStarterDependencies:
    agent_commands: Callable[..., Any]
    agent_outcomes: Callable[..., Any]
    agent_working_directory: Callable[..., Any]
    authorize_agent_runtime_home: Callable[..., Any]
    authorize_host_shell_session: Callable[..., Any]
    check_runtime_session_directory: Callable[..., Any]
    discover_agent_only_commands: Callable[..., Any]
    evict_agent_session_cache_locked: Callable[..., Any]
    exec_commands: Callable[..., Any]
    execution_environment: Callable[..., Any]
    flush_manual_protocol: Callable[..., Any]
    get_agent_session: Callable[..., Any]
    entry_digest: Callable[..., Any]
    prepare_agent_options: Callable[..., Any]
    reauthorize_attached_session: Callable[..., Any]
    refresh_agent_run: Callable[..., Any]
    runtime_launch_failed: Callable[..., Any]
    runtime_profile_signature: Callable[..., Any]
    runtime_scope: Callable[..., Any]
    runtime_try: Callable[..., Any]
    save_runtime_run: Callable[..., Any]
    start_managed_process_prepared: Callable[..., Any]
    profiles: Callable[..., Any]
    agent_run_inspect: Callable[..., Any]
    audited: Callable[..., Any]
    sink: Callable[..., Any]
    processes: Any
    store: Callable[..., Any]


class AgentRunStarter:
    def __init__(self, dependencies: AgentRunStarterDependencies, cache: AgentSessionCache):
        self.dependencies = dependencies
        self.cache = cache

    def agent_run_start(
        self,
        session_id: str,
        prompt: str,
        options: Mapping[str, Any] | None = None,
        run_action: str = "continue",
        max_runtime_seconds: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if self.dependencies.sink() is not None and CURRENT_OPERATION.get() is None:
            return self.dependencies.audited('agent_run_start', None, lambda: self.agent_run_start(
                session_id, prompt, options, run_action, max_runtime_seconds,idempotency_key))
        session = self.dependencies.get_agent_session(session_id)
        with session.lock, self.cache.conversation_lock(session.provider, session.native_session_id):
            return self.agent_run_start_locked(
                session, prompt, options, run_action, max_runtime_seconds,idempotency_key
            )

    def agent_run_start_locked(
        self,
        session: AgentSessionState,
        prompt: str,
        options: Mapping[str, Any] | None = None,
        run_action: str = "continue",
        max_runtime_seconds: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        session_id = session.session_id
        intent_operation, intent_fingerprint, reused = self.run_intent(
            session, prompt, options, run_action, max_runtime_seconds, idempotency_key)
        if reused is not None:
            return reused
        launch = self.prepare_run(
            session, prompt, options, run_action, max_runtime_seconds)
        run_id = new_run_id()
        runtime_authority=self.dependencies.runtime_scope(target=launch.working_directory,profile=session.profile,descendants=False)
        if self.dependencies.store() is not None:
            previous=self.dependencies.store().reserve_task('run',run_id,{
                'operation':intent_operation,'session_id':session.session_id,'state':'starting',
                'authority':runtime_authority,'created_epoch':time.time(),'action':run_action},
                idempotency_key,intent_fingerprint)
            if previous is not None:
                return {**self.dependencies.agent_run_inspect(session_id,previous),'execution':'historical','reused':True}
            if session.historical:
                with self.cache.lock:
                    self.dependencies.evict_agent_session_cache_locked()
                    if session_id not in self.cache.sessions and len(self.cache.sessions)>=MAX_AGENT_SESSIONS:
                        raise RuntimeError('Too many active Agent sessions')
                    self.cache.sessions[session_id]=session
                session.historical=False
        observation = self.observe_run(session, run_id, launch.parser)
        started = self.spawn_run(session, run_id, launch, observation)
        run = AgentRunState(
            run_id,
            session.session_id,
            started["process_id"],
            parser=launch.parser,
            invocation_summary=run_options(session.provider).summarize(launch.effective_options),
            runtime_context=dict(started.get("runtime_context", {})),
            action=run_action,
            observation=observation,
            historical_authority=runtime_authority,
            native_session_id=session.native_session_id,
            conversation_changed_outside=launch.conversation_changed,
        )
        return self.complete_start(session, run, started, launch.manual_approval, observation)

    def run_intent(self, session, prompt, options, run_action, max_runtime_seconds, idempotency_key):
        session_id=session.session_id
        if session.closed:
            raise PermissionError("Agent session is closed")
        if self.dependencies.store() is not None:
            if not getattr(session,'_defaults_restorable',True):
                raise PermissionError('Saved session options were redacted; explicitly create or attach a new session')
            if session.native_session_id is not None and getattr(session,'_durable_profile_signature',None)!=self.dependencies.runtime_profile_signature(session.profile):
                raise PermissionError('Agent native home/profile binding changed')
        elif idempotency_key is not None:
            raise ValueError('Durable Agent idempotency requires enabled runtime persistence')
        intent_operation='agent_run:'+session.session_id
        intent_fingerprint=(hashlib.sha256(json.dumps([session_id,prompt,options,run_action,
            max_runtime_seconds],sort_keys=True).encode()).hexdigest() if self.dependencies.store() is not None else '')
        if self.dependencies.store() is not None and idempotency_key is not None:
            previous=self.dependencies.store().lookup_intent(idempotency_key,intent_operation,intent_fingerprint)
            if previous is not None:
                return intent_operation, intent_fingerprint, {**self.dependencies.agent_run_inspect(session_id,previous),'execution':'historical','reused':True}
        return intent_operation, intent_fingerprint, None

    def prepare_run(self, session, prompt, options, run_action, max_runtime_seconds):
        profile = self.dependencies.profiles().get(session.profile)
        adapter = self.dependencies.profiles().adapter_for_profile(profile)
        if profile.provider != session.provider or adapter.provider != session.provider:
            raise RuntimeError("Agent session provider binding does not match its profile")
        rules = run_options(session.provider)
        check_action(run_action, rules, run_actions())
        if adapter.capabilities.single_run_session_error is not None and session.runs:
            raise NotImplementedError(adapter.capabilities.single_run_session_error)
        effective_max_runtime_seconds = _bounded_int(
            profile.max_runtime_seconds
            if max_runtime_seconds is None
            else max_runtime_seconds,
            minimum=1,
            maximum=MAX_AGENT_RUNTIME_SECONDS,
            label="max_runtime_seconds",
        )
        with self.cache.lock:
            # Every session bound to the same native conversation, this one first.
            bound = [session] + [other for other in self.cache.sessions.values() if other is not session
                                 and session.native_session_id is not None and other.provider == session.provider
                                 and other.native_session_id == session.native_session_id]
            existing_runs = [(owner, run) for owner in bound for run in owner.runs.values()]
        for owner, existing in existing_runs:
            if existing.state in {"queued", "running"}:
                self.dependencies.refresh_agent_run(owner, existing)
        with self.cache.lock:
            active = [run for owner in bound for run in owner.runs.values() if run.state in {"queued", "running"}]
            if active:
                raise RuntimeError(
                    f"This agent conversation is already running {active[0].run_id}; "
                    "wait for it to finish or cancel it")
            if max(len(session.runs),session.historical_run_count) >= MAX_AGENT_RUNS_PER_SESSION:
                raise RuntimeError(
                    f"At most {MAX_AGENT_RUNS_PER_SESSION} runs may exist per agent session"
                )
        changed = session.conversation_ref is not None and self.dependencies.reauthorize_attached_session(session)
        working_directory = self.dependencies.agent_working_directory(session)
        self.dependencies.check_runtime_session_directory(session,working_directory)
        self.dependencies.authorize_host_shell_session(session, profile)
        runtime_home = self.dependencies.authorize_agent_runtime_home(profile)
        effective_options = rules.merge(session.default_options, options)
        prepared_options = self.dependencies.prepare_agent_options(session, effective_options)
        prefix = self.command_prefix(profile, adapter)
        manual_approval = rules.manual_approval(prepared_options)
        if manual_approval:
            parser, command = rules.manual_launch(
                prefix, prompt=prompt, cwd=str(working_directory), sandbox=session.sandbox,
                profile=profile, options=prepared_options, native_id=session.native_session_id,
                runtime_home=runtime_home, action=run_action,
                environment=self.dependencies.execution_environment(include_passthrough_env=False),
            )
        else:
            parser = adapter.new_parser()
            # A parser that reads the agent's own files learns the home this run uses.
            use_home = getattr(parser, "use_runtime_home", None)
            if use_home is not None:
                use_home(runtime_home)
            native_id = self.fork_first(session, profile, adapter, parser, prefix, working_directory, run_action)
            command =self.dependencies.profiles().build_command(
                profile,
                prefix,
                prompt=prompt,
                cwd=str(working_directory),
                sandbox=session.sandbox,
                native_session_id=native_id,
                invocation_options=prepared_options,
                action=run_action,
            )
        if command[: len(prefix)] != prefix or len(command) <= len(prefix):
            raise RuntimeError("Agent adapter returned an invalid executable prefix")
        return PreparedAgentRun(
            profile=profile,
            working_directory=working_directory,
            runtime_home=runtime_home,
            effective_options=effective_options,
            prepared_options=prepared_options,
            manual_approval=manual_approval,
            parser=parser,
            command=command,
            effective_max_runtime_seconds=effective_max_runtime_seconds,
            conversation_changed=bool(changed),
        )

    def fork_first(self, session, profile, adapter, parser, prefix, working_directory, run_action):
        """The conversation this run continues: a fresh copy when the agent forks in a separate step."""
        fork = getattr(adapter, "fork_native_session", None)
        if run_action != "fork" or fork is None:
            return session.native_session_id
        environment = self.dependencies.execution_environment(
            include_passthrough_env=False, profile_credential_env=profile.credential_env,
            agent_profile=profile.name, include_agent_proxy=session.proxy_enabled)
        copy = fork(prefix, session.native_session_id, cwd=str(working_directory), environment=environment)
        parser.expected_native_id = copy
        return copy

    def observe_run(self, session, run_id, parser):
        observation = None
        if self.dependencies.sink() is not None and CURRENT_OPERATION.get() is not None:
            try:
                observation = AgentObserver(self.dependencies.sink(), CURRENT_OPERATION.get(),
                    session_id=session.session_id, run_id=run_id, provider=session.provider)
                observation.validated()
                parser.source_observer = observation.source
                if isinstance(parser, ApprovalChannel):
                    parser.approval_observer = observation.approval
            except Exception as exc:
                self.dependencies.sink().store.note_failure(type(exc).__name__)
        return observation

    def spawn_run(self, session, run_id, launch: PreparedAgentRun, observation):
        try:
            started = self.dependencies.start_managed_process_prepared(
                launch.profile.command,
                launch.command,
                launch.working_directory,
                max_runtime_seconds=launch.effective_max_runtime_seconds,
                output_limit_bytes=launch.profile.max_output_bytes,
                include_passthrough_env=False,
                profile_credential_env=launch.profile.credential_env,
                agent_profile=launch.profile.name,
                environment_overrides=run_options(session.provider).environment(launch.prepared_options),
                runtime_home=str(launch.runtime_home) if launch.runtime_home is not None else None,
                windows_home_preflight_policy=launch.profile.windows_home_preflight,
                stdin_enabled=launch.manual_approval,
                policy_root=(
                    None if session.policy_root is None else Path(session.policy_root)
                ),
                owner="agent_run",
                agent_proxy=session.proxy_enabled,
                agent_launch_context={
                    "profile": session.profile,
                    **session_fields(profile_rules(session.provider), session.profile_options, session.sandbox),
                    "requested_sandbox": session.sandbox,
                    **run_options(session.provider).launch_context(launch.prepared_options),
                    "resolved_approval_policy": "not_observed",
                    "resolved_sandbox_policy": "not_observed",
                },
                execution_observer=observation,
            )
        except BaseException as exc:
            self.dependencies.runtime_launch_failed('run',run_id,type(exc).__name__)
            if observation is not None:
                observation.launch_failed(type(exc).__name__)
            raise
        return started

    def complete_start(self, session, run, started, manual_approval, observation):
        with self.cache.lock:
            session.historical_run_count = max(len(session.runs), session.historical_run_count) + 1
            session.runs[run.run_id] = run
        if manual_approval:
            try:
                self.dependencies.flush_manual_protocol(run)
            except Exception as exc:
                if observation is not None:
                    observation.launch_failed(type(exc).__name__)
                run.parser.observation_delivery_failed()
                self.dependencies.processes.stop(run.process_id, force=True)
                raise
        initial_state = "running" if started["running"] else (
            "succeeded" if started.get("exit_code") == 0 else "failed"
        )
        run.state = initial_state
        record = self.dependencies.processes.get(run.process_id)
        with record.lock:
            finalize_now = record.finished.is_set()
            if not finalize_now:
                record.completion_callback = lambda: self.dependencies.refresh_agent_run(session, run)
        if finalize_now:
            self.dependencies.refresh_agent_run(session, run)
        else:
            self.dependencies.runtime_try(lambda:self.dependencies.save_runtime_run(session,run,process_status(record)))
        return {
            "execution": "background",
            "session_id": session.session_id,
            "provider": session.provider,
            "run_id": run.run_id,
            "job_id": None,
            "state": initial_state,
            "native_session_id": session.native_session_id,
            "next_seq": 0,
            "options": dict(run.invocation_summary),
            "run_action": run.action,
            "codex_options": dict(run.invocation_summary),  # deprecated-alias
            "codex_action": run.action,  # deprecated-alias
            "max_runtime_seconds": started["max_runtime_seconds"],
            "runtime_context": dict(run.runtime_context),
            **session_fields(profile_rules(session.provider), session.profile_options, session.sandbox),
            "outcomes": self.dependencies.agent_outcomes(run, started),
            **changed_outside(run),
        }

    def command_prefix(self, profile, adapter):
        prefix = self.dependencies.agent_commands().get(profile.command) or self.dependencies.exec_commands().get(
            profile.command
        )
        if not prefix:
            raise RuntimeError(f"{adapter.display_name} executable is not available")
        if adapter.capabilities.entry_change_error is not None:
            # Recheck both path and contents before every run.
            current = self.dependencies.discover_agent_only_commands().get(profile.command)
            pinned = self.dependencies.entry_digest(profile.command)
            if (current != prefix or pinned is None or
                hashlib.sha256(Path(prefix[-1]).read_bytes()).digest() != pinned):
                raise RuntimeError(adapter.capabilities.entry_change_error)
        return prefix
