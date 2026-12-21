"""agy conversations in the catalog: summary metadata only, transcripts never read."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import time

import pytest

from tiancheng_mcp import agent_catalog, agy_catalog
from tiancheng_mcp.agent_catalog import AgentCatalog
from tiancheng_mcp.agent_sources import AgentSourcePolicy, AgentSourcePolicyError
from tiancheng_mcp.agy_catalog import workspace_cwd
from tiancheng_mcp.policy import AccessPolicy
from tiancheng_mcp.service import TianChengService

FIRST = "70b4cbf3-0404-44a3-bda6-9e2eefd161ef"
SECOND = "625d9789-a4b1-41dc-a0b5-d422559dea8c"
GONE = "03704298-8e93-47f6-b469-62412dd3b3dc"
CANARY = "AGY-TRANSCRIPT-CANARY"


def _policy(root: Path, **limits) -> AgentSourcePolicy:
    return AgentSourcePolicy.from_payload({"schema_version": 1, "sources": [
        {"source_id": "src_agy_test", "provider": "agy", "root": str(root),
         "mode": "catalog-read", "enabled": True, **limits}]})


def _summaries(root: Path, rows: list[tuple[str, str, str]]) -> None:
    with closing(sqlite3.connect(root / "conversation_summaries.db")) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id text PRIMARY KEY, "
                           "title text, preview text, workspace_uris text, last_modified_time datetime)")
        connection.execute("DELETE FROM conversation_summaries")
        connection.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
                               [(cid, CANARY + " title", CANARY + " preview", uris, when)
                                for cid, uris, when in rows])
        connection.commit()


@pytest.fixture
def agy(tmp_path: Path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / "proj").mkdir(parents=True)
    root = tmp_path / ".gemini" / "antigravity-cli"
    (root / "conversations").mkdir(parents=True)
    for cid in (FIRST, SECOND):
        (root / "conversations" / f"{cid}.db").write_bytes(CANARY.encode() * 10)
    uri = (workspace / "proj").as_uri()
    _summaries(root, [
        (FIRST, f'["{uri}"]', "2026-11-15 03:53:15+00:00"),
        (SECOND, "[]", "2026-11-15 03:43:10+00:00"),
        (GONE, f'["{uri}"]', "2026-11-15 03:37:50+00:00"),  # summary outlived its file
        ("not-a-uuid", "[]", "2026-11-15 03:00:00+00:00"),
    ])
    database = tmp_path / "state" / "catalog.sqlite3"
    monkeypatch.setattr(agy_catalog, "native_root", lambda: root)  # stands in for ~/.gemini/antigravity-cli
    return AgentCatalog(database, workspace), _policy(root), root, database


def test_refresh_indexes_summary_metadata_without_reading_transcripts(agy, monkeypatch):
    catalog, policy, root, database = agy

    def no_transcript_reads(*_args, **_kwargs):
        raise AssertionError("agy transcripts must not be read")

    monkeypatch.setattr(agent_catalog, "_read_metadata_bytes", no_transcript_reads)
    result = catalog.refresh(policy, "src_agy_test")
    assert result["state"] == "complete"
    assert (result["scanned_files"], result["parsed_files"], result["error_files"]) == (2, 2, 0)
    page = catalog.list_records(policy, provider="agy")
    records = {item["native_session_id"]: item for item in page["conversations"]}
    assert set(records) == {FIRST, SECOND}
    assert records[FIRST]["title"] == f"agy session {FIRST[:8]}"
    assert records[FIRST]["cwd"] == "proj" and records[SECOND]["cwd"] is None
    assert CANARY.encode() not in database.read_bytes()
    assert CANARY not in str(page)
    attached = catalog.authorize_attachment(policy, records[FIRST]["conversation_ref"])
    assert attached["native_session_id"] == FIRST and attached["cwd_absolute"].endswith("proj")

    again = catalog.refresh(policy, "src_agy_test")
    assert (again["unchanged_files"], again["parsed_files"]) == (2, 0)
    (root / "conversations" / f"{SECOND}.db").unlink()
    gone = catalog.refresh(policy, "src_agy_test")
    assert gone["removed_files"] == 1
    assert [r["native_session_id"] for r in catalog.list_records(policy)["conversations"]] == [FIRST]


def test_unreadable_summary_store_keeps_the_index(agy):
    catalog, policy, root, _ = agy
    catalog.refresh(policy, "src_agy_test")
    (root / "conversation_summaries.db").write_bytes(b"not a database" * 100)
    result = catalog.refresh(policy, "src_agy_test")
    assert result["partial"] is True and result["error_files"] == 1 and result["removed_files"] == 0
    page = catalog.list_records(policy)
    assert page["count"] == 2
    ref = next(row["conversation_ref"] for row in page["conversations"] if row["native_session_id"] == FIRST)
    with (root / "conversations" / f"{FIRST}.db").open("ab") as transcript:
        transcript.write(b"appended")
    status = (root / "conversations" / f"{FIRST}.db").stat()
    assert catalog.conversation_mark(policy, ref) == [status.st_size, status.st_mtime_ns]


def test_a_stat_failure_keeps_the_index_instead_of_removing_it(agy, monkeypatch):
    catalog, policy, _, _ = agy
    catalog.refresh(policy, "src_agy_test")

    def denied(_status):
        raise PermissionError("access denied")

    real_identity = agent_catalog._file_identity
    monkeypatch.setattr(agent_catalog, "_file_identity", denied)
    result = catalog.refresh(policy, "src_agy_test")
    assert result["partial"] is True and result["error_files"] == 2 and result["removed_files"] == 0
    monkeypatch.setattr(agent_catalog, "_file_identity", real_identity)
    assert catalog.list_records(policy)["count"] == 2


def test_reading_a_wal_summary_store_leaves_agy_directory_untouched(agy):
    catalog, policy, root, _ = agy
    with closing(sqlite3.connect(root / "conversation_summaries.db")) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    before = sorted(path.name for path in root.iterdir())
    assert catalog.refresh(policy, "src_agy_test")["parsed_files"] == 2
    assert sorted(path.name for path in root.iterdir()) == before


def test_attach_requires_agy_own_conversation_store(agy, monkeypatch, tmp_path):
    catalog, policy, _, _ = agy
    catalog.refresh(policy, "src_agy_test")
    ref = catalog.list_records(policy)["conversations"][0]["conversation_ref"]
    monkeypatch.setattr(agy_catalog, "native_root", lambda: tmp_path / "elsewhere")
    with pytest.raises(PermissionError, match="own conversation store"):
        catalog.authorize_attachment(policy, ref)


def test_source_root_must_be_the_antigravity_cli_directory(tmp_path: Path):
    other = tmp_path / ".gemini" / "brain"
    other.mkdir(parents=True)
    with pytest.raises(AgentSourcePolicyError, match="antigravity-cli"):
        _policy(other)


def test_workspace_cwd_takes_the_first_local_file_uri(tmp_path: Path):
    local = tmp_path / "a b"
    assert workspace_cwd(f'["https://x/y", "{local.as_uri()}"]') == str(local)
    assert workspace_cwd('["file://server/share/x"]') is None
    assert workspace_cwd("not json") is None and workspace_cwd("[]") is None
    assert workspace_cwd(None) is None
    literal = tmp_path / "literal%20dir"  # percent escapes decode once, not twice
    assert workspace_cwd(f'["{literal.as_uri()}"]') == str(literal)
    assert workspace_cwd('["file:proj"]') is None and workspace_cwd('["file:////server/share/x"]') is None


def test_attach_rechecks_summary_binding_without_reading_transcripts(agy, monkeypatch):
    catalog, policy, root, _ = agy
    catalog.refresh(policy, "src_agy_test")
    ref = {r["native_session_id"]: r for r in catalog.list_records(policy)["conversations"]}[FIRST]["conversation_ref"]
    monkeypatch.setattr(agent_catalog, "_read_metadata_bytes",
                        lambda *_a, **_k: pytest.fail("agy transcripts must not be read"))
    (root / "conversations" / f"{FIRST}.db").write_bytes(b"grown transcript" * 50)
    assert catalog.authorize_attachment(policy, ref)["native_session_id"] == FIRST  # growth is fine
    _summaries(root, [(FIRST, '["file:///C:/elsewhere"]', "2026-11-15 04:00:00+00:00")])
    with pytest.raises(PermissionError, match="working directory"):
        catalog.authorize_attachment(policy, ref)
    _summaries(root, [])
    with pytest.raises(PermissionError, match="summary"):
        catalog.authorize_attachment(policy, ref)


_FAKE_AGY = r"""
import json, sys
args = sys.argv[1:]
cid = args[args.index('--conversation') + 1] if '--conversation' in args else 'new-conversation'
emit = lambda e, body: print(json.dumps({'event': e, e: body, **({'conversation_id': cid} if e == 'init' else {})}), flush=True)
emit('init', {'cwd': '.', 'tools': [], 'permission_mode': 'strict'})
emit('result', {'conversation_id': cid, 'status': 'SUCCESS', 'response': 'AGY:' + cid})
"""


def test_service_attaches_and_continues_an_agy_conversation(agy, monkeypatch, tmp_path):
    _, policy, _, _ = agy
    script = tmp_path / "fake_agy.py"
    script.write_text(_FAKE_AGY, encoding="utf-8")
    monkeypatch.setattr(TianChengService, "_discover_agent_only_commands",
                        lambda self: {"agy": [sys.executable, str(script)]})
    workspace = tmp_path / "workspace"
    service = TianChengService(workspace, tmp_path / "audit", allow_exec=True,
                              access_policy=AccessPolicy.default(workspace), agent_source_policy=policy,
                              agent_catalog_path=tmp_path / "state" / "service-catalog.sqlite3")
    try:
        service.agent_catalog_refresh("src_agy_test")
        record = next(r for r in service.agent_catalog_list(provider="agy")["conversations"]
                      if r["native_session_id"] == FIRST)
        assert record["attachable"] is True
        session = service.agent_session_attach(record["conversation_ref"], profile="agy-default",
                                               sandbox="read-only")
        assert session["origin"] == "catalog" and session["native_session_id"] == FIRST
        run = service.agent_run_start(session["session_id"], "continue")
        deadline = time.monotonic() + 15
        while service.agent_run_inspect(session["session_id"], run["run_id"])["state"] in {"queued", "running"}:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert service.agent_run_result(session["session_id"], run["run_id"])["result"] == f"AGY:{FIRST}"
    finally:
        service.shutdown()


def test_summary_scan_resumes_after_restart_and_only_prunes_on_completion(agy):
    catalog, policy, root, db = agy
    catalog.refresh(policy, "src_agy_test")
    (root / "conversations" / f"{FIRST}.db").unlink()
    small = _policy(root, max_files=1)
    first = catalog.refresh(small, "src_agy_test")
    assert first["partial"] and first["removed_files"] == 0
    restarted = AgentCatalog(db, catalog.workspace_root)
    second = restarted.refresh(small, "src_agy_test")
    assert second["partial"] and second["scanned_files"] == 1
    last = restarted.refresh(small, "src_agy_test")
    assert not last["partial"] and last["removed_files"] == 1
    assert last["scanned_bytes"] == (root / agy_catalog.SUMMARIES).stat().st_size


def test_summary_budget_timeout_and_cancel_keep_index(agy, monkeypatch):
    import threading
    from tiancheng_mcp.jobs import JobCancelled

    catalog, policy, root, _ = agy
    catalog.refresh(policy, "src_agy_test")
    result = catalog.refresh(_policy(root, max_scan_bytes=1024), "src_agy_test")
    assert result["partial"] and result["scanned_bytes"] == 0
    with monkeypatch.context() as patch:
        ticks = iter([0, 0, 61])
        patch.setattr(agent_catalog.time, "monotonic", lambda: next(ticks, 61))
        assert catalog.refresh(policy, "src_agy_test")["partial"]
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(JobCancelled):
        catalog.refresh(policy, "src_agy_test", cancel_event=cancelled)
    assert catalog.list_records(policy)["count"] == 2
