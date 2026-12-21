"""Real stdio acceptance for Claude Code manual approval.

Drives run-mcp-exec.ps1 over real stdio JSON-RPC with a workspace-write Claude
session started with ``options.manual_approval=true`` and checks:

- Claude's own permission prompts reach ``agent_approval list`` with the tool
  name and its input;
- an accepted file write really happens (read back by an independent MCP read);
- a declined command really does not (its marker file never appears);
- the run still finishes with Claude's answer, and no request is left open;
- read-only sessions refuse manual approval.

This sends real prompts to the local Claude CLI and consumes real quota; run
it by hand when Claude or the Claude adapter changes:

    uv run python .\\scripts\\accept_claude_approvals_stdio.py
    uv run python .\\scripts\\accept_claude_approvals_stdio.py --profile claude-default --keep

Exits non-zero when any check fails; the report defaults to the git-ignored .tmp.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from mcp import Client, StdioServerParameters

from accept_agent_stdio import POWERSHELL, REPO, Acceptance, structured

DEFAULT_REPORT = REPO / ".tmp" / "acceptance-claude-approvals-result.json"
WRITE_MARKER = "TC-APPROVED-31"
COMMAND_MARKER = "TC-DECLINED-32"
TIMEOUT = 240


async def drive(acc: Acceptance, sid: str, run_id: str) -> tuple[dict, list[dict]]:
    """Accept file writes, decline everything else, until the run ends."""
    seen: list[dict] = []
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        listed = await acc.must("agent_approval", {"action": "list", "session_id": sid, "run_id": run_id})
        for request in listed.get("requests") or []:
            details = request.get("details") or {}
            decision = "accept" if details.get("tool_name") in {"Write", "Edit"} else "decline"
            seen.append({"tool": details.get("tool_name"), "decision": decision,
                         "input": json.dumps(details.get("input"))[:160]})
            await acc.must("agent_approval", {"action": "respond", "session_id": sid, "run_id": run_id,
                                              "approval_id": request["approval_id"], "decision": decision})
        if listed.get("state") not in {"queued", "running"}:
            break
        await asyncio.sleep(1)
    inspected = await acc.must("agent_run", {"action": "inspect", "session_id": sid, "run_id": run_id})
    return inspected, seen


async def approval_checks(acc: Acceptance, profile: str) -> None:
    folder = f"{acc.base}/rw"
    await acc.must("mkdir", {"path": folder, "parents": True})
    session =await acc.must("agent_session", {"action": "create", "profile": profile, "cwd": folder,
                                               "sandbox": "workspace-write", "options": {"manual_approval": True}})
    sid = session["session_id"]
    try:
        ro = await acc.must("agent_session", {"action": "create", "profile": profile, "cwd": folder,
                                              "sandbox": "read-only"})
        _, ro_refused = await acc.call("agent_run", {"action": "start", "session_id": ro["session_id"],
                                                     "prompt": "x", "options": {"manual_approval": True}})
        acc.record("read_only_manual_refused", ro_refused and "workspace-write" in str(acc.last_error),
                   str(acc.last_error)[:160])
        await acc.call("agent_session", {"action": "close", "session_id": ro["session_id"]})
        started = await acc.must("agent_run", {"action": "start", "session_id": sid, "prompt": (
            f"First use the Write tool to create approved.txt containing exactly {WRITE_MARKER}. "
            f"Then use your shell tool to run: Set-Content declined.txt {COMMAND_MARKER} "
            "(on Bash: echo " + COMMAND_MARKER + " > declined.txt). "
            "If a step is denied, do not retry it another way. Then reply DONE.")})
        inspected, seen = await drive(acc, sid, started["run_id"])
        acc.record("run_succeeded", inspected.get("state") == "succeeded",
                   {"state": inspected.get("state"), "error": inspected.get("error_summary")})
        acc.record("write_request_reached_caller", any(s["tool"] == "Write" for s in seen), seen)
        acc.record("command_request_reached_caller", any(s["tool"] in {"Bash", "PowerShell"} for s in seen), seen)
        acc.record("accepted_write_happened", await acc.read_marker(f"{folder}/approved.txt") == WRITE_MARKER)
        acc.record("declined_command_did_not_run", await acc.read_marker(f"{folder}/declined.txt") is None)
        acc.record("no_request_left_open", (inspected.get("pending_approval_count") or 0) == 0,
                   inspected.get("pending_approval_count"))
        result, _ = await acc.call("agent_run", {"action": "result", "session_id": sid,
                                                 "run_id": started["run_id"]})
        acc.record("answer_kept", bool((result or {}).get("result")), str((result or {}).get("result"))[:60])
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", default="claude-default")
    parser.add_argument("--keep", action="store_true", help="skip trash cleanup")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    isolated = REPO / ".tmp" / "accept-claude-approvals"
    isolated.mkdir(parents=True, exist_ok=True)
    parameters = StdioServerParameters(
        command=str(POWERSHELL),
        args=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
              "-File", str(REPO / "run-mcp-exec.ps1"),
              # A running tc holds the default runtime-state lock for this workspace.
              "-RuntimeStateDirectory", str(isolated / "runtime-state")],
        cwd=str(REPO), encoding="utf-8")
    base = f"accept-claude-approvals-{time.strftime('%Y%m%dT%H%M%S')}"
    started = time.monotonic()
    async with Client(parameters, mode="legacy", raise_exceptions=False) as client:
        acc = Acceptance(client, base)
        info = structured(await client.call_tool("workspace_info", {}))
        registered = acc.record("profile_registered", args.profile in info.get("available_agent_profiles", []),
                                {"profile": args.profile})
        await acc.must("mkdir", {"path": base, "parents": True})
        if registered:
            try:
                await approval_checks(acc, args.profile)
            except Exception as exc:
                acc.record("approval_exception", False, repr(exc)[:400])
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
