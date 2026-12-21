"""Real stdio acceptance for Claude Code fork (run_action="fork").

Drives run-mcp-exec.ps1 over real stdio JSON-RPC and checks:

- a fork run starts a new Claude conversation that still knows the first one
  (recalls a code word) and the tc session moves to the new native id;
- the next plain run continues the forked conversation;
- a fork with no bound conversation is refused before Claude starts.

This sends real prompts to the local Claude CLI and consumes real quota.
It is deliberately not part of `pytest`; run it by hand when Claude or the
Claude adapter changes:

    uv run python .\\scripts\\accept_claude_fork_stdio.py
    uv run python .\\scripts\\accept_claude_fork_stdio.py --profile claude-default --keep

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

DEFAULT_REPORT = REPO / ".tmp" / "acceptance-claude-fork-result.json"
CODE_WORD = "KESTREL-27"


async def fork_turn(acc: Acceptance, session_id: str, prompt: str) -> tuple[dict, str]:
    run = await acc.must("agent_run", {"action": "start", "session_id": session_id,
                                       "prompt": prompt, "run_action": "fork"})
    inspected = await acc.wait_terminal(session_id, run["run_id"])
    result, _ = await acc.call("agent_run", {"action": "result", "session_id": session_id,
                                             "run_id": run["run_id"]})
    return inspected, str((result or {}).get("result") or "")


async def fork_checks(acc: Acceptance, profile: str) -> None:
    session = await acc.must("agent_session", {"action": "create", "profile": profile,
                                               "cwd": acc.base, "sandbox": "read-only"})
    sid = session["session_id"]
    try:
        _, early_error = await acc.call("agent_run", {"action": "start", "session_id": sid,
                                                      "prompt": "hi", "run_action": "fork"})
        acc.record("fork_without_binding_refused", early_error, (acc.last_error or "")[:120])
        first, text = await turn(acc, sid, f"Remember the code word {CODE_WORD}. Reply with exactly: OK")
        acc.record("turn1_succeeded", first.get("state") == "succeeded",
                   {"state": first.get("state"), "text": text[:40]})
        forked, text = await fork_turn(acc, sid, "What was the code word? Reply with only the word.")
        acc.record("fork_recalls_code_word", forked.get("state") == "succeeded" and CODE_WORD in text,
                   {"state": forked.get("state"), "text": text[:40]})
        acc.record("fork_has_new_native_id",
                   bool(first.get("native_session_id")) and bool(forked.get("native_session_id"))
                   and first.get("native_session_id") != forked.get("native_session_id"))
        bound = await acc.must("agent_session", {"action": "inspect", "session_id": sid})
        acc.record("session_moved_to_fork", bound.get("native_session_id") == forked.get("native_session_id"))
        after, text = await turn(acc, sid, "Repeat the code word once more. Reply with only the word.")
        acc.record("continue_after_fork", after.get("state") == "succeeded" and CODE_WORD in text
                   and after.get("native_session_id") == forked.get("native_session_id"),
                   {"state": after.get("state"), "text": text[:40]})
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", default="claude-default")
    parser.add_argument("--keep", action="store_true", help="skip trash cleanup")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    isolated = REPO / ".tmp" / "accept-claude-fork"
    isolated.mkdir(parents=True, exist_ok=True)
    parameters = StdioServerParameters(
        command=str(POWERSHELL),
        args=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
              "-File", str(REPO / "run-mcp-exec.ps1"),
              # A running tc holds the default runtime-state lock for this workspace.
              "-RuntimeStateDirectory", str(isolated / "runtime-state")],
        cwd=str(REPO), encoding="utf-8")
    base = f"accept-claude-fork-{time.strftime('%Y%m%dT%H%M%S')}"
    started = time.monotonic()
    async with Client(parameters, mode="legacy", raise_exceptions=False) as client:
        acc = Acceptance(client, base)
        info = structured(await client.call_tool("workspace_info", {}))
        claude = next((p for p in info.get("available_agent_providers", [])
                       if p.get("provider") == "claude-code"), {})
        registered = acc.record("profile_registered", args.profile in info.get("available_agent_profiles", []),
                                {"fork": (claude.get("capabilities") or {}).get("fork")})
        await acc.must("mkdir", {"path": base, "parents": True})
        if registered:
            try:
                await fork_checks(acc, args.profile)
            except Exception as exc:
                acc.record("session_exception", False, repr(exc)[:400])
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
