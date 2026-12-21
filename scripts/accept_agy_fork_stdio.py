"""Real stdio acceptance for agy fork and per-command records.

Drives run-mcp-exec.ps1 over real stdio JSON-RPC and checks:

- ``run_action: "fork"`` copies the bound agy conversation (through agy's own
  ACP ``session/fork``) and runs the turn on the copy: the copy remembers the
  code word, has a new native id, and the session binds to it;
- the next run continues the copy;
- the original does not see what was said in the copy (attached from the
  catalog and asked);
- fork without a bound conversation is refused;
- a workspace-write run records each ``run_command`` with its command text
  and exit code (one success, one deliberate failure), without its output.

Uses its own catalog source and catalog file under .tmp (like
accept_agy_stdio.py) for the original-untouched check. Sends real prompts and consumes real quota;
run it by hand when agy or the agy adapter changes:

    uv run python .\\scripts\\accept_agy_fork_stdio.py
    uv run python .\\scripts\\accept_agy_fork_stdio.py --profile agy-default --keep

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
from accept_agy_stdio import AGY_ROOT, SOURCE_ID, turn
from accept_claude_commands_stdio import all_events

DEFAULT_REPORT = REPO / ".tmp" / "acceptance-agy-fork-result.json"
CODE_WORD = "OSPREY-41"
BRANCH_WORD = "FINCH-88"
MARKER = "TC-AGY-AUDIT-7"


async def run(acc: Acceptance, sid: str, prompt: str, action: str | None = None) -> tuple[dict, str]:
    request = {"action": "start", "session_id": sid, "prompt": prompt}
    if action:
        request["run_action"] = action
    started = await acc.must("agent_run", request)
    inspected = await acc.wait_terminal(sid, started["run_id"])
    result, _ = await acc.call("agent_run", {"action": "result", "session_id": sid, "run_id": started["run_id"]})
    return inspected, str((result or {}).get("result") or "")


async def original_untouched(acc: Acceptance, profile: str, native_id: str) -> None:
    await acc.must("agent_catalog", {"action": "refresh", "source_id": SOURCE_ID})
    page = await acc.must("agent_catalog", {"action": "list", "provider": "agy", "limit": 200})
    record = next((r for r in page.get("conversations", []) if r.get("native_session_id") == native_id), None)
    if not acc.record("catalog_lists_the_original", record is not None, {"count": page.get("count")}):
        return
    session = await acc.must("agent_session", {"action": "attach", "conversation_ref": record["conversation_ref"],
                                               "profile": profile, "sandbox": "read-only"})
    try:
        asked, text = await run(acc, session["session_id"],
                                "Did I give you a second code word after the first one? If yes reply with it, "
                                "otherwise reply exactly: NONE")
        acc.record("original_does_not_see_the_fork", asked.get("state") == "succeeded"
                   and BRANCH_WORD not in text and asked.get("native_session_id") == native_id,
                   {"state": asked.get("state"), "text": text[:60]})
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": session["session_id"]})


async def fork_checks(acc: Acceptance, profile: str) -> None:
    session = await acc.must("agent_session", {"action": "create", "profile": profile,
                                               "cwd": acc.base, "sandbox": "read-only"})
    sid = session["session_id"]
    try:
        _, refused = await acc.call("agent_run", {"action": "start", "session_id": sid,
                                                  "prompt": "x", "run_action": "fork"})
        acc.record("unbound_fork_refused", refused and "fork requires a bound" in str(acc.last_error),
                   str(acc.last_error)[:160])
        first, text = await turn(acc, sid, f"Remember the code word {CODE_WORD}. Reply with exactly: OK")
        native_id = first.get("native_session_id")
        acc.record("first_turn_succeeded", first.get("state") == "succeeded" and bool(native_id),
                   {"text": text[:40]})
        forked, text = await run(acc, sid, f"Also remember a second code word {BRANCH_WORD}. "
                                           "Reply with only the first code word.", "fork")
        fork_id = forked.get("native_session_id")
        acc.record("fork_recalls_code_word", forked.get("state") == "succeeded" and CODE_WORD in text,
                   {"state": forked.get("state"), "text": text[:40], "error": forked.get("error_summary")})
        acc.record("fork_has_new_native_id", bool(fork_id) and fork_id != native_id)
        inspected = await acc.must("agent_session", {"action": "inspect", "session_id": sid})
        acc.record("session_bound_to_fork", inspected.get("native_session_id") == fork_id)
        after, text = await run(acc, sid, "What was the second code word? Reply with only the word.")
        acc.record("next_run_continues_fork", after.get("state") == "succeeded" and BRANCH_WORD in text
                   and after.get("native_session_id") == fork_id, {"text": text[:40]})
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})
    if native_id:
        await original_untouched(acc, profile, native_id)


async def command_checks(acc: Acceptance, profile: str) -> None:
    folder = f"{acc.base}/rw"
    await acc.must("mkdir", {"path": folder, "parents": True})
    session = await acc.must("agent_session", {"action": "create", "profile": profile,
                                               "cwd": folder, "sandbox": "workspace-write"})
    sid = session["session_id"]
    try:
        done, text = await turn(acc, sid, (
            f"Use your run_command tool to run exactly: echo {MARKER} . Then use run_command again to run "
            "a command that fails on purpose: cmd /c exit 3 . Then reply DONE."))
        acc.record("command_run_succeeded", done.get("state") == "succeeded",
                   {"state": done.get("state"), "text": text[:40], "error": done.get("error_summary")})
        events = await all_events(acc, sid, done["run_id"])
        started = [e.get("data") or {} for e in events if e.get("type") == "command_started"]
        completed = [e.get("data") or {} for e in events if e.get("type") == "command_completed"]
        acc.record("started_events_name_commands", any(MARKER in str(d.get("command")) for d in started),
                   [d.get("command") for d in started][:4])
        statuses = [(d.get("status"), d.get("exit_code")) for d in completed]
        acc.record("success_recorded", ("completed", 0) in statuses, statuses)
        acc.record("failure_recorded", any(isinstance(c, int) and c != 0 for _, c in statuses), statuses)
        acc.record("start_and_end_pair_up", {d.get("item_id") for d in started} == {d.get("item_id") for d in completed}
                   and len(started) == len(completed), [d.get("item_id") for d in started])
        acc.record("output_not_in_events", not any(MARKER in json.dumps(e.get("summary")) for e in events
                                                   if e.get("type") == "command_completed"))
        commands = ((done.get("outcomes") or {}).get("commands") or {})
        acc.record("outcomes_count_commands", (commands.get("completed_events") or 0) >= 2
                   and (commands.get("failed_events") or 0) >= 1, commands)
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", help="agy profile; defaults to the first one registered")
    parser.add_argument("--only", choices=("fork", "commands"))
    parser.add_argument("--keep", action="store_true", help="skip trash cleanup")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    isolated = REPO / ".tmp" / "accept-agy-fork"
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
    base = f"accept-agy-fork-{time.strftime('%Y%m%dT%H%M%S')}"
    started = time.monotonic()
    async with Client(parameters, mode="legacy", raise_exceptions=False) as client:
        acc = Acceptance(client, base)
        info = structured(await client.call_tool("workspace_info", {}))
        names = [p.get("profile") for p in info.get("agent_profile_metadata", []) if p.get("provider") == "agy"]
        profile = args.profile or next(iter(names), None)
        registered = acc.record("profile_registered",
                                bool(profile) and profile in info.get("available_agent_profiles", []),
                                {"profile": profile})
        await acc.must("mkdir", {"path": base, "parents": True})
        for name, checks in (("fork", fork_checks), ("commands", command_checks)):
            if not registered or args.only not in (None, name):
                continue
            try:
                await checks(acc, profile)
            except Exception as exc:
                acc.record(f"{name}_exception", False, repr(exc)[:400])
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
