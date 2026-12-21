"""Read-only /dashboard: storage health, attention, preset matching and the history store boundary."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from tiancheng_mcp import environment_admin, execution_paths, runtime_admin, runtime_state
from tiancheng_mcp.control_api import contract, schemas
from tiancheng_mcp.control_api.environment_probe import EnvironmentProbe
from tiancheng_mcp.control_api.read_model import ReadModel
from tiancheng_mcp.runtime_query import RuntimeQuery
from tiancheng_mcp.runtime_state import PersistenceSettings, RuntimeStore, default_state_directory

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def install(tmp_path: Path) -> dict[str, Path]:
    root = tmp_path / "install"
    (root / "config").mkdir(parents=True)
    (root / "config" / "launcher.defaults.json").write_bytes((REPO / "config" / "launcher.defaults.json").read_bytes())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = tmp_path / "tunnel-client.exe"
    client.write_bytes(b"")
    return {"root": root, "local": root / "config" / "launcher.local.json", "workspace": workspace,
            "client": client, "history": tmp_path / "history"}


def _configure(install: dict[str, Path], persistence: dict | None = None, **extra) -> ReadModel:
    document = {"workspace": str(install["workspace"]), "tunnelClient": str(install["client"]),
                "runtimeStateDirectory": str(install["history"]), **extra}
    if persistence is not None:
        document["persistence"] = persistence
    install["local"].write_text(json.dumps(document), encoding="utf-8")
    return ReadModel(install["root"], install["local"], platform="windows", state_dir=install["root"] / "state",
                     environ={}, clock=lambda: datetime.now(timezone.utc).timestamp(),
                     environment=EnvironmentProbe("windows", which=lambda name: None))


def _dashboard(model: ReadModel) -> dict:
    data = model.dashboard(model.snapshot())
    assert schemas.validate("Dashboard", data) == []
    return data


def _store(install: dict[str, Path], records: int = 1, **settings) -> None:
    store = RuntimeStore(install["history"], install["workspace"], PersistenceSettings(enabled=True, **settings))
    try:
        for index in range(records):
            store.put("job", f"job{index}", {"operation": "test"}, state="running")
    finally:
        store.close()


def _tree(root: Path) -> dict[str, tuple[str, int]]:
    return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()} if root.exists() else {}


# --------------------------------------------------------------- storage

def test_disabled_persistence_is_a_configuration_fact(install) -> None:
    storage = _dashboard(_configure(install))["storage"]
    assert storage == {**storage, "enabled": False, "state": "disabled", "reason_code": "persistence_disabled",
                       "admission_ready": True, "admission_reason": None, "records_used": None}
    assert not install["history"].exists()


def test_uninitialized_history_is_unavailable_not_empty(install) -> None:
    # Execution records off: no other source can list requests.
    data = _dashboard(_configure(install, {"enabled": True}, observability={"mode": "off"}))
    storage = data["storage"]
    assert (storage["state"], storage["reason_code"]) == ("unavailable", "storage_not_initialized")
    assert (storage["admission_ready"], storage["admission_reason"]) == (None, "storage_not_initialized")
    assert storage["records_used"] is None and storage["metadata_retention_seconds"] == 7 * 86400
    assert data["stats"]["requests_reason"] == data["recent_requests_reason"] == "storage_not_initialized"
    assert data["recent_requests"] is None
    assert "settings" not in {a["target_page"] for a in data["attention"]}
    assert not install["history"].exists()


def test_healthy_history_reports_the_configured_budget(install) -> None:
    _store(install, records=2)
    storage = _dashboard(_configure(install, {"enabled": True, "max_records": 10}))["storage"]
    assert (storage["state"], storage["reason_code"], storage["admission_ready"]) == ("healthy", None, True)
    assert (storage["records_used"], storage["records_max"]) == (2, 10)
    # The query performs no recovery, so it cannot say how many tasks a recovery found.
    assert storage["recovered_tasks"] is None and storage["last_error_code"] is None


@pytest.mark.parametrize("change", ["directory", "budget", "invalid_json"])
def test_storage_uses_the_same_configuration_snapshot_as_dashboard(install, change) -> None:
    _store(install, records=2)
    model = _configure(install, {"enabled": True, "max_records": 10})
    snapshot = model.snapshot()
    replacement = json.loads(install["local"].read_text(encoding="utf-8"))
    if change == "directory":
        replacement["runtimeStateDirectory"] = str(install["history"].with_name("other-history"))
    elif change == "budget":
        replacement["persistence"]["max_records"] = 1
    install["local"].write_text("INVALID_CONFIG_AFTER_SNAPSHOT" if change == "invalid_json"
                                else json.dumps(replacement), encoding="utf-8")
    before = _tree(install["history"])
    data = model.dashboard(snapshot)
    assert schemas.validate("Dashboard", data) == []
    assert data["storage"]["state"] == "healthy"
    assert (data["storage"]["records_used"], data["storage"]["records_max"]) == (2, 10)
    assert _tree(install["history"]) == before


def test_missing_snapshot_workspace_does_not_fall_back_to_process_environment(install, monkeypatch) -> None:
    _store(install)
    model = _configure(install, {"enabled": True}, workspace="")
    monkeypatch.setenv("TIANCHENG_WORKSPACE", str(install["workspace"]))
    data = _dashboard(model)
    assert data["workspace"] is None
    assert data["storage"]["state"] == "unknown"


def test_snapshot_status_never_rereads_launcher_files(install, monkeypatch) -> None:
    _store(install)
    model = _configure(install, {"enabled": True})
    snapshot = model.snapshot()

    def forbid(*args, **kwargs):
        raise AssertionError("status re-read the launcher configuration")

    monkeypatch.setattr(runtime_admin, "read_local", forbid)
    monkeypatch.setattr(runtime_admin, "launcher_config", forbid)
    assert model.dashboard(snapshot)["storage"]["state"] == "healthy"


@pytest.mark.skipif(os.name != "nt", reason="Windows installation-relative history root")
def test_default_history_root_belongs_to_the_requested_installation(install) -> None:
    install["history"] = default_state_directory(install["workspace"], install["root"])
    _store(install, records=2)
    model = _configure(install, {"enabled": True}, runtimeStateDirectory="")
    before = _tree(install["history"])
    storage = _dashboard(model)["storage"]
    assert storage["state"] == "healthy" and storage["records_used"] == 2
    assert _tree(install["history"]) == before


def test_posix_default_root_uses_the_read_model_environment(install, monkeypatch) -> None:
    # Exercise POSIX path selection without claiming native Linux file/SQLite acceptance.
    injected = install["root"].parent / "injected-state"
    host = install["root"].parent / "host-state"
    environment = {"XDG_STATE_HOME": str(injected)}
    monkeypatch.setattr(runtime_state, "os", SimpleNamespace(
        name="posix", environ={"XDG_STATE_HOME": str(host)}, path=os.path))
    install["history"] = default_state_directory(install["workspace"], install["root"], environment=environment)
    assert install["history"].is_relative_to(injected)
    _store(install, records=2)
    model = _configure(install, {"enabled": True}, runtimeStateDirectory="")
    model.environ = environment
    before = _tree(install["history"])
    storage = _dashboard(model)["storage"]
    assert storage["state"] == "healthy" and storage["records_used"] == 2
    assert _tree(install["history"]) == before and not host.exists()


def test_linux_unknown_preset_has_a_platform_appropriate_reason(install) -> None:
    model = _configure(install)
    model.platform = "linux"
    data = _dashboard(model)
    assert data["presets"]["reason_code"] == "runtime_switches_not_located"
    item = next(a for a in data["attention"] if a["target_page"] == "presets")
    assert item["code"] == "runtime_switches_not_located"
    assert "Tunnel profile" not in item["message"]


def test_full_history_is_the_only_storage_attention(install) -> None:
    _store(install, records=2)
    data = _dashboard(_configure(install, {"enabled": True, "max_records": 2}))
    storage = data["storage"]
    assert (storage["state"], storage["admission_ready"], storage["admission_reason"]) == (
        "degraded", False, "record_capacity")
    warning = [a for a in data["attention"] if a["target_page"] == "settings"]
    assert [(a["code"], a["severity"]) for a in warning] == [("record_capacity", "warning")]
    assert "下次启动配置" in warning[0]["message"]


@pytest.mark.parametrize("breakage", ["corrupt", "overlapping_root", "future_schema"])
def test_unreadable_history_is_unknown_never_a_capacity_fault(install, breakage) -> None:
    persistence, extra = {"enabled": True}, {}
    if breakage == "corrupt":
        _store(install)
        database = install["history"] / "runtime.sqlite3"
        database.write_bytes(b"not a database".ljust(4096, b"\0"))
    elif breakage == "overlapping_root":
        extra = {"runtimeStateDirectory": str(install["workspace"] / "history")}
    else:
        _store(install)
        with closing(sqlite3.connect(install["history"] / "runtime.sqlite3")) as db:
            db.execute("PRAGMA user_version=2")
    data = _dashboard(_configure(install, persistence, **extra))
    storage = data["storage"]
    assert (storage["state"], storage["reason_code"]) == ("unknown", "storage_unreadable")
    assert (storage["admission_ready"], storage["admission_reason"]) == (None, "storage_unreadable")
    assert all(a["target_page"] != "settings" for a in data["attention"])
    assert "not a database" not in json.dumps(data, ensure_ascii=False)


# ----------------------------------------------------- read-only boundary

@pytest.mark.parametrize("writer_online", [False, True])
def test_reading_a_wal_database_never_creates_sidecars(install, writer_online) -> None:
    _store(install)
    database = install["history"] / "runtime.sqlite3"
    db = sqlite3.connect(database)
    try:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        if not writer_online:
            db.close()
        before = _tree(install["history"])
        with pytest.raises(ValueError, match="journal format"):
            RuntimeQuery(install["history"], install["workspace"], PersistenceSettings(enabled=True))
        storage = _dashboard(_configure(install, {"enabled": True}))["storage"]
        assert (storage["state"], storage["reason_code"]) == ("unknown", "storage_unreadable")
        assert _tree(install["history"]) == before
    finally:
        db.close()


def test_history_query_never_takes_the_owner_path(install, monkeypatch) -> None:
    """Behaviour, not imports: owner construction, locks, recovery, cleanup, backup and writes stay untouched."""

    calls: list[str] = []

    def forbid(name: str):
        def refuse(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"{name} called by a dashboard read")
        return refuse

    _store(install, records=3)
    model = _configure(install, {"enabled": True, "max_records": 3})
    database = install["history"] / "runtime.sqlite3"
    for owner, name in [(RuntimeStore, "__init__"), (RuntimeStore, "_recover"), (RuntimeStore, "cleanup"),
                        (RuntimeStore, "put"), (RuntimeStore, "reserve_task"),
                        (RuntimeStore, "_clock"), (RuntimeQuery, "backup"), (RuntimeQuery, "recent"),
                        (RuntimeQuery, "show"), (execution_paths.FileLock, "acquire")]:
        monkeypatch.setattr(owner, name, forbid(f"{owner.__name__}.{name}"))
    for module in (execution_paths, runtime_state):
        monkeypatch.setattr(module, "private_directory", forbid("private_directory"))
    for module in (environment_admin, runtime_admin):
        monkeypatch.setattr(module, "update_local_transaction", forbid("update_local_transaction"))
    queries: list[str] = []
    status = RuntimeQuery.status
    monkeypatch.setattr(RuntimeQuery, "status", lambda self: queries.append("status") or status(self))

    cases = {"full": None, "corrupt": b"not a database".ljust(4096, b"\0"), "missing": b""}
    for case, content in cases.items():
        if content is not None:
            if content:
                database.write_bytes(content)
            else:
                for path in install["history"].iterdir():
                    path.unlink()
        before = _tree(install["history"])
        config_before = install["local"].read_bytes()
        storage = _dashboard(model)["storage"]
        assert _tree(install["history"]) == before, case
        assert install["local"].read_bytes() == config_before
        assert not [p for p in install["history"].iterdir() if p.name.endswith(("-journal", "-wal", "-shm"))]
        expected = {"full": "degraded", "corrupt": "unknown", "missing": "unavailable"}[case]
        assert storage["state"] == expected, case
    assert calls == []
    assert queries == ["status"]  # only the full store got as far as a query


# ------------------------------------------------------------- attention

def _observation(service: str, tunnel: str, service_reason: str | None = None) -> SimpleNamespace:
    fact = lambda state, reason=None: {"state": state, "reason_code": reason, "observed_at": "x"}
    return SimpleNamespace(service=fact(service, service_reason), tunnel=fact(tunnel, "tunnel_not_ready"))


_READY = {"admission_ready": True, "admission_reason": None}
_UNKNOWN_PRESET = {"reason_code": "profile_not_inspectable"}
_KNOWN_PRESET = {"reason_code": None}


@pytest.mark.parametrize(("setup", "observed", "storage", "presets", "expected"), [
    (True, _observation("running", "verified"), _READY, _KNOWN_PRESET, []),
    (False, _observation("stopped", "unknown"), _READY, _KNOWN_PRESET, [("setup_incomplete", "info", "setup")]),
    (True, _observation("failed", "unknown", "supervisor_failed"), _READY, _KNOWN_PRESET,
     [("supervisor_failed", "error", "connect")]),
    # Unknown is not a confirmed fault: the runtime card already shows it with its reason.
    (True, _observation("unknown", "unknown", "supervisor_state_stale"), _READY, _KNOWN_PRESET, []),
    (True, _observation("running", "failed"), _READY, _KNOWN_PRESET, [("tunnel_not_ready", "error", "connect")]),
    (True, _observation("stopped", "failed"), _READY, _KNOWN_PRESET, []),
    (True, _observation("running", "verified"), {"admission_ready": False, "admission_reason": "database_capacity"},
     _KNOWN_PRESET, [("database_capacity", "warning", "settings")]),
    (True, _observation("running", "verified"), {"admission_ready": None, "admission_reason": "storage_unreadable"},
     _KNOWN_PRESET, []),
    (True, _observation("running", "verified"), _READY, _UNKNOWN_PRESET,
     [("profile_not_inspectable", "info", "presets")]),
])
def test_attention_only_raises_confirmed_problems(setup, observed, storage, presets, expected) -> None:
    items = ReadModel._attention(setup, observed, storage, presets)
    assert [(a["code"], a["severity"], a["target_page"]) for a in items] == expected
    for item in items:
        assert schemas.validate("AttentionItem", item) == []


# ------------------------------------------------------- preset matching

def test_preset_matching_is_exact_over_every_switch_combination() -> None:
    seen = set()
    for allow_exec in (False, True):
        for grants in (False, True):
            for command in contract.COMMAND_PRESETS:
                preset, reason = contract.match_preset(allow_exec, grants, command)
                if not allow_exec and grants:
                    assert (preset, reason) == (None, "grants_without_exec")
                elif not allow_exec:
                    assert (preset, reason) == ("safe", None)
                else:
                    wanted = {(False, "balanced"): "workspace", (True, "balanced"): "controlled",
                              (True, "elevated"): "expert"}.get((grants, command))
                    assert (preset, reason) == (wanted, None if wanted else "preset_unmatched")
                assert reason is None or reason in contract.PRESET_STATE_REASONS
                seen.add(preset)
    assert seen == {*contract.PRESET_BACKENDS, None}
    with pytest.raises(ValueError):
        contract.match_preset(True, False, "custom")


def test_preset_backends_match_the_catalogue_fixture() -> None:
    catalogue = json.loads((REPO / "tests" / "fixtures" / "web_api_v1" / "presets" / "running.json")
                           .read_text(encoding="utf-8"))["data"]["presets"]
    backends = {p["preset_id"]: (p["backend"]["profile"] == "DEV", p["backend"]["grants"], p["backend"]["command_preset"])
                for p in catalogue}
    assert backends == contract.PRESET_BACKENDS
