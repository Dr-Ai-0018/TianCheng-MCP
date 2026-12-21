"""Real stdio acceptance for Claude Code and agy model / reasoning effort options.

Drives run-mcp-exec.ps1 over real stdio JSON-RPC. For each provider:

- a session created with ``options: {model, reasoning_effort: low}`` runs on that
  model; the model is read from the CLI's own init event (recorded by tc as
  ``thread_started.data.model``), not from the model's own words;
- a run override changes the model (agy) or the effort (both), and the next run
  without an override is back on the session defaults;
- Claude's effort is read from its own session file
  (``message.output_config.effort`` on the records that run added);
- an effort level the CLI lacks and an unknown option field are refused;
- agy refuses a model id whose level disagrees with ``--effort``, and tc
  passes that refusal back as a failed run.

Sends real prompts and consumes real model quota; run it by hand when either
adapter changes:

    uv run python .\\scripts\\accept_model_effort_stdio.py
    uv run python .\\scripts\\accept_model_effort_stdio.py --only claude

Exits non-zero when any check fails; the report defaults to the git-ignored .tmp.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from mcp import Client, StdioServerParameters

from accept_agent_stdio import POWERSHELL, REPO, Acceptance

DEFAULT_REPORT = REPO / ".tmp" / "acceptance-model-effort-result.json"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
PROMPT = "Reply with exactly: OK"


def claude_lines(native_id: str | None) -> list[str]:
    files = list(CLAUDE_PROJECTS.glob(f"*/{native_id}.jsonl")) if native_id else []
    return files[0].read_text(encoding="utf-8").splitlines() if len(files) == 1 else []


def claude_efforts(lines: list[str]) -> set[str]:
    found: set[str] = set()
    for line in lines:
        try:
            message = json.loads(line).get("message")
        except (json.JSONDecodeError, AttributeError):
            continue
        effort = ((message or {}).get("output_config") or {}).get("effort") if isinstance(message, dict) else None
        if isinstance(effort, str):
            found.add(effort)
    return found


async def run(acc: Acceptance, sid: str, options: dict | None = None) -> tuple[dict, str, str | None]:
    request = {"action": "start", "session_id": sid, "prompt": PROMPT}
    if options is not None:
        request["options"] = options
    started = await acc.must("agent_run", request)
    inspected = await acc.wait_terminal(sid, started["run_id"])
    result, _ = await acc.call("agent_run", {"action": "result", "session_id": sid, "run_id": started["run_id"]})
    page = await acc.must("agent_run", {"action": "events", "session_id": sid, "run_id": started["run_id"],
                                        "after_seq": 0, "limit": 100, "max_bytes": 65536})
    model = next((e.get("data", {}).get("model") for e in page.get("events", [])
                  if e.get("type") == "thread_started"), None)
    return inspected, str((result or {}).get("result") or ""), model


async def provider_checks(acc: Acceptance, name: str, profile: str, model: str, other: str,
                          matches) -> None:
    session = await acc.must("agent_session", {
        "action": "create", "profile": profile, "cwd": acc.base, "sandbox": "read-only",
        "options": {"model": model, "reasoning_effort": "low"}})
    sid = session["session_id"]
    try:
        acc.record(f"{name}_session_keeps_defaults",
                   session.get("options") == {"model": model, "reasoning_effort": "low"},
                   session.get("options"))
        first, text, seen = await run(acc, sid)
        acc.record(f"{name}_default_model_used", first.get("state") == "succeeded" and matches(seen, model),
                   {"state": first.get("state"), "model": seen, "text": text[:20]})
        native = first.get("native_session_id")
        before = len(claude_lines(native))
        if name == "claude":
            acc.record("claude_default_effort_recorded", "low" in claude_efforts(claude_lines(native)),
                       sorted(claude_efforts(claude_lines(native))))
        override, _, seen = await run(acc, sid, {"model": other, "reasoning_effort": "high"})
        acc.record(f"{name}_override_model_used", override.get("state") == "succeeded" and matches(seen, other),
                   {"state": override.get("state"), "model": seen})
        if name == "claude":
            added = claude_lines(native)[before:]
            acc.record("claude_override_effort_recorded", "high" in claude_efforts(added),
                       sorted(claude_efforts(added)))
        back, _, seen = await run(acc, sid)
        acc.record(f"{name}_next_run_back_on_defaults", back.get("state") == "succeeded" and matches(seen, model),
                   {"model": seen})
        acc.record(f"{name}_same_conversation", back.get("native_session_id") == native)
        if name == "agy":
            # agy's own rule: a model id that names a level must agree with --effort.
            clash, _, _ = await run(acc, sid, {"reasoning_effort": "high"})
            acc.record("agy_level_conflict_reported_by_agy", clash.get("state") == "failed"
                       and "conflicts with --effort" in json.dumps(clash), str(clash.get("error_summary"))[:160])
        _, refused = await acc.call("agent_run", {"action": "start", "session_id": sid, "prompt": "x",
                                                  "options": {"reasoning_effort": "minimal"}})
        acc.record(f"{name}_unknown_effort_refused", refused and "must be one of" in str(acc.last_error),
                   str(acc.last_error)[:120])
        _, refused = await acc.call("agent_run", {"action": "start", "session_id": sid, "prompt": "x",
                                                  "options": {"route": "x"}})
        acc.record(f"{name}_unknown_field_refused", refused and "Unknown" in str(acc.last_error),
                   str(acc.last_error)[:120])
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=("claude", "agy"))
    parser.add_argument("--claude-profile", default="claude-default")
    parser.add_argument("--claude-model", default="haiku", help="alias or full name")
    parser.add_argument("--claude-other", default="sonnet")
    parser.add_argument("--agy-profile", default="agy-default")
    parser.add_argument("--agy-model", default="gemini-4-neon-low")
    # A base name: agy picks the level from --effort (a "-medium" id would clash with high).
    parser.add_argument("--agy-other", default="gemini-4-neon")
    parser.add_argument("--keep", action="store_true", help="skip trash cleanup")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    isolated = REPO / ".tmp" / "accept-model-effort"
    isolated.mkdir(parents=True, exist_ok=True)
    parameters = StdioServerParameters(
        command=str(POWERSHELL),
        args=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
              "-File", str(REPO / "run-mcp-exec.ps1"),
              # A running tc holds the default runtime-state lock for this workspace.
              "-RuntimeStateDirectory", str(isolated / "runtime-state")],
        cwd=str(REPO), encoding="utf-8")
    base = f"accept-model-effort-{time.strftime('%Y%m%dT%H%M%S')}"
    started = time.monotonic()
    # Claude reports the full name for an alias (haiku -> claude-haiku-...).
    providers = {
        "claude": (args.claude_profile, args.claude_model, args.claude_other,
                   lambda seen, wanted: isinstance(seen, str) and wanted in seen),
        "agy": (args.agy_profile, args.agy_model, args.agy_other, lambda seen, wanted: seen == wanted),
    }
    async with Client(parameters, mode="legacy", raise_exceptions=False) as client:
        acc = Acceptance(client, base)
        await acc.must("mkdir", {"path": base, "parents": True})
        for name, (profile, model, other, matches) in providers.items():
            if args.only and name != args.only:
                continue
            try:
                await provider_checks(acc, name, profile, model, other, matches)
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
