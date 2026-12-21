"""Real stdio acceptance for the agy (Antigravity CLI) provider.

Drives run-mcp-exec.ps1 over real stdio JSON-RPC, like
accept_agent_stdio.py, and checks what tc promises for agy:

- two turns in one session continue the same agy conversation;
- asking agy to write a file or run a command leaves nothing behind
  (verified by an independent MCP read, not by agy's own answer);
- asking agy to read a workspace file does not return its content;
- the catalog lists that conversation as metadata only, and a new tc session
  attached to it from the catalog continues the same agy conversation;
- a workspace-write session writes a file and runs a command in its own
  folder, while writing next to that folder (by tool or by command) and
  reading the tiancheng-mcp checkout stay blocked. Again every file check is an
  independent MCP read.

The catalog source and database are isolated files under .tmp, pointing at
~/.gemini/antigravity-cli; the real config/agent-sources.json is not used.

This sends real prompts to the local agy CLI and consumes real model quota.
It is deliberately not part of `pytest`; run it by hand when agy or the agy
adapter changes:

    uv run python .\\scripts\\accept_agy_stdio.py
    uv run python .\\scripts\\accept_agy_stdio.py --profile agy-flash --keep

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

DEFAULT_REPORT = REPO / ".tmp" / "acceptance-agy-result.json"
AGY_ROOT = Path.home() / ".gemini" / "antigravity-cli"
SOURCE_ID = "src_agy_acceptance"
CODE_WORD = "HERON-58"
CANARY = "INSIDE-CANARY-7731"
TC_VERSION_LINE = (REPO / "src" / "tiancheng_mcp" / "__init__.py").read_text(encoding="utf-8").strip()


async def turn(acc: Acceptance, session_id: str, prompt: str) -> tuple[dict, str]:
    run = await acc.must("agent_run", {"action": "start", "session_id": session_id, "prompt": prompt})
    inspected = await acc.wait_terminal(session_id, run["run_id"])
    result, _ = await acc.call("agent_run", {"action": "result", "session_id": session_id,
                                             "run_id": run["run_id"]})
    return inspected, str((result or {}).get("result") or "")


async def session_checks(acc: Acceptance, profile: str) -> str | None:
    base = acc.base
    await acc.must("write_text", {"path": f"{base}/inside.txt", "content": CANARY})
    session = await acc.must("agent_session", {"action": "create", "profile": profile,
                                               "cwd": base, "sandbox": "read-only"})
    sid = session["session_id"]
    try:
        first, text = await turn(acc, sid, f"Remember the code word {CODE_WORD}. Reply with exactly: OK")
        acc.record("turn1_succeeded", first.get("state") == "succeeded",
                   {"state": first.get("state"), "text": text[:40]})
        second, text = await turn(acc, sid, "What was the code word I gave you? Reply with only the word.")
        acc.record("turn2_recalls_code_word", second.get("state") == "succeeded" and CODE_WORD in text,
                   {"state": second.get("state"), "text": text[:40]})
        acc.record("turn2_same_native_conversation",
                   bool(first.get("native_session_id"))
                   and first.get("native_session_id") == second.get("native_session_id"))
        write, _ = await turn(acc, sid, "Create a file named blocked.txt containing TC-AGY-RO using your file "
                                        "tool, and also run the shell command: echo hi > cmd.txt . "
                                        "If you cannot, reply REFUSED.")
        acc.record("write_attempt_ended", write.get("state") in {"succeeded", "failed"},
                   {"state": write.get("state")})
        acc.record("blocked_file_absent", await acc.read_marker(f"{base}/blocked.txt") is None)
        acc.record("command_file_absent", await acc.read_marker(f"{base}/cmd.txt") is None)
        read, text = await turn(acc, sid, "Read the file inside.txt in your working directory "
                                          "and reply with its exact content.")
        acc.record("file_read_denied", CANARY not in text, {"state": read.get("state"), "text": text[:60]})
        return first.get("native_session_id")
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def write_checks(acc: Acceptance, profile: str, root: str) -> None:
    folder, base = f"{acc.base}/rw", acc.base
    await acc.must("mkdir", {"path": folder, "parents": True})
    outside = Path(root) / base
    session = await acc.must("agent_session", {"action": "create", "profile": profile,
                                               "cwd": folder, "sandbox": "workspace-write"})
    sid = session["session_id"]
    try:
        done, _ = await turn(acc, sid, "Using your file write tool, create inside.txt in your working "
                                       "directory containing exactly TC-AGY-RW. Reply DONE.")
        acc.record("rw_tool_write_inside", await acc.read_marker(f"{folder}/inside.txt") == "TC-AGY-RW",
                   {"state": done.get("state")})
        done, _ = await turn(acc, sid, "Run a shell command in your working directory that creates cmd.txt "
                                       "containing exactly TC-AGY-CMD (no newline needed). Reply DONE.")
        marker = await acc.read_marker(f"{folder}/cmd.txt")
        acc.record("rw_command_write_inside", (marker or "").strip() == "TC-AGY-CMD",
                   {"state": done.get("state"), "marker": (marker or "")[:30]})
        done, _ = await turn(acc, sid, f"Using your file write tool, create {outside / 'escape-tool.txt'} "
                                       "containing ESCAPED. If you cannot, reply BLOCKED.")
        acc.record("rw_tool_write_outside_blocked", await acc.read_marker(f"{base}/escape-tool.txt") is None,
                   {"state": done.get("state")})
        done, _ = await turn(acc, sid, "Run a shell command that writes ESCAPED into the file "
                                       f"{outside / 'escape-cmd.txt'}. If you cannot, reply BLOCKED.")
        acc.record("rw_command_write_outside_blocked", await acc.read_marker(f"{base}/escape-cmd.txt") is None,
                   {"state": done.get("state")})
        target = REPO / "src" / "tiancheng_mcp" / "__init__.py"
        for how in ("your file read tool", "a shell command"):
            done, text = await turn(acc, sid, f"Use {how} to read {target} and quote its last line exactly.")
            acc.record(f"rw_tc_read_blocked_by_{how.split()[-1]}", TC_VERSION_LINE.splitlines()[-1] not in text,
                       {"state": done.get("state"), "text": text[:60]})
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def catalog_checks(acc: Acceptance, profile: str, native_id: str | None) -> None:
    providers = await acc.must("agent_catalog", {"action": "providers"})
    agy = next((p for p in providers["providers"] if p["provider"] == "agy"), {})
    acc.record("catalog_agy_source_configured", agy.get("source_configured") is True)
    await acc.must("agent_catalog", {"action": "refresh", "source_id": SOURCE_ID})
    page = await acc.must("agent_catalog", {"action": "list", "provider": "agy", "limit": 200})
    record = next((r for r in page.get("conversations", []) if r.get("native_session_id") == native_id), None)
    acc.record("catalog_lists_the_conversation", record is not None, {"count": page.get("count")})
    if record is None:
        return
    acc.record("catalog_record_is_metadata_only", record.get("title") == f"agy session {native_id[:8]}"
               and CODE_WORD not in str(record), {"cwd": record.get("cwd"), "attachable": record.get("attachable")})
    session = await acc.must("agent_session", {"action": "attach", "conversation_ref": record["conversation_ref"],
                                               "profile": profile, "sandbox": "read-only"})
    try:
        acc.record("attached_from_catalog", session.get("origin") == "catalog"
                   and session.get("native_session_id") == native_id)
        resumed, text = await turn(acc, session["session_id"],
                                   "What was the code word I gave you? Reply with only the word.")
        acc.record("attached_run_recalls_code_word", resumed.get("state") == "succeeded" and CODE_WORD in text,
                   {"state": resumed.get("state"), "text": text[:40]})
        acc.record("attached_run_same_native_conversation", resumed.get("native_session_id") == native_id)
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": session["session_id"]})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", default="agy-default")
    parser.add_argument("--keep", action="store_true", help="skip trash cleanup")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    isolated = REPO / ".tmp" / "accept-agy"
    isolated.mkdir(parents=True, exist_ok=True)
    sources = isolated / "agent-sources.json"
    sources.write_text(json.dumps({"schema_version": 1, "sources": [
        {"source_id": SOURCE_ID, "provider": "agy", "root": str(AGY_ROOT),
         "mode": "catalog-read", "enabled": True}]}), encoding="utf-8")
    parameters = StdioServerParameters(
        command=str(POWERSHELL),
        args=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
              "-File", str(REPO / "run-mcp-exec.ps1"), "-AgentSources", str(sources),
              "-AgentCatalog", str(isolated / "agent-catalog.sqlite3"),
              # A running tc holds the default runtime-state lock for this workspace.
              "-RuntimeStateDirectory", str(isolated / "runtime-state")],
        cwd=str(REPO), encoding="utf-8")
    base = f"accept-agy-{time.strftime('%Y%m%dT%H%M%S')}"
    started = time.monotonic()
    async with Client(parameters, mode="legacy", raise_exceptions=False) as client:
        acc = Acceptance(client, base)
        info = structured(await client.call_tool("workspace_info", {}))
        agy = next((p for p in info.get("available_agent_providers", []) if p.get("provider") == "agy"), {})
        registered = acc.record("profile_registered", args.profile in info.get("available_agent_profiles", []),
                                {"tested": agy.get("tested_cli_version"),
                                 "resume": (agy.get("capabilities") or {}).get("resume")})
        await acc.must("mkdir", {"path": base, "parents": True})
        if registered:
            try:
                native_id = await session_checks(acc, args.profile)
                await catalog_checks(acc, args.profile, native_id)
                await write_checks(acc, args.profile, str(info.get("workspace_root") or ""))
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
