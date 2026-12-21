"""Real stdio acceptance for Claude trusted-shell command audit.

Drives run-mcp-exec.ps1 over real stdio JSON-RPC with a trusted-shell Claude
profile and checks:

- Claude can actually run a shell command (PowerShell on Windows, Bash
  elsewhere): the file it writes is read back by an independent MCP read;
- the run's events list each command with its text, and its completion with
  status and exit code (one success, one deliberate failure);
- the run outcomes count those commands.

This sends real prompts to the local Claude CLI and consumes real quota. It is
deliberately not part of `pytest`; run it by hand when Claude or the Claude
adapter changes:

    uv run python .\\scripts\\accept_claude_commands_stdio.py
    uv run python .\\scripts\\accept_claude_commands_stdio.py --profile claude-trusted --keep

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

DEFAULT_REPORT = REPO / ".tmp" / "acceptance-claude-commands-result.json"
MARKER = "TC-AUDIT-5521"


async def all_events(acc: Acceptance, session_id: str, run_id: str) -> list[dict]:
    events: list[dict] = []
    cursor = 0
    for _ in range(40):
        page = await acc.must("agent_run", {"action": "events", "session_id": session_id, "run_id": run_id,
                                            "after_seq": cursor, "limit": 50, "max_bytes": 65536})
        events.extend(page.get("events") or [])
        following = int(page.get("next_seq") or 0)
        if following <= cursor or not page.get("events"):
            break
        cursor = following
    return events


async def command_checks(acc: Acceptance, profile: str) -> None:
    session = await acc.must("agent_session", {"action": "create", "profile": profile,
                                               "cwd": acc.base, "sandbox": "workspace-write"})
    sid = session["session_id"]
    try:
        run, text = await turn(acc, sid, (
            f"Use your shell tool (not a file tool) to run exactly: echo {MARKER} > audit.txt . "
            "Then use the shell tool again to run a command that fails on purpose: "
            "Get-Item does-not-exist-xyz (or on Bash: ls does-not-exist-xyz). Then reply DONE."))
        acc.record("run_succeeded", run.get("state") == "succeeded", {"state": run.get("state"), "text": text[:40]})
        written = await acc.read_marker(f"{acc.base}/audit.txt")
        acc.record("command_really_ran", written is not None and MARKER in written, {"content": written})
        events = await all_events(acc, sid, run["run_id"])
        started = [e for e in events if e.get("type") == "command_started"]
        completed = [e for e in events if e.get("type") == "command_completed"]
        acc.record("started_events_name_commands",
                   any(MARKER in str((e.get("data") or {}).get("command")) for e in started),
                   [(e.get("data") or {}).get("command") for e in started][:4])
        statuses = [((e.get("data") or {}).get("status"), (e.get("data") or {}).get("exit_code")) for e in completed]
        acc.record("success_recorded", ("completed", 0) in statuses, statuses)
        acc.record("failure_recorded", any(s == "failed" and isinstance(c, int) and c != 0 for s, c in statuses),
                   statuses)
        acc.record("output_not_in_events", not any(MARKER in str(e.get("summary")) for e in completed))
        commands = ((run.get("outcomes") or {}).get("commands") or {})
        acc.record("outcomes_count_commands", (commands.get("completed_events") or 0) >= 2
                   and (commands.get("failed_events") or 0) >= 1, commands)
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", default="claude-trusted")
    parser.add_argument("--keep", action="store_true", help="skip trash cleanup")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    isolated = REPO / ".tmp" / "accept-claude-commands"
    isolated.mkdir(parents=True, exist_ok=True)
    parameters = StdioServerParameters(
        command=str(POWERSHELL),
        args=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
              "-File", str(REPO / "run-mcp-exec.ps1"),
              # A running tc holds the default runtime-state lock for this workspace.
              "-RuntimeStateDirectory", str(isolated / "runtime-state")],
        cwd=str(REPO), encoding="utf-8")
    base = f"accept-claude-commands-{time.strftime('%Y%m%dT%H%M%S')}"
    started = time.monotonic()
    async with Client(parameters, mode="legacy", raise_exceptions=False) as client:
        acc = Acceptance(client, base)
        info = structured(await client.call_tool("workspace_info", {}))
        registered = acc.record("profile_registered", args.profile in info.get("available_agent_profiles", []),
                                {"profile": args.profile})
        await acc.must("mkdir", {"path": base, "parents": True})
        if registered:
            try:
                await command_checks(acc, args.profile)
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
