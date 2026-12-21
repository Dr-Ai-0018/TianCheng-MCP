"""Pi history catalog, attach and fork."""

from __future__ import annotations

import json
import sys
import time
from pathlib import PureWindowsPath

import pytest

from tiancheng_mcp.agent_catalog_metadata import AgentCatalogError
from tiancheng_mcp.agent_sources import AgentSourcePolicy
from tiancheng_mcp.agents import AgentProfileRegistry, load_agent_profile_definitions
from tiancheng_mcp.pi_catalog import HISTORY
from tiancheng_mcp.policy import AccessPolicy
from tiancheng_mcp.service import TianChengService

OLD_ID = "019abcde-1234-7abc-8def-0123456789ab"
FORK_ID = "019abcde-1234-7abc-8def-ffffffffffff"
FILE = f"2026-12-05T10-00-00-000Z_{OLD_ID}.jsonl"


def _header(native_id=OLD_ID, cwd="C:/work", **extra):
    return json.dumps({"type": "session", "version": 3, "id": native_id,
                       "timestamp": "2026-12-05T10:00:00.000Z", "cwd": cwd, **extra})


def _parse(text, name=FILE):
    return HISTORY.parse(f"--C--work--/{name}", text.encode(), updated_at="2026-12-05T11:00:00+00:00",
                         truncated=False)


def test_pi_history_accepts_only_session_files_one_level_down():
    def candidate(relative):
        path = PureWindowsPath(relative)
        return HISTORY.is_candidate(path, [part.casefold() for part in path.parts])

    assert candidate(f"--C--work--\\{FILE}")
    assert not candidate(FILE)
    assert not candidate(f"a\\b\\{FILE}")
    assert not candidate("--C--work--\\notes.jsonl")
    assert not candidate(f"--C--work--\\{FILE.upper()}")


def test_pi_history_reads_header_and_name_but_not_parent():
    parsed = _parse("\n".join([
        _header(parentSession="C:/secret/path.jsonl"),
        json.dumps({"type": "message", "message": {"role": "user", "content": "private"}}),
        json.dumps({"type": "session_info", "name": "Refactor auth"}),
    ]))
    assert parsed.native_session_id == OLD_ID
    assert parsed.cwd == "C:/work"
    assert parsed.created_at == "2026-12-05T10:00:00+00:00"
    assert parsed.title == "Refactor auth"
    assert "secret" not in repr(parsed) and "private" not in repr(parsed)
    cleared = _parse("\n".join([_header(), json.dumps({"type": "session_info", "name": "x"}),
                                json.dumps({"type": "session_info"})]))
    assert cleared.title == f"Pi session {OLD_ID[:8]}"


@pytest.mark.parametrize("text, code", [
    (_header(native_id=FORK_ID), "session_id_mismatch"),
    (json.dumps({"type": "message", "id": OLD_ID}), "missing_session_header"),
    (_header(native_id="../escape"), "missing_session_header"),
])
def test_pi_history_rejects_inconsistent_files(text, code):
    with pytest.raises(AgentCatalogError, match=code):
        _parse(text)


def _profile_file(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps({
        "version": 3, "inherit_defaults": True,
        "profiles": [{"name": "pi-qwen", "provider": "pi",
                      "pi": {"provider": "example-provider", "model": "example-model"},
                      "auth": {"mode": "env", "credential_env": "EXAMPLE_PI_KEY"}}],
    }), encoding="utf-8")
    return path


