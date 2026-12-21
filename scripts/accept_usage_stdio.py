"""Real stdio acceptance for unified token usage (Codex, Claude Code, Pi, agy).

Drives run-mcp-exec.ps1 over real stdio JSON-RPC. For each provider's first
registered profile, two read-only runs in one session; each run's ``usage``
must be present and self-consistent:

- the source names that provider's native report;
- ``input_tokens`` >= cache reads + cache writes, ``output_tokens`` >= reasoning;
- the model is named (Codex's from its own session file's ``turn_context``;
  agy names it only for an explicit ``--model``, so its session sets one);
- ``agent_run inspect`` and ``result`` agree.

Whether the second run hits the cache is up to the upstream service: it is
recorded, not required.

Sends real prompts and consumes real model quota; run it by hand when a CLI
or the usage parsing changes:

    uv run python .\\scripts\\accept_usage_stdio.py
    uv run python .\\scripts\\accept_usage_stdio.py --only agy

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

DEFAULT_REPORT = REPO / ".tmp" / "acceptance-usage-result.json"
PROVIDERS = ("codex", "claude-code", "pi", "agy")
SOURCES = {"codex": "codex:", "claude-code": "claude:", "pi": "pi:", "agy": "agy:"}
# agy names the model in its init event only when --model is given.
SESSION_OPTIONS = {"agy": {"model": "gemini-4-neon-low"}}


async def run(acc: Acceptance, sid: str, prompt: str) -> tuple[dict, dict]:
    started = await acc.must("agent_run", {"action": "start", "session_id": sid, "prompt": prompt})
    inspected = await acc.wait_terminal(sid, started["run_id"])
    result = await acc.must("agent_run", {"action": "result", "session_id": sid, "run_id": started["run_id"]})
    return inspected, result


def consistent(usage: dict) -> bool:
    def n(key):
        return usage.get(key) or 0
    return (isinstance(usage.get("input_tokens"), int) and isinstance(usage.get("output_tokens"), int)
            and usage["input_tokens"] >= n("cache_read_tokens") + n("cache_write_tokens")
            and usage["output_tokens"] >= n("reasoning_tokens"))


async def provider_checks(acc: Acceptance, provider: str, profile: str) -> None:
    request = {"action": "create", "profile": profile, "cwd": acc.base, "sandbox": "read-only"}
    if provider in SESSION_OPTIONS:
        request["options"] = SESSION_OPTIONS[provider]
    session = await acc.must("agent_session", request)
    sid = session["session_id"]
    try:
        for turn, prompt in enumerate(("Remember the code word KESTREL-19. Reply with exactly: OK",
                                       "Reply with exactly: OK"), start=1):
            inspected, result = await run(acc, sid, prompt)
            usage = result.get("usage") or {}
            tag = f"{provider}_turn{turn}"
            acc.record(f"{tag}_succeeded", inspected.get("state") == "succeeded", inspected.get("state"))
            acc.record(f"{tag}_usage_reported", bool(usage)
                       and str(usage.get("source", "")).startswith(SOURCES[provider]), usage)
            acc.record(f"{tag}_usage_consistent", consistent(usage))
            acc.record(f"{tag}_model_named", bool(usage.get("model")), usage.get("model"))
            acc.record(f"{tag}_inspect_matches_result", inspected.get("usage") == result.get("usage"))
            if turn == 2:
                rate = (usage.get("cache_read_tokens") or 0) / usage["input_tokens"] if usage.get("input_tokens") else None
                acc.record(f"{provider}_turn2_cache_hit_rate_recorded", True,
                           None if rate is None else round(rate, 3))
    finally:
        await acc.call("agent_session", {"action": "close", "session_id": sid})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=PROVIDERS)
    parser.add_argument("--keep", action="store_true", help="skip trash cleanup")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    isolated = REPO / ".tmp" / "accept-usage"
    isolated.mkdir(parents=True, exist_ok=True)
    parameters = StdioServerParameters(
        command=str(POWERSHELL),
        args=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
              "-File", str(REPO / "run-mcp-exec.ps1"),
              # A running tc holds the default runtime-state lock for this workspace.
              "-RuntimeStateDirectory", str(isolated / "runtime-state")],
        cwd=str(REPO), encoding="utf-8")
    base = f"accept-usage-{time.strftime('%Y%m%dT%H%M%S')}"
    started = time.monotonic()
    async with Client(parameters, mode="legacy", raise_exceptions=False) as client:
        acc = Acceptance(client, base)
        info = structured(await client.call_tool("workspace_info", {}))
        await acc.must("mkdir", {"path": base, "parents": True})
        for provider in PROVIDERS:
            if args.only and provider != args.only:
                continue
            profile = next((p.get("profile") for p in info.get("agent_profile_metadata", [])
                            if p.get("provider") == provider), None)
            if not acc.record(f"{provider}_profile_registered", bool(profile), profile):
                continue
            try:
                await provider_checks(acc, provider, profile)
            except Exception as exc:
                acc.record(f"{provider}_exception", False, repr(exc)[:400])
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
