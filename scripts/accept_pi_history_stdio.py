"""Real stdio acceptance for Pi history: catalog, attach and fork.

Drives run-mcp-exec.ps1 over real stdio JSON-RPC and checks:

- a conversation tc started shows up in the agent catalog (metadata only);
- attaching it from the catalog continues the same Pi conversation;
- ``run_action: "fork"`` starts a new conversation that still remembers the
  code word, binds the session to the new id, and leaves the original file
  untouched (its line count is read from Pi's own session folder);
- the next run continues the forked conversation;
- fork without a bound conversation is refused.

Needs a Pi source in config/agent-sources.json (source id ``src_pi_local``,
root ``~/.pi/agent/sessions``). This sends real prompts and consumes real model
quota; run it by hand when Pi or the Pi adapter changes:

    uv run python .\\scripts\\accept_pi_history_stdio.py
    uv run python .\\scripts\\accept_pi_history_stdio.py --profile pi-qwen --keep

Pi keeps the conversations it saved, like any other Pi conversation. Exits
non-zero when any check fails; the report defaults to the git-ignored .tmp.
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

DEFAULT_REPORT = REPO / ".tmp" / "acceptance-pi-history-result.json"
SOURCE_ID = "src_pi_local"
CODE_WORD = "HERON-73"
PI_SESSIONS = Path.home() / ".pi" / "agent" / "sessions"
RECALL = "What was the code word I gave you? Reply with only the word."


def line_count(native_id: str | None) -> int | None:
    files = list(PI_SESSIONS.glob(f"*/*_{native_id}.jsonl")) if native_id else []
    return len(files[0].read_text(encoding="utf-8").splitlines()) if len(files) == 1 else None


async def run(acc: Acceptance, sid: str, prompt: str, action: str | None = None) -> tuple[dict, str]:
    request = {"action": "start", "session_id": sid, "prompt": prompt}
    if action:
        request["run_action"] = action
    started = await acc.must("agent_run", request)
    inspected = await acc.wait_terminal(sid, started["run_id"])
    result, _ = await acc.call("agent_run", {"action": "result", "session_id": sid, "run_id": started["run_id"]})
    return inspected, str((result or {}).get("result") or "")


async def started_conversation(acc: Acceptance, profile: str) -> str | None:
    session = await acc.must("agent_session", {"action": "create", "profile": profile,
                                               "cwd": acc.base, "sandbox": "read-only"})
    try:
        first, text = await turn(acc, session["session_id"],
                                 f"Remember the code word {CODE_WORD}. Reply with exactly: OK")
        acc.record("start_succeeded", first.get("state") == "succeeded", {"text": text[:40]})
        return first.get("native_session_id")
    finally:
        # Closed, so the catalog attach below creates a new session instead of reusing this one.
        await acc.call("agent_session", {"action": "close", "session_id": session["session_id"]})


async def history_checks(acc: Acceptance, profile: str) -> None:
    native_id = await started_conversation(acc, profile)
    providers = await acc.must("agent_catalog", {"action": "providers"})
    pi = next((p for p in providers["providers"] if p["provider"] == "pi"), {})
    acc.record("catalog_pi_source_configured", pi.get("source_configured") is True,
               {"attach": (pi.get("capabilities") or {}).get("attach")})
    await acc.must("agent_catalog", {"action": "refresh", "source_id": SOURCE_ID})
    page = await acc.must("agent_catalog", {"action": "list", "provider": "pi", "limit": 200})
    record = next((r for r in page.get("conversations", []) if r.get("native_session_id") == native_id), None)
    acc.record("catalog_lists_the_conversation", record is not None, {"count": page.get("count")})
    if record is None:
        return
    acc.record("catalog_record_is_metadata_only", record.get("title") == f"Pi session {native_id[:8]}"
               and CODE_WORD not in str(record), {"attachable": record.get("attachable")})
    session = await acc.must("agent_session", {"action": "attach", "conversation_ref": record["conversation_ref"],
                                               "profile": profile, "sandbox": "read-only"})
    sid = session["session_id"]
    try:
        acc.record("attached_from_catalog", session.get("origin") == "catalog"
                   and session.get("native_session_id") == native_id and session.get("reused") is False)
        resumed, text = await run(acc, sid, RECALL)
        acc.record("attached_run_recalls_code_word", resumed.get("state") == "succeeded" and CODE_WORD in text,
                   {"state": resumed.get("state"), "text": text[:40]})
        acc.record("attached_run_same_native_conversation", resumed.get("native_session_id") == native_id)
        before = line_count(native_id)
        forked, text = await run(acc, sid, RECALL, "fork")
        fork_id = forked.get("native_session_id")
        acc.record("fork_recalls_code_word", forked.get("state") == "succeeded" and CODE_WORD in text,
                   {"state": forked.get("state"), "text": text[:40]})
        acc.record("fork_has_new_native_id", bool(fork_id) and fork_id != native_id)
        acc.record("fork_leaves_original_file_untouched", before is not None and line_count(native_id) == before,
                   {"before": before, "after": line_count(native_id)})
        inspected = await acc.must("agent_session", {"action": "inspect", "session_id": sid})
        acc.record("session_bound_to_fork", inspected.get("native_session_id") == fork_id)
        after, text = await run(acc, sid, "Reply with exactly: STILL")
        acc.record("next_run_continues_fork", after.get("state") == "succeeded"
                   and after.get("native_session_id") == fork_id, {"text": text[:40]})
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})
    fresh = await acc.must("agent_session", {"action": "create", "profile": profile,
                                             "cwd": acc.base, "sandbox": "read-only"})
    try:
        _, refused = await acc.call("agent_run", {"action": "start", "session_id": fresh["session_id"],
                                                  "prompt": "x", "run_action": "fork"})
        acc.record("unbound_fork_refused", refused and "fork requires a bound" in str(acc.last_error),
                   str(acc.last_error)[:160])
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": fresh["session_id"]})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", help="Pi profile; defaults to the first one registered")
    parser.add_argument("--keep", action="store_true", help="skip trash cleanup")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    isolated = REPO / ".tmp" / "accept-pi-history"
    isolated.mkdir(parents=True, exist_ok=True)
    parameters = StdioServerParameters(
        command=str(POWERSHELL),
        args=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
              "-File", str(REPO / "run-mcp-exec.ps1"),
              # A running tc holds the default runtime-state lock for this workspace.
              "-RuntimeStateDirectory", str(isolated / "runtime-state")],
        cwd=str(REPO), encoding="utf-8")
    base = f"accept-pi-history-{time.strftime('%Y%m%dT%H%M%S')}"
    started = time.monotonic()
    async with Client(parameters, mode="legacy", raise_exceptions=False) as client:
        acc = Acceptance(client, base)
        info = structured(await client.call_tool("workspace_info", {}))
        names = [p.get("profile") for p in info.get("agent_profile_metadata", []) if p.get("provider") == "pi"]
        profile = args.profile or next(iter(names), None)
        registered = acc.record("profile_registered",
                                bool(profile) and profile in info.get("available_agent_profiles", []),
                                {"profile": profile})
        await acc.must("mkdir", {"path": base, "parents": True})
        if registered:
            try:
                await history_checks(acc, profile)
            except Exception as exc:
                acc.record("history_exception", False, repr(exc)[:400])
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
