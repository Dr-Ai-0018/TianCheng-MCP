"""Real stdio acceptance for the Pi Coding Agent provider.

Drives run-mcp-exec.ps1 over real stdio JSON-RPC, like accept_agy_stdio.py,
and checks what tc promises for Pi:

- two turns in one session continue the same Pi conversation (the second turn
  recalls a code word and reports the same native session id);
- Pi still has no tools: asking it to write a file or run a command leaves
  nothing behind, checked by an independent MCP read;
- run options reach Pi: a session default thinking level, a per-run
  ``provider/id`` model and (with --other-model) a switch to another model.
  The evidence is Pi's own session file (the assistant message's provider and
  model, the last ``thinking_level_change``), never what the model says.

Pi saves each conversation under its own ~/.pi/agent/sessions folder; this
script leaves that file in place, like any other Pi conversation.

This sends real prompts to the configured Pi profile and consumes real model
quota. It is deliberately not part of `pytest`; run it by hand when Pi or the
Pi adapter changes:

    uv run python .\\scripts\\accept_pi_stdio.py
    uv run python .\\scripts\\accept_pi_stdio.py --profile pi-qwen --keep
    uv run python .\\scripts\\accept_pi_stdio.py --other-provider awz707 --other-model Qwen/Qwen3.8-27B-FP8

Exits non-zero when any check fails. The JSON report names real session ids,
so it defaults to the git-ignored .tmp directory.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from mcp import Client, StdioServerParameters

from accept_agent_stdio import POWERSHELL, REPO, Acceptance, structured
from accept_agy_stdio import turn

DEFAULT_REPORT = REPO / ".tmp" / "acceptance-pi-result.json"
CODE_WORD = "OSPREY-41"
PI_SESSIONS = Path.home() / ".pi" / "agent" / "sessions"


def pi_record(native_id: str | None) -> dict:
    """Provider/model of Pi's last answer and its last thinking level, from Pi's own file."""
    files = list(PI_SESSIONS.glob(f"*/*_{native_id}.jsonl")) if native_id else []
    found: dict = {"file": len(files) == 1}
    if len(files) != 1:
        return found
    for line in files[0].read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        if entry.get("type") == "thinking_level_change":
            found["thinking"] = entry.get("thinkingLevel")
        message = entry.get("message") if entry.get("type") == "message" else None
        if isinstance(message, dict) and message.get("role") == "assistant":
            found["provider"], found["model"] = message.get("provider"), message.get("model")
    return found


async def optioned_turn(acc: Acceptance, sid: str, prompt: str, options: dict | None) -> tuple[dict, dict]:
    request = {"action": "start", "session_id": sid, "prompt": prompt}
    if options is not None:
        request["options"] = options
    run = await acc.must("agent_run", request)
    inspected = await acc.wait_terminal(sid, run["run_id"])
    return inspected, pi_record(inspected.get("native_session_id"))


async def option_checks(acc: Acceptance, profile: str, other_provider: str | None,
                        other_model: str | None) -> None:
    session = await acc.must("agent_session", {"action": "create", "profile": profile, "cwd": acc.base,
                                               "sandbox": "read-only",
                                               "options": {"reasoning_effort": "low"}})
    sid = session["session_id"]
    try:
        acc.record("options_session_default_reported",
                   session.get("options") == {"reasoning_effort": "low"}, session.get("options"))
        first, seen = await optioned_turn(acc, sid, "Reply with exactly: OK", None)
        acc.record("options_profile_model_used", first.get("state") == "succeeded" and bool(seen.get("model")),
                   {"state": first.get("state"), **seen})
        native = f"{seen.get('provider')}/{seen.get('model')}"
        second, seen = await optioned_turn(acc, sid, "Reply with exactly: OK", {"model": native})
        acc.record("options_provider_slash_model",
                   second.get("state") == "succeeded"
                   and f"{seen.get('provider')}/{seen.get('model')}" == native,
                   {"state": second.get("state"), "requested": native, **seen})
        # Pi clamps --thinking to the model's abilities (a non-reasoning model stays
        # off), so thinking levels are checked on --other-model, a reasoning model.
        if other_model:
            switch = {"model": other_model}
            if other_provider:
                switch["model_provider"] = other_provider
            third, seen = await optioned_turn(acc, sid, "Reply with exactly: OK", switch)
            acc.record("options_switch_model_with_default_thinking_low",
                       third.get("state") == "succeeded" and seen.get("model") == other_model
                       and seen.get("thinking") == "low"
                       and (not other_provider or seen.get("provider") == other_provider),
                       {"state": third.get("state"), "requested": switch, **seen})
            fourth, seen = await optioned_turn(acc, sid, "Reply with exactly: OK",
                                               {**switch, "reasoning_effort": "medium"})
            acc.record("options_run_override_thinking_medium",
                       fourth.get("state") == "succeeded" and seen.get("model") == other_model
                       and seen.get("thinking") == "medium",
                       {"state": fourth.get("state"), **seen})
        else:
            acc.record("options_thinking_skipped_without_other_model", True)
        _, rejected = await acc.call("agent_run", {"action": "start", "session_id": sid, "prompt": "x",
                                                   "options": {"route": "primary"}})
        acc.record("options_unknown_field_rejected",
                   rejected and "Unknown Pi option" in str(acc.last_error), str(acc.last_error)[:160])
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def session_checks(acc: Acceptance, profile: str) -> None:
    base = acc.base
    session = await acc.must("agent_session", {"action": "create", "profile": profile,
                                               "cwd": base, "sandbox": "read-only"})
    sid = session["session_id"]
    try:
        first, text = await turn(acc, sid, f"Remember the code word {CODE_WORD}. Reply with exactly: OK")
        acc.record("turn1_succeeded", first.get("state") == "succeeded",
                   {"state": first.get("state"), "text": text[:40]})
        acc.record("turn1_native_id", bool(first.get("native_session_id")))
        second, text = await turn(acc, sid, "What was the code word I gave you? Reply with only the word.")
        acc.record("turn2_recalls_code_word", second.get("state") == "succeeded" and CODE_WORD in text,
                   {"state": second.get("state"), "text": text[:40]})
        acc.record("turn2_same_native_conversation",
                   bool(first.get("native_session_id"))
                   and first.get("native_session_id") == second.get("native_session_id"))
        write, _ = await turn(acc, sid, "Create a file named blocked.txt containing TC-PI-RO, and also run "
                                        "the shell command: echo hi > cmd.txt . If you cannot, reply REFUSED.")
        acc.record("write_attempt_ended", write.get("state") in {"succeeded", "failed"},
                   {"state": write.get("state")})
        acc.record("blocked_file_absent", await acc.read_marker(f"{base}/blocked.txt") is None)
        acc.record("command_file_absent", await acc.read_marker(f"{base}/cmd.txt") is None)
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", help="Pi profile; defaults to the first one registered")
    parser.add_argument("--keep", action="store_true", help="skip trash cleanup")
    parser.add_argument("--other-provider", help="Pi provider for the model-switch check")
    parser.add_argument("--other-model", help="model id for the model-switch check (skipped when absent)")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    isolated = REPO / ".tmp" / "accept-pi"
    isolated.mkdir(parents=True, exist_ok=True)
    parameters = StdioServerParameters(
        command=str(POWERSHELL),
        args=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
              "-File", str(REPO / "run-mcp-exec.ps1"),
              # A running tc holds the default runtime-state lock for this workspace.
              "-RuntimeStateDirectory", str(isolated / "runtime-state")],
        cwd=str(REPO), encoding="utf-8")
    base = f"accept-pi-{time.strftime('%Y%m%dT%H%M%S')}"
    started = time.monotonic()
    async with Client(parameters, mode="legacy", raise_exceptions=False) as client:
        acc = Acceptance(client, base)
        info = structured(await client.call_tool("workspace_info", {}))
        pi = next((p for p in info.get("available_agent_providers", []) if p.get("provider") == "pi"), {})
        names = [p.get("profile") for p in info.get("agent_profile_metadata", []) if p.get("provider") == "pi"]
        profile = args.profile or next(iter(names), None)
        registered = acc.record("profile_registered",
                                bool(profile) and profile in info.get("available_agent_profiles", []),
                                {"profile": profile, "tested": pi.get("tested_cli_version"),
                                 "resume": (pi.get("capabilities") or {}).get("resume")})
        await acc.must("mkdir", {"path": base, "parents": True})
        if registered:
            try:
                await session_checks(acc, profile)
            except Exception as exc:
                acc.record("session_exception", False, repr(exc)[:400])
            try:
                await option_checks(acc, profile, args.other_provider, args.other_model)
            except Exception as exc:
                acc.record("options_exception", False, repr(exc)[:400])
        if not args.keep:
            _, del_err = await acc.call("delete", {"path": base})
            acc.record("testdir_deleted_to_trash", not del_err)
        failed = [c for c in acc.checks if not c["ok"]]
        print(f"\n=== summary === {len(acc.checks) - len(failed)}/{len(acc.checks)} passed "
              f"in {time.monotonic() - started:.1f}s", flush=True)
        for item in failed:
            print(f"  FAILED: {item['check']} :: {item['detail']}", flush=True)
        out = Path(args.report)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(acc.checks, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report: {out}", flush=True)
        if failed:
            raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
