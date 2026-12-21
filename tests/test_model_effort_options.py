"""Claude Code and agy run options: model and reasoning effort."""

from __future__ import annotations

import json
import sys
import time

import pytest

from tiancheng_mcp.agent_sources import AgentSourcePolicy
from tiancheng_mcp.agents import AgentProfileRegistry
from tiancheng_mcp.agy_adapter import RUN_OPTIONS as AGY_OPTIONS
from tiancheng_mcp.claude_adapter import RUN_OPTIONS as CLAUDE_OPTIONS
from tiancheng_mcp.policy import AccessPolicy
from tiancheng_mcp.providers import options_input_type
from tiancheng_mcp.service import TianChengService

COMMON = dict(prompt="x", cwd="C:/w", sandbox="read-only")


def _build(provider, profile, options=None, **extra):
    registry = AgentProfileRegistry({provider: [provider]})
    return registry.build_command(registry.get(profile), [provider], invocation_options=options,
                                  **COMMON, **extra)


def test_claude_options_go_before_the_variadic_tools_list():
    command = _build("claude", "claude-default", {"model": "opus[1m]", "reasoning_effort": "xhigh"},
                     native_session_id="claude_base_1", action="fork")
    tools = command.index("--tools")
    assert command[command.index("--model") + 1] == "opus[1m]" and command.index("--model") < tools
    assert command[command.index("--effort") + 1] == "xhigh" and command.index("--effort") < tools
    assert command[-3:] == ["--resume", "claude_base_1", "--fork-session"]
    plain = _build("claude", "claude-default")
    assert "--model" not in plain and "--effort" not in plain


def test_agy_model_option_replaces_the_profile_model():
    command = _build("agy", "agy-default", {"model": "gemini-4-neon-low", "reasoning_effort": "max"})
    assert command[command.index("--model") + 1] == "gemini-4-neon-low"
    assert command[command.index("--effort") + 1] == "max"
    plain = _build("agy", "agy-default")
    assert "--model" not in plain and "--effort" not in plain
    # The fork step has already copied the conversation; the run continues the copy.
    forked = _build("agy", "agy-default", native_session_id="87c290bd-1406-4f63-809d-6c7c38683b6f",
                    action="fork")
    assert forked[-2:] == ["--conversation", "87c290bd-1406-4f63-809d-6c7c38683b6f"]
    with pytest.raises(ValueError, match="bound native session"):
        _build("agy", "agy-default", action="fork")


@pytest.mark.parametrize("rules, options, message", [
    (CLAUDE_OPTIONS, {"reasoning_effort": "minimal"}, "must be one of: low, medium, high, xhigh, max"),
    (CLAUDE_OPTIONS, {"model": "--dangerously-skip-permissions"}, "model is invalid"),
    (CLAUDE_OPTIONS, {"route": "x"}, "Unknown Claude Code option fields: route"),
    (CLAUDE_OPTIONS, {"model": 5}, "must be text"),
    (AGY_OPTIONS, {"model": "Gemini 4"}, "model is invalid"),
    (AGY_OPTIONS, {"reasoning_effort": "off"}, "reasoning_effort for agy"),
    (AGY_OPTIONS, {"model": None}, "cannot be null"),
])
def test_invalid_options_are_rejected(rules, options, message):
    with pytest.raises(ValueError, match=message):
        rules.normalize(options)


def test_schema_and_merge():
    assert {"model", "reasoning_effort"} <= set(options_input_type().__args__[1].__annotations__)
    merged = CLAUDE_OPTIONS.merge({"model": "opus", "reasoning_effort": "low"},
                                  {"model": None, "reasoning_effort": "high"})
    assert merged == {"reasoning_effort": "high"}
    assert AGY_OPTIONS.summarize({"reasoning_effort": "low", "model": "m"}) == {
        "model": "m", "reasoning_effort": "low"}


