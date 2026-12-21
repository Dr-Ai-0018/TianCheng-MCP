"""Unified token usage: native reports from each CLI, one shape per run."""

from __future__ import annotations

import json

import pytest

from tiancheng_mcp.agent_usage import UsageMeter, total
from tiancheng_mcp.agy_adapter import AgyJsonlParser
from tiancheng_mcp.claude_adapter import ClaudeJsonlParser
from tiancheng_mcp.codex_adapter import CodexJsonlParser
from tiancheng_mcp.codex_rollout import last_turn_model
from tiancheng_mcp.pi_adapter import PiJsonlParser
from test_durable_agents import enabled, finished

CID = "87c290bd-1406-4f63-809d-6c7c38683b6f"


def _feed(parser, *rows):
    for row in rows:
        parser.feed_line(json.dumps(row))
    return parser.usage.as_dict()


def test_codex_input_already_includes_cached_tokens():
    usage = _feed(CodexJsonlParser(), {"type": "thread.started", "thread_id": CID},
                  {"type": "turn.completed", "usage": {
                      "input_tokens": 30323, "cached_input_tokens": 13696, "cache_write_input_tokens": 0,
                      "output_tokens": 5, "reasoning_output_tokens": 0}})
    assert usage == {"input_tokens": 30323, "cache_read_tokens": 13696, "cache_write_tokens": 0,
                     "output_tokens": 5, "reasoning_tokens": 0, "model": None,
                     "source": "codex:turn.completed.usage", "reports": 1}


def test_codex_model_comes_from_the_last_turn_context_in_its_session_file(tmp_path):
    day = tmp_path / "sessions" / "2026" / "12" / "05"
    day.mkdir(parents=True)
    rows = [{"type": "session_meta", "payload": {"id": CID, "model": "not-this"}},
            {"timestamp": "t1", "type": "turn_context", "payload": {"model": "gpt-old", "effort": "low"}},
            {"timestamp": "t2", "type": "response_item", "payload": {"text": "x" * 5000, "model": "nope"}},
            {"timestamp": "t3", "type": "turn_context", "payload": {"model": "gpt-6.1-sol", "effort": "high"}}]
    (day / f"rollout-2026-12-05T20-26-51-{CID}.jsonl").write_text(
        "\n".join(json.dumps(row, separators=(",", ":")) for row in rows) + "\n", encoding="utf-8")
    parser = CodexJsonlParser()
    parser.use_runtime_home(tmp_path)
    usage = _feed(parser, {"type": "thread.started", "thread_id": CID},
                  {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 1}})
    assert usage["model"] == "gpt-6.1-sol"
    other = CodexJsonlParser()
    other.use_runtime_home(tmp_path / "missing")
    assert _feed(other, {"type": "thread.started", "thread_id": CID},
                 {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 1}})["model"] is None
    (tmp_path / "sessions" / "2026" / "12" / "06").mkdir()
    (tmp_path / "sessions" / "2026" / "12" / "06" / f"rollout-x-{CID}.jsonl").write_text("", encoding="utf-8")
    assert last_turn_model(tmp_path, CID) is None  # ambiguous: never guess


def test_claude_adds_cache_reads_and_writes_to_input():
    usage = _feed(ClaudeJsonlParser(),
                  {"type": "system", "subtype": "init", "session_id": "claude_base_1", "model": "claude-haiku-5-5"},
                  {"type": "assistant", "message": {"content": [{"type": "text", "text": "OK"}],
                                                    "usage": {"input_tokens": 999}}},
                  {"type": "result", "result": "OK", "is_error": False, "usage": {
                      "input_tokens": 2, "cache_creation_input_tokens": 6326, "cache_read_input_tokens": 649,
                      "output_tokens": 4, "output_tokens_details": {"thinking_tokens": 0}}})
    assert usage["input_tokens"] == 2 + 649 + 6326
    assert (usage["cache_read_tokens"], usage["cache_write_tokens"]) == (649, 6326)
    assert (usage["output_tokens"], usage["reasoning_tokens"]) == (4, 0)
    assert usage["model"] == "claude-haiku-5-5" and usage["reports"] == 1


