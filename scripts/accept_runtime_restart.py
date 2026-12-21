"""Real restart acceptance for durable agent run history.

Starts the real server twice over stdio (run-mcp-exec.ps1) against an isolated
workspace, access policy and profile file under .tmp/, and drives the real
Codex CLI. It proves, end to end:

1. a live run stays readable after an unrelated access rule is hot-reloaded;
2. after a server restart with an extra, unrelated profile, the original
   run_id still returns its result and events, marked historical;
3. the same session continues with a new run on the same native session;
4. tightening the rule covering the session directory rejects the historical
   result with a specific reason code.

It consumes real model quota and is not part of pytest:

    .venv\\Scripts\\python.exe scripts\\accept_runtime_restart.py

Isolation: the launcher written to .tmp/accept-restart starts from the checked-in
defaults and takes only the interpreter and the environment pass-through policy
(names, not values) from the user's launcher config; tunnel, proxy and any other
local settings are not copied. Every path the server writes or reads policy from
(workspace, access/command policy, agent sources/catalog/profiles, env file,
audit, runtime store, records) points into that directory, which is removed
afterwards unless --keep. The real Codex CLI still runs with the user's own
login, so the run consumes quota.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import time
from pathlib import Path

from mcp import Client, StdioServerParameters

from local_runtime import powershell_path

REPO = Path(__file__).resolve().parents[1]
POWERSHELL = powershell_path(REPO)
BASE = REPO / ".tmp" / "accept-restart"
DEFAULT_REPORT = REPO / ".tmp" / "accept-runtime-restart.json"
RUN_POLL_TIMEOUT = 300.0
# The only settings taken from the user's launcher config: which Python to run
# and which environment variable names may pass through. No values, no secrets.
LOCAL_KEYS = ("python", "executionEnvironment")


def structured(result: object) -> dict:
    value = getattr(result, "structured_content", None)
    if not isinstance(value, dict):
        raise RuntimeError(f"tool returned no structured content: {result!r}")
    return value


def error_text(result: object) -> str:
    parts = [str(getattr(block, "text", "")) for block in getattr(result, "content", None) or []]
    return " | ".join(p for p in parts if p)[:800] or repr(result)[:800]


class Harness:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.client: Client | None = None
        self.last_error: str | None = None

    def record(self, name: str, ok: bool, detail: object = None) -> bool:
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if detail is None else f" :: {detail}"), flush=True)
        return bool(ok)

    async def call(self, tool: str, args: dict) -> tuple[dict | None, bool]:
        assert self.client is not None
        result = await self.client.call_tool(tool, args)
        if bool(getattr(result, "is_error", False)):
            self.last_error = error_text(result)
            return None, True
        self.last_error = None
        return structured(result), False

    async def must(self, tool: str, args: dict) -> dict:
        payload, failed = await self.call(tool, args)
        if failed or payload is None:
            raise RuntimeError(f"{tool} failed: {self.last_error}")
        return payload

    async def wait_terminal(self, sid: str, rid: str) -> dict:
        deadline = time.monotonic() + RUN_POLL_TIMEOUT
        cursor = 0
        while time.monotonic() < deadline:
            page = await self.must("agent_run", {"action": "events", "session_id": sid, "run_id": rid,
                                                 "after_seq": cursor, "limit": 50, "max_bytes": 16384,
                                                 "wait_ms": 10000})
            cursor = max(cursor, int(page.get("next_seq") or 0))
            if page.get("state") not in {"queued", "running", "starting"}:
                break
        return await self.must("agent_run", {"action": "inspect", "session_id": sid, "run_id": rid})


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def prepare(profile_name: str) -> dict[str, Path]:
    if BASE.exists():
        shutil.rmtree(BASE)
    paths = {name: BASE / name for name in ("workspace", "unrelated", "runtime", "records")}
    # The server creates runtime/records itself with a private ACL; a
    # pre-created directory would inherit a broader one and be refused.
    for name in ("workspace", "unrelated"):
        paths[name].mkdir(parents=True)
    paths["policy"] = BASE / "access-policy.json"
    paths["profiles"] = BASE / "agent-profiles.json"
    paths["launcher"] = BASE / "launcher.json"
    local = json.loads((REPO / "config/launcher.local.json").read_text(encoding="utf-8-sig"))
    defaults = json.loads((REPO / "config/launcher.defaults.json").read_text(encoding="utf-8-sig"))
    launcher = {key: local[key] for key in LOCAL_KEYS if key in local}
    launcher.update(
        workspace=str(paths["workspace"]),
        accessPolicyPath=str(paths["policy"]),
        agentProfilesPath=str(paths["profiles"]),
        commandPolicyPath=str(BASE / "command-policy.json"),
        agentSourcesPath=str(BASE / "agent-sources.json"),
        agentCatalogPath=str(BASE / "agent-catalog.sqlite3"),
        envFile=str(BASE / "absent.env"),
        auditDir=str(BASE / "audit"),
        runtimeStateDirectory=str(paths["runtime"]),
        observability={**defaults.get("observability", {}), "storageRoot": str(paths["records"])},
        persistence={**defaults.get("persistence", {}), "enabled": True},
    )
    write_json(paths["launcher"], launcher)
    write_json(paths["policy"], {"rules": [policy_rule(paths["workspace"], "full")]})
    profiles = json.loads((REPO / "config/agent-profiles.json").read_text(encoding="utf-8-sig"))
    write_json(paths["profiles"], profiles)
    return paths


def policy_rule(path: Path, mode: str) -> dict:
    return {"path": str(path), "mode": mode, "require_approval": False, "enabled": True, "allow_exec": True}


def parameters(launcher: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=str(POWERSHELL),
        args=["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
              str(REPO / "run-mcp-exec.ps1"), "-ConfigPath", str(launcher), "-AllowPolicyHotReload"],
        cwd=str(REPO), encoding="utf-8")


async def first_server(h: Harness, paths: dict[str, Path], profile: str) -> dict:
    print("\n=== server 1: live run + unrelated hot reload ===", flush=True)
    info = await h.must("workspace_info", {})
    health = info.get("runtime_state") or info.get("runtime_state_health") or {}
    h.record("persistence_enabled", bool(health.get("enabled")), {k: health.get(k) for k in ("enabled", "available")})
    await h.must("mkdir", {"path": "proj", "parents": True})
    session = await h.must("agent_session", {"action": "create", "profile": profile, "cwd": "proj",
                                             "sandbox": "workspace-write"})
    sid = session["session_id"]
    token = "TC-RESTART-ONE"
    run = await h.must("agent_run", {"action": "start", "session_id": sid, "prompt": (
        "Create a file named step1.txt in the current working directory. "
        f"Its entire content must be exactly this one line: {token}\n"
        "Create no other file. Reply with exactly DONE-ONE when the file exists.")})
    rid = run["run_id"]
    write_json(paths["policy"], {"rules": [policy_rule(paths["workspace"], "full"),
                                          policy_rule(paths["unrelated"], "read")]})
    reloaded, failed = await h.call("access_policy_reload", {})
    h.record("unrelated_rule_hot_reloaded", not failed, h.last_error if failed else reloaded.get("rule_count"))
    live, failed = await h.call("agent_run", {"action": "inspect", "session_id": sid, "run_id": rid})
    h.record("live_run_readable_after_unrelated_reload", not failed, h.last_error if failed else live.get("state"))
    final = await h.wait_terminal(sid, rid)
    h.record("run1_succeeded", final.get("state") == "succeeded", final.get("state"))
    result = await h.must("agent_run", {"action": "result", "session_id": sid, "run_id": rid, "max_bytes": 4096})
    text = await h.must("read_text", {"path": "proj/step1.txt"})
    h.record("run1_file_verified", (text.get("content") or "").strip() == token)
    return {"session_id": sid, "run_id": rid, "result": result.get("result"),
            "native_session_id": final.get("native_session_id"), "next_seq": final.get("next_seq")}


async def second_server(h: Harness, paths: dict[str, Path], first: dict) -> None:
    print("\n=== server 2: restart with extra profile ===", flush=True)
    sid, rid = first["session_id"], first["run_id"]
    info = await h.must("workspace_info", {})
    h.record("extra_profile_registered", "accept-extra" in info.get("available_agent_profiles", []))
    result, failed = await h.call("agent_run", {"action": "result", "session_id": sid, "run_id": rid,
                                                "max_bytes": 4096})
    h.record("original_run_id_after_restart", not failed and result.get("result") == first["result"],
             h.last_error if failed else {"historical": result.get("historical"), "state": result.get("state")})
    h.record("marked_historical", bool(result and result.get("historical")))
    events, failed = await h.call("agent_run", {"action": "events", "session_id": sid, "run_id": rid,
                                                "after_seq": 0, "limit": 50, "max_bytes": 16384})
    h.record("original_events_after_restart", not failed and bool((events or {}).get("events")),
             h.last_error if failed else len(events.get("events", [])))
    token = "TC-RESTART-TWO"
    run2 = await h.must("agent_run", {"action": "start", "session_id": sid, "prompt": (
        "Create a second file named step2.txt in the same directory. "
        f"Its entire content must be exactly this one line: {token}\n"
        "Reply with exactly DONE-TWO when the file exists.")})
    final2 = await h.wait_terminal(sid, run2["run_id"])
    h.record("continued_run_succeeded", final2.get("state") == "succeeded", final2.get("state"))
    h.record("same_native_session", bool(first["native_session_id"]) and
             final2.get("native_session_id") == first["native_session_id"],
             {"before": first["native_session_id"], "after": final2.get("native_session_id")})
    text = await h.must("read_text", {"path": "proj/step2.txt"})
    h.record("run2_file_verified", (text.get("content") or "").strip() == token)
    print("\n=== tighten the rule covering the session directory ===", flush=True)
    write_json(paths["policy"], {"rules": [policy_rule(paths["workspace"], "full"),
                                          policy_rule(paths["unrelated"], "read"),
                                          policy_rule(paths["workspace"] / "proj", "read")]})
    await h.must("access_policy_reload", {})
    _, failed = await h.call("agent_run", {"action": "result", "session_id": sid, "run_id": rid, "max_bytes": 4096})
    h.record("tightened_rule_rejects_with_reason", failed and "reason=authority_rule_changed" in (h.last_error or ""),
             h.last_error)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", default="codex-default")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    args = parser.parse_args()
    paths = prepare(args.profile)
    h = Harness()
    started = time.monotonic()
    first: dict | None = None
    try:
        async with Client(parameters(paths["launcher"]), mode="legacy", raise_exceptions=False) as client:
            h.client = client
            try:
                first = await first_server(h, paths, args.profile)
            except Exception as exc:
                h.record("server1_exception", False, repr(exc)[:600])
        h.client = None
        if first is not None:
            profiles = json.loads(paths["profiles"].read_text(encoding="utf-8"))
            profiles["profiles"].append({"name": "accept-extra", "provider": "codex",
                                         "provider_profile": "accept-extra", "auth": {"mode": "existing-login"}})
            write_json(paths["profiles"], profiles)
            async with Client(parameters(paths["launcher"]), mode="legacy", raise_exceptions=False) as client:
                h.client = client
                try:
                    await second_server(h, paths, first)
                except Exception as exc:
                    h.record("server2_exception", False, repr(exc)[:600])
    finally:
        if not args.keep:
            shutil.rmtree(BASE, ignore_errors=True)
    failed = [c for c in h.checks if not c["ok"]]
    print(f"\n=== summary === {len(h.checks) - len(failed)}/{len(h.checks)} passed "
          f"in {time.monotonic() - started:.1f}s", flush=True)
    write_json(Path(args.report), {"first": first, "checks": h.checks})
    print(f"report: {args.report}", flush=True)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