_FAKE = r"""
import json, pathlib, sys
log, provider, args = sys.argv[1], sys.argv[2], sys.argv[3:]
pathlib.Path(log).open('a', encoding='utf-8').write(json.dumps(args) + '\n')
flags = ' '.join(a for i, a in enumerate(args) if args[i - 1] in ('--model', '--effort')) or 'none'
if provider == 'claude':
    sid = args[args.index('--resume') + 1] if '--resume' in args else 'claude_base_1'
    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': sid}), flush=True)
    print(json.dumps({'type': 'result', 'session_id': sid, 'is_error': False, 'result': flags}), flush=True)
else:
    cid = args[args.index('--conversation') + 1] if '--conversation' in args else 'conv-first'
    print(json.dumps({'event': 'init', 'conversation_id': cid,
                      'init': {'cwd': '.', 'tools': [], 'permission_mode': 'strict'}}), flush=True)
    print(json.dumps({'event': 'result', 'result': {'conversation_id': cid, 'status': 'SUCCESS',
                      'response': flags}}), flush=True)
"""


@pytest.mark.parametrize("provider, profile, model", [
    ("claude", "claude-default", "sonnet"),
    ("agy", "agy-default", "gemini-4-neon-low"),
])
def test_session_defaults_and_run_overrides_reach_the_cli(monkeypatch, tmp_path, provider, profile, model):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = tmp_path / "fake_cli.py"
    script.write_text(_FAKE, encoding="utf-8")
    log = tmp_path / "args.jsonl"
    monkeypatch.setattr(TianChengService, "_discover_agent_only_commands",
                        lambda self: {provider: [sys.executable, str(script), str(log), provider]})
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True,
                              access_policy=AccessPolicy.default(workspace),
                              agent_source_policy=AgentSourcePolicy.empty(), enable_agent_catalog=False)
    try:
        session = service.agent_session_create(profile=profile, sandbox="read-only",
                                               options={"model": model, "reasoning_effort": "low"})
        sid = session["session_id"]

        def run(options=None):
            started = service.agent_run_start(sid, "go", options)
            deadline = time.monotonic() + 15
            while service.agent_run_inspect(sid, started["run_id"])["state"] in {"queued", "running"}:
                assert time.monotonic() < deadline
                time.sleep(0.05)
            return service.agent_run_result(sid, started["run_id"])["result"]

        assert run() == f"{model} low"
        assert run({"reasoning_effort": "high"}) == f"{model} high"
        assert run({"model": None, "reasoning_effort": None}) == "none"
        assert run() == f"{model} low"
        with pytest.raises(ValueError, match="Unknown"):
            service.agent_run_start(sid, "go", {"route": "x"})
    finally:
        service.shutdown()


def test_thread_started_records_the_model_the_cli_reports():
    from tiancheng_mcp.agy_adapter import AgyJsonlParser
    from tiancheng_mcp.claude_adapter import ClaudeJsonlParser

    claude = ClaudeJsonlParser().feed_line(json.dumps(
        {"type": "system", "subtype": "init", "session_id": "claude_base_1", "model": "claude-sonnet-5-5"}))
    assert claude.type == "thread_started" and claude.data["model"] == "claude-sonnet-5-5"
    agy = AgyJsonlParser().feed_line(json.dumps(
        {"event": "init", "conversation_id": "87c290bd-1406-4f63-809d-6c7c38683b6f",
         "init": {"model": "gemini-4-neon-low", "cwd": ".", "tools": [], "permission_mode": "strict"}}))
    assert agy.type == "thread_started" and agy.data == {"model": "gemini-4-neon-low"}
    odd = AgyJsonlParser().feed_line(json.dumps(
        {"event": "init", "conversation_id": "87c290bd-1406-4f63-809d-6c7c38683b6f",
         "init": {"model": "x y\n", "cwd": ".", "tools": [], "permission_mode": "strict"}}))
    assert "model" not in odd.data