def test_pi_sums_every_model_call_including_failed_attempts():
    def message(stop, **usage):
        return {"type": "message_end", "message": {
            "role": "assistant", "provider": "awz707", "model": "Qwen/Qwen3.8-27B-FP8", "stopReason": stop,
            "content": [{"type": "toolCall"}] if stop == "toolUse" else [{"type": "text", "text": "x"}],
            "usage": {"output": 10, "reasoning": 3, "cacheWrite": 0, **usage}}}
    usage = _feed(PiJsonlParser(), message("error", input=100, cacheRead=0),
                  message("toolUse", input=50, cacheRead=200), message("stop", input=5, cacheRead=400),
                  {"type": "message_end", "message": {"role": "user", "usage": {"input": 7, "output": 7}}})
    assert usage["input_tokens"] == 100 + 250 + 405 and usage["cache_read_tokens"] == 600
    assert usage["output_tokens"] == 30 and usage["reasoning_tokens"] == 9
    assert usage["model"] == "awz707/Qwen/Qwen3.8-27B-FP8" and usage["reports"] == 3


def test_agy_counts_steps_once_and_ignores_the_conversation_total():
    def step(index, **usage):
        return {"event": "step_update", "step_update": {
            "conversation_id": CID, "step_index": index, "step_type": "agent_response", "state": "DONE",
            "usage": {"output_tokens": 21, "thinking_tokens": 18, **usage}}}
    usage = _feed(AgyJsonlParser(),
                  {"event": "init", "conversation_id": CID,
                   "init": {"model": "gemini-4-neon-low", "cwd": ".", "tools": [], "permission_mode": "strict"}},
                  step(4, input_tokens=2306, cache_read_tokens=8011),
                  step(4, input_tokens=2306, cache_read_tokens=8011),
                  {"event": "result", "result": {"conversation_id": CID, "status": "SUCCESS", "response": "OK",
                                                 "usage": {"input_tokens": 12374, "output_tokens": 61}}})
    assert usage == {"input_tokens": 2306 + 8011, "cache_read_tokens": 8011, "cache_write_tokens": None,
                     "output_tokens": 21, "reasoning_tokens": 18, "model": "gemini-4-neon-low",
                     "source": "agy:step_update.usage", "reports": 1}


def test_missing_or_partial_counts_are_null_not_zero():
    meter = UsageMeter("x")
    assert meter.as_dict() is None
    meter.record(input_tokens="12", output_tokens=None)
    assert meter.as_dict() is None
    meter.record(input_tokens=10, output_tokens=2, cache_read_tokens=4)
    meter.record(input_tokens=10, output_tokens=True)
    summed = meter.as_dict()
    assert summed["input_tokens"] == 20 and summed["output_tokens"] is None
    assert summed["cache_read_tokens"] is None and summed["reports"] == 2
    assert total(None, 5) is None and total(3, None, 4) == 7 and total(-1) is None
    with pytest.raises(ValueError, match="unknown usage fields"):
        meter.record(prompt_tokens=1)


def test_usage_is_in_run_payloads_and_survives_restart(workspace, tmp_path):
    first = enabled(workspace, tmp_path)
    adapter = first.agent_profiles.adapter_for_profile(first.agent_profiles.get("fake-default"))
    original = adapter.new_parser

    def metered():
        parser = original()
        parser.usage = UsageMeter("fake:usage")
        parser.usage.record(input_tokens=40, cache_read_tokens=30, output_tokens=2, model="fake-model")
        return parser

    adapter.new_parser = metered
    session = first.agent_session_create("fake-default")["session_id"]
    run = first.agent_run_start(session, "first")["run_id"]
    live = finished(first, session, run)["usage"]
    assert live["input_tokens"] == 40 and live["cache_read_tokens"] == 30 and live["model"] == "fake-model"
    assert first.agent_run_inspect(session, run)["usage"] == live
    first.shutdown()
    second = enabled(workspace, tmp_path)
    try:
        historical = second.agent_run_result(session, run)
        assert historical["historical"] and historical["usage"] == live
    finally:
        second.shutdown()