def test_pi_fork_command_and_unbound_fork(tmp_path):
    registry = AgentProfileRegistry(
        {"pi": ["node", "C:/pi/cli.js"]},
        profile_definitions=load_agent_profile_definitions(_profile_file(tmp_path)).profiles)
    profile = registry.get("pi-qwen")
    forked = registry.build_command(profile, ["node", "C:/pi/cli.js"], prompt="x", cwd="C:/w",
                                    sandbox="read-only", native_session_id=OLD_ID, action="fork")
    assert forked[-2:] == ["--fork", OLD_ID] and "--session" not in forked
    with pytest.raises(ValueError, match="fork requires a bound"):
        registry.build_command(profile, ["node", "C:/pi/cli.js"], prompt="x", cwd="C:/w",
                               sandbox="read-only", action="fork")
    with pytest.raises(NotImplementedError, match="does not support review"):
        registry.build_command(profile, ["node", "C:/pi/cli.js"], prompt="x", cwd="C:/w",
                               sandbox="read-only", native_session_id=OLD_ID, action="review")
    assert registry.providers()[0]["capabilities"]["attach"] is True


def test_pi_catalog_attach_then_fork_through_service(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = tmp_path / ".pi" / "agent" / "sessions"
    (sessions / "--workspace--").mkdir(parents=True)
    (sessions / "--workspace--" / FILE).write_text(_header(cwd=str(workspace)) + "\n", encoding="utf-8")
    log = tmp_path / "pi-args.jsonl"
    entry = tmp_path / "cli.js"
    entry.write_text(
        f"FORK, LOG = {FORK_ID!r}, {str(log)!r}\n"
        "import json,sys\n"
        "args = sys.argv[1:]\n"
        "open(LOG,'a',encoding='utf-8').write(json.dumps(args)+'\\n')\n"
        "sid = FORK if '--fork' in args else args[args.index('--session')+1]\n"
        "print(json.dumps({'type':'session','id':sid}),flush=True)\n"
        "print(json.dumps({'type':'message_end','message':{'role':'assistant','content':[{'type':'text','text':'ok '+sid}]}}),flush=True)\n"
        "print(json.dumps({'type':'agent_end','messages':[]}),flush=True)\n",
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text("EXAMPLE_PI_KEY=fixture-key\n", encoding="utf-8")
    monkeypatch.setattr(TianChengService, "_discover_exec_commands",
                        lambda self: {"node": [sys.executable]})
    service = TianChengService(
        workspace, tmp_path / "audit", allow_exec=True,
        access_policy=AccessPolicy.default(workspace),
        agent_source_policy=AgentSourcePolicy.from_payload({"schema_version": 1, "sources": [
            {"source_id": "src_pi_local", "provider": "pi", "root": str(sessions), "mode": "catalog-read"}]}),
        agent_catalog_path=tmp_path / "state" / "catalog.sqlite3",
        agent_profile_config_path=_profile_file(tmp_path),
        agent_env_file=env_file, pi_cli_entry=entry,
    )
    try:
        def finish(session_id, **kwargs):
            started = service.agent_run_start(session_id, "go", **kwargs)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                inspected = service.agent_run_inspect(session_id, started["run_id"])
                if inspected["state"] not in {"queued", "running"}:
                    break
                time.sleep(0.05)
            assert inspected["state"] == "succeeded", inspected
            return service.agent_run_result(session_id, started["run_id"])["result"]

        service.agent_catalog_refresh("src_pi_local")
        record = service.agent_catalog_list(provider="pi")["conversations"][0]
        assert record["attachable"] is True and record["native_session_id"] == OLD_ID
        attached = service.agent_session_attach(record["conversation_ref"], profile="pi-qwen",
                                                sandbox="read-only")
        sid = attached["session_id"]
        assert finish(sid) == f"ok {OLD_ID}"
        assert finish(sid, run_action="fork") == f"ok {FORK_ID}"
        assert service.agent_session_inspect(sid)["native_session_id"] == FORK_ID
        assert finish(sid) == f"ok {FORK_ID}"
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert calls[0][-2:] == ["--session", OLD_ID]
        assert calls[1][-2:] == ["--fork", OLD_ID] and "--session" not in calls[1]
        assert calls[2][-2:] == ["--session", FORK_ID]
    finally:
        service.shutdown()
