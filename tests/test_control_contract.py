"""API v1 contract freeze: fixtures, invariants and leak checks (phase A and its review closure)."""
from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
import re

import pytest

from tiancheng_mcp.control_api import contract, schemas
from tiancheng_mcp.execution_events import OUTCOMES
from tiancheng_mcp.settings_admin import build_catalog

ROOT = Path(__file__).parent / "fixtures" / "web_api_v1"
MANIFEST = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))["fixtures"]


def _load(entry: dict) -> object:
    return json.loads((ROOT / entry["file"]).read_text(encoding="utf-8"))


def _fixture(name: str) -> object:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def _data(name: str) -> dict:
    return _fixture(name)["data"]


def _strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


@pytest.mark.parametrize("entry", MANIFEST, ids=[e["file"] for e in MANIFEST])
def test_every_fixture_matches_its_dto(entry: dict) -> None:
    doc = _load(entry)
    if entry["envelope"]:
        assert schemas.validate("Envelope", doc) == []
        assert entry["route"].startswith(contract.API_BASE)
        if entry["dto"] == "Error":
            assert doc["data"] is None and doc["errors"]
            return
        doc = doc["data"]
    items = doc if entry["many"] else [doc]
    for index, item in enumerate(items):
        assert schemas.validate(entry["dto"], item, f"{entry['file']}[{index}]") == []


def test_manifest_lists_every_fixture_file_once() -> None:
    files = {p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*.json")} - {"manifest.json"}
    listed = [e["file"] for e in MANIFEST]
    assert sorted(listed) == sorted(files)


def test_fixtures_cover_every_first_batch_dto_and_error_category() -> None:
    covered = {e["dto"] for e in MANIFEST}
    # Checklist A3 plus the runtime DTO; nested DTOs are reached through their containers.
    assert {"Bootstrap", "Dashboard", "Environment", "Connection", "PresetCatalog", "SettingsCatalog",
            "ChangeSet", "ConfigReceipt", "RequestPage", "RequestDetail", "RunEventPage", "ApprovalList",
            "StorageHealth", "DiagnosticSummary", "Runtime", "LifecycleOperation", "ControlEvent"} <= covered
    categories = {err["category"] for e in MANIFEST if e["dto"] == "Error" for err in _load(e)["errors"]}
    assert categories == set(contract.ERROR_CATEGORIES)
    scenarios = {e["scenario"] for e in MANIFEST if e["dto"] == "Bootstrap"}
    assert {"firstrun", "stopped", "running", "fault"} <= scenarios
    assert {e["platform"] for e in MANIFEST if e["dto"] in ("Bootstrap", "Environment")} == set(contract.PLATFORMS)


def test_every_schema_reference_resolves() -> None:
    for dto, fields in schemas.DTOS.items():
        for name, (kind, _) in fields.items():
            for part in re.findall(r"(enum|ref|id):(\w+)", kind):
                head, target = part
                if head == "enum":
                    assert hasattr(contract, target), f"{dto}.{name}"
                elif head == "ref":
                    assert target in schemas.DTOS, f"{dto}.{name}"
                else:
                    assert target in contract.ID_PATTERNS, f"{dto}.{name}"
    for note in schemas.FIELD_NOTES:
        dto, field = note.split(".")
        assert field in schemas.DTOS[dto]


@pytest.mark.parametrize("scenario", ["firstrun", "stopped", "running", "fault", "unobserved"])
def test_scenario_snapshots_agree(scenario: str) -> None:
    boot = _fixture(f"bootstrap/{scenario}.json")
    dash = _fixture(f"dashboard/{scenario}.json")
    runtime = _fixture(f"runtime/{scenario}.json")
    assert boot["server_revision"] == dash["server_revision"] == runtime["server_revision"]
    for key in ("service", "tunnel", "mcp_roundtrip", "active_config", "generation"):
        assert boot["data"]["runtime"][key] == dash["data"]["runtime"][key] == runtime["data"][key]
    running = runtime["data"]["service"]["state"] == "running"
    assert (runtime["data"]["generation"] is not None) == running
    # A running service may still hide its active snapshot; a stopped one never shows one.
    unread = runtime["data"]["active_config"]["state"] == "runtime_unknown"
    assert running or unread
    assert any(w["code"] == "RUNTIME_UNKNOWN_ACTIVE" for w in boot["warnings"]) == unread


def test_stopped_service_never_reports_active_values() -> None:
    catalog = _data("settings-catalog/stopped.json")
    assert catalog["active_config"]["state"] == "runtime_unknown"
    for setting in catalog["settings"]:
        assert setting["active_value"] is None and setting["value_state"] == "runtime_unknown"
        assert setting["next_start_value"] is not None
    presets = _data("presets/stopped.json")["state"]
    assert presets["active_preset_id"] is None and presets["next_start_preset_id"] == "workspace"
    running = _data("settings-catalog/running.json")["settings"]
    assert {s["value_state"] for s in running} == {"active", "pending_restart", "next_start"}
    pending = sum(s["value_state"] == "pending_restart" for s in running)
    assert pending == _data("dashboard/running.json")["pending_restart_count"]


def test_unobserved_values_are_null_with_a_reason_never_a_default() -> None:
    dash = _fixture("dashboard/unobserved.json")
    data = dash["data"]
    assert (data["pending_restart_count"], data["pending_restart_reason"]) == (None, "active_snapshot_unavailable")
    assert (data["recent_requests"], data["recent_requests_reason"]) == (None, "request_history_not_connected")
    stats = data["stats"]
    assert (stats["pending_approvals"], stats["pending_approvals_reason"]) == (None, "approvals_not_observable")
    for key in ("requests", "failed"):
        assert (stats[key], stats[f"{key}_reason"]) == (None, "request_history_not_connected")
    storage = data["storage"]
    assert (storage["admission_ready"], storage["admission_reason"]) == (None, "storage_not_initialized")
    # Unknown storage is not a capacity fault, and an unreadable preset is information, not an error.
    assert storage["state"] != "degraded" and [a["severity"] for a in data["attention"]] == ["info"]
    assert data["presets"] == _data("presets/unobserved.json")["state"]
    assert data["presets"]["active_preset_id"] is None and data["presets"]["value_state"] == "runtime_unknown"
    # The same snapshot the restart count could not read: what runtime_probe reports for a healthy supervisor.
    runtime = data["runtime"]
    assert runtime["service"]["state"] == "running" and runtime["generation"] is not None
    assert (runtime["active_config"]["state"], runtime["active_config"]["reason_code"]) == (
        "runtime_unknown", data["pending_restart_reason"])
    assert (runtime["mcp_roundtrip"]["state"], runtime["mcp_roundtrip"]["reason_code"]) == (
        "unverified", "roundtrip_probe_unavailable")
    # Read values carry no reason anywhere else; first run has no history because persistence is off.
    for scenario in ("stopped", "running", "fault"):
        other = _data(f"dashboard/{scenario}.json")
        assert other["pending_restart_reason"] is other["recent_requests_reason"] is None
        assert other["stats"]["pending_approvals_reason"] is other["stats"]["requests_reason"] is None
    first = _data("dashboard/firstrun.json")
    assert not first["storage"]["enabled"]
    assert (first["recent_requests"], first["recent_requests_reason"]) == (None, "persistence_disabled")
    assert (first["stats"]["requests"], first["stats"]["requests_reason"]) == (None, "persistence_disabled")


@pytest.mark.parametrize(("state", "source_reason"), [
    ("unavailable", "storage_not_initialized"),
    ("unknown", "storage_unreadable"),
])
@pytest.mark.parametrize(("ready", "admission_reason"), [
    (True, None),
    (False, "record_capacity"),
    (None, "approvals_not_observable"),
])
def test_unread_storage_requires_matching_unknown_admission(state, source_reason, ready, admission_reason) -> None:
    storage = _data("dashboard/unobserved.json")["storage"]
    storage.update(state=state, reason_code=source_reason, admission_ready=None, admission_reason=source_reason)
    assert schemas.validate("StorageHealth", storage) == []
    storage.update(admission_ready=ready, admission_reason=admission_reason)
    assert any("unread storage" in error for error in schemas.validate("StorageHealth", storage))


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
def test_unavailable_storage_cannot_claim_admission_is_ready(state) -> None:
    storage = _data("dashboard/unobserved.json")["storage"]
    storage.update(state=state, reason_code=None, admission_ready=True, admission_reason=None)
    assert any("unavailable storage" in error for error in schemas.validate("StorageHealth", storage))


def test_every_registered_reason_has_wording() -> None:
    view = (Path(contract.__file__).parent / "web" / "view.mjs").read_text(encoding="utf-8")
    registered = (contract.UNKNOWN_VALUE_REASONS + contract.STORAGE_ADMISSION_REASONS
                  + contract.PRESET_STATE_REASONS)
    assert [code for code in registered if not re.search(rf"\b{code}: '", view)] == []
    states = [_data(e["file"])["state"] for e in MANIFEST if e["dto"] == "PresetCatalog"]
    states += [_data(e["file"])["presets"] for e in MANIFEST if e["dto"] == "Dashboard"]
    assert {s["reason_code"] for s in states} - {None} <= set(contract.PRESET_STATE_REASONS)


def test_presets_promise_nothing_the_backend_cannot_enforce() -> None:
    assert "external_exec" not in schemas.DTOS["PresetBackend"]
    assert "PresetBackend.grants" in schemas.FIELD_NOTES
    for name in ("presets/running.json", "presets/stopped.json", "presets/unobserved.json"):
        presets = {p["preset_id"]: p for p in _data(name)["presets"]}
        external = presets["controlled"]["capabilities"]["external_dirs"]
        assert presets["controlled"]["backend"]["grants"] and "可含执行" in external["detail"]
        assert not any("只读写" in json.dumps(p, ensure_ascii=False) for p in presets.values())


def test_stop_timeout_is_unknown_not_stopped() -> None:
    runtime = _data("runtime/stop-timeout.json")
    assert runtime["service"] == {**runtime["service"], "state": "unknown", "reason_code": "stop_timeout"}
    assert runtime["operation"]["state"] == "timeout" and runtime["operation"]["generation_after"] is None


def test_history_stays_queryable_while_stopped() -> None:
    boot = _data("bootstrap/stopped.json")
    assert boot["capabilities"]["requests"]["read"] is True
    assert boot["capabilities"]["runtime_history"]["status"] == "available"
    page = _data("requests/stopped.json")
    assert page["items"] and all(item["generation"] != boot["runtime"]["generation"] for item in page["items"])


def test_events_follow_generation_and_signal_gaps() -> None:
    events = _fixture("events/running-stream.json")
    generation = _data("bootstrap/running.json")["runtime"]["generation"]
    assert {e["instance_generation"] for e in events} == {generation}
    gaps = [e for e in events if e["type"] == "event_gap"]
    assert gaps and gaps[0]["gap"]["reason"] == "control_plane_restarted"
    page = _data("run-events/agent-run-gap.json")
    assert page["cursor_gap"] == {"from_seq": 1, "to_seq": 3, "reason": "retention_evicted"}
    seqs = [e["stream_seq"] for e in page["events"]]
    assert 8 not in seqs and page["next_seq"] == 10  # non-contiguous seq is not a gap


def test_phase_a_fixtures_never_offer_writes() -> None:
    for entry in MANIFEST:
        if entry["dto"] != "Bootstrap":
            continue
        caps = _load(entry)["data"]["capabilities"]
        for domain in ("settings", "presets", "connection"):
            assert caps[domain]["commit"] is False and caps[domain]["reason"]
        assert not any(caps["runtime"]["actions"].values())
        assert caps["secrets"]["read"] is False
    for name in ("change-set/preset-controlled.json", "change-set/retention-days.json"):
        assert _data(name)["commit"]["commit"] is False
    assert _data("change-set/preset-controlled.json")["commit"]["reason"] == "privilege_expansion_blocked"
    for name in ("request-detail/access-request-approval.json", "request-detail/run-outcome-unknown.json"):
        actions = _data(name)["actions"]
        assert "respond_approval" not in actions and "cancel" not in actions
    assert "start_new_request" in _data("request-detail/run-outcome-unknown.json")["actions"]


def test_platform_baselines_differ_and_admit_missing_native_acceptance() -> None:
    windows = _data("bootstrap/running.json")["platform_capabilities"]
    linux = _data("bootstrap/linux-running.json")["platform_capabilities"]
    assert windows["platform"] == "windows" and linux["platform"] == "linux"
    assert {k for k in windows if windows[k] != linux[k]} >= {
        "path_semantics", "case_sensitive_paths", "permission_model", "link_policy", "process_tree",
        "posix_signals"}
    for caps in (windows, linux):
        assert caps["host_shell"] == "not_isolated" and caps["os_sandbox"] is False
        assert caps["native_acceptance"] == "not_verified"


_LEAKS = re.compile(
    r"(?i)traceback|exception|\bsk-[a-z0-9]|ghp_|bearer\s|x-amz-|[?&](sig|signature|token|key)=|-----begin"
    r"|launcher\.(local|defaults)\.json|access-policy\.json|command-policy|\.env\b|state[\\/]runtime"
    r"|TianChengService|RuntimeStore|AccessPolicy|CommandPolicy|ExecutionQuery|RuntimeQuery"
    r"|workspace_info|settings_admin|runtime_admin|observability_admin|agent_session_\w+|agent_run_(events|inspect|result)"
    r"|agent_approval_\w+|job_(status|result|list|cancel)\b")


def test_fixtures_leak_no_secret_path_or_internal_name() -> None:
    for entry in MANIFEST:
        for text in _strings(_load(entry)):
            assert not _LEAKS.search(text), f"{entry['file']}: {text!r}"
    for entry in MANIFEST:
        doc = json.dumps(_load(entry), ensure_ascii=False)
        assert "X-TianCheng-UI-Nonce\":" not in doc and "nonce\":" not in doc.lower()


def test_backend_states_map_into_the_frozen_enum() -> None:
    for source, mapping in contract.BACKEND_REQUEST_STATES.items():
        assert set(mapping.values()) <= set(contract.REQUEST_STATES), source
        for literal in mapping:
            state, reason = contract.map_request_state(source, literal)
            assert reason is None or state in contract.STATE_REASONS[reason], (source, literal)
    assert OUTCOMES <= set(contract.BACKEND_REQUEST_STATES["execution_outcome"])
    assert contract.map_request_state("job", "queued") == ("accepted", None)
    assert contract.map_request_state("agent_run", "timed_out") == ("timeout", None)
    assert contract.map_request_state("job", "running", cancel_requested=True) == ("cancel_requested", None)
    assert contract.map_request_state("job", "succeeded", cancel_requested=True) == ("completed", None)
    assert contract.map_request_state("job", "brand_new_state") == ("outcome_unknown", "unrecognized_backend_state")


def test_not_captured_describes_results_only() -> None:
    # Q3: no backend emits it as a request state; RuntimeStore.get only sets it as availability.
    assert "not_captured" not in contract.REQUEST_STATES
    assert "not_captured" in contract.RESULT_AVAILABILITY
    assert all("not_captured" not in m.values() for m in contract.BACKEND_REQUEST_STATES.values())
    item = copy.deepcopy(_data("requests/running.json")["items"][2])
    item["result_availability"] = "not_captured"
    assert schemas.validate("RequestSummary", item) == []
    assert schemas.validate("RequestSummary", {**item, "state": "not_captured"}) != []


def test_denial_and_approval_wait_are_reasons_not_states() -> None:
    # Q4 / Q5: both keep the frozen state list and say why through a registered reason.
    assert contract.map_request_state("execution_outcome", "denied") == ("failed", "access_denied")
    assert contract.map_request_state("access_request", "pending") == ("accepted", "waiting_approval")
    assert {"denied", "waiting_approval"}.isdisjoint(contract.REQUEST_STATES)
    items = {i["state_reason"]: i for i in _data("requests/running.json")["items"]}
    assert items["access_denied"]["state"] == "failed" and items["access_denied"]["needs_approval"] is False
    waiting = items["waiting_approval"]
    assert waiting["needs_approval"] is True and waiting["state"] in ("accepted", "running")
    detail = _data("request-detail/access-request-approval.json")
    assert [a["state"] for a in detail["approvals"]] == ["pending"]


@pytest.mark.parametrize(("kind", "primary"), [
    ("agent_run", "run_" + "a" * 32), ("job", "job_" + "b" * 32), ("process", "c" * 32),
    ("tool_call", "d" * 32), ("access_request", "e" * 32)])
def test_request_id_round_trips_through_its_primary_id(kind: str, primary: str) -> None:
    request_id = contract.request_id_for(kind, primary)
    assert contract.ID_PATTERNS["request_id"].fullmatch(request_id)
    assert contract.parse_request_id(request_id) == (kind, primary)
    with pytest.raises(ValueError):
        contract.request_id_for(kind, "sess_" + "f" * 32)


def test_config_revision_digests_the_stores() -> None:
    # Q7: no counter exists, so the revision is a digest of every registered source.
    base = dict.fromkeys(contract.CONFIG_REVISION_SOURCES)
    first = contract.config_revision_for(base)
    assert contract.ID_PATTERNS["config_revision"].fullmatch(first)
    assert contract.config_revision_for(dict(base)) == first
    changed = contract.config_revision_for({**base, "launcher_local": "a" * 64})
    assert changed != first
    with pytest.raises(ValueError):
        contract.config_revision_for({**base, "env_file": None})
    with pytest.raises(ValueError):
        contract.config_revision_for({**base, "launcher_local": "not-a-digest"})
    revisions = {contract.server_revision_for(c, g) for c in (first, changed, None)
                 for g in (None, "gen_" + "1" * 32, "gen_" + "2" * 32)}
    assert len(revisions) == 9
    assert all(contract.ID_PATTERNS["server_revision"].fullmatch(r) for r in revisions)


def test_setting_ids_are_registered_and_catalog_ids_exist(tmp_path: Path) -> None:
    # Q12: placeholders are gone; catalog IDs must match what settings_admin really emits.
    (tmp_path / "config").mkdir()
    defaults = Path(__file__).resolve().parents[1] / "config" / "launcher.defaults.json"
    (tmp_path / "config" / "launcher.defaults.json").write_bytes(defaults.read_bytes())
    emitted = {d["id"] for d in build_catalog(tmp_path, tmp_path / "config" / "absent.local.json")["settings"]}
    catalog = {k for k, v in contract.SETTING_IDS.items() if v == "catalog"}
    assert catalog == emitted
    assert set(contract.SETTING_IDS.values()) == {"catalog", "reserved"}
    used = {s for e in MANIFEST for s in re.findall(r'"(?:setting_id|id)": "([a-z]+\.[A-Za-z_.]+)"',
                                                     (ROOT / e["file"]).read_text(encoding="utf-8"))}
    assert used and used <= set(contract.SETTING_IDS)
    assert not used & {"execution.grants.enabled", "execution.host_shell.enabled", "instance.serverMode"}


def test_ui_session_is_a_same_origin_cookie_handshake() -> None:
    # Q13: the nonce rides in the served HTML only; bootstrap names the handshake, never the nonce.
    session = _data("bootstrap/running.json")["ui_session"]
    assert session["nonce_delivery"] == "html_meta" and session["handshake_route"] == contract.SESSION_ROUTE
    assert session["idle_timeout_ms"] == contract.SESSION_IDLE_SECONDS * 1000
    assert session["write_headers"] == list(contract.WRITE_HEADERS)
    assert contract.SESSION_ROUTE.startswith(contract.API_BASE)


def test_cursor_kinds_cannot_be_confused() -> None:
    event_id, page_cursor = "ev_0a1b2c3d_17", "pc_abc"
    assert contract.ID_PATTERNS["event_id"].fullmatch(event_id)
    assert not contract.ID_PATTERNS["page_cursor"].fullmatch(event_id)
    assert not contract.ID_PATTERNS["event_id"].fullmatch(page_cursor)
    assert schemas.DTOS["RunEvent"]["stream_seq"] == ("int", False)


def test_error_registry_is_complete_and_safe() -> None:
    assert {c for c, *_ in contract.ERROR_CODES.values()} == set(contract.ERROR_CATEGORIES)
    for code, (category, status, retryable, message) in contract.ERROR_CODES.items():
        assert re.fullmatch(r"[A-Z][A-Z_]+", code) and 400 <= status < 600
        assert not re.search(r"[A-Za-z]+Error|Exception|Traceback", message)
    item = contract.error_item("CONFIG_REVISION_CONFLICT", details={"expected_revision": "cfg_" + "1" * 32})
    assert schemas.validate("Error", item) == []
    assert contract.http_status("CONFIG_REVISION_CONFLICT") == 409
    with pytest.raises(ValueError):
        contract.error_item("INVALID_REQUEST", details={"argv": ["rm", "-rf"]})
    with pytest.raises(ValueError):
        contract.envelope({"x": 1}, trace_id="trc_" + "0" * 32, server_revision=None,
                          generated_at="2026-10-26T00:00:00.000Z", errors=[item])


def test_timestamps_are_utc_with_z_suffix() -> None:
    assert contract.utc_timestamp(0) == "1970-01-01T00:00:00.000Z"
    assert contract.is_utc_timestamp("2026-10-26T00:28:12Z")
    for bad in ("2026-10-26T00:28:12+00:00", "2026-10-26 00:28:12Z", "2026-10-26T00:28:12", "1761438492",
                "2026-02-30T00:00:00Z"):
        assert not contract.is_utc_timestamp(bad), bad


def _mutated(name: str, change) -> list[str]:
    doc = copy.deepcopy(_fixture(name))
    entry = next(e for e in MANIFEST if e["file"] == name)
    change(doc)
    if not entry["envelope"]:
        return [err for item in doc for err in schemas.validate(entry["dto"], item)]
    return schemas.validate("Envelope", doc) + schemas.validate(entry["dto"], doc["data"])


@pytest.mark.parametrize(("name", "change", "needle"), [
    ("settings-catalog/stopped.json",
     lambda d: d["data"]["settings"][0].update(active_value={"value": 1, "display": "1"}), "runtime_unknown"),
    ("settings-catalog/running.json",
     lambda d: d["data"]["settings"][3]["active_value"].update(value="http://u:p@proxy"), "redacted"),
    ("connection/running.json", lambda d: d["data"]["secrets"][0].update(value="abc"), "secret value"),
    ("requests/running.json", lambda d: d["data"]["items"][0].update(job_id="job_" + "1" * 32), "kind agent_run"),
    ("requests/running.json", lambda d: d["data"]["items"][0].update(request_id="req_run_" + "2" * 32), "derived"),
    ("bootstrap/running.json", lambda d: d["data"]["capabilities"]["settings"].update(reason=None), "reason"),
    ("bootstrap/running.json", lambda d: d["data"]["capabilities"]["secrets"].update(read=True), "never readable"),
    ("environment/windows.json", lambda d: d["data"]["checks"][5]["path"].update(path="C:\\x"), "sensitive"),
    ("runtime/stopped.json", lambda d: d["data"]["tunnel"].update(reason_code=None), "reason_code"),
    ("bootstrap/running.json", lambda d: d.update(warnings=[]), "FIXTURE_DATA"),
    ("bootstrap/running.json", lambda d: d["data"].update(extra=1), "unexpected extra"),
    ("dashboard/running.json", lambda d: d["data"].pop("stats"), "missing stats"),
    ("runtime/running.json", lambda d: d["data"]["service"].update(observed_at="2026-10-26T00:00:00+00:00"), "UTC"),
    ("events/running-stream.json", lambda d: d[6].update(topic="runtime"), "event_gap"),
    ("approvals/running.json", lambda d: d["data"]["items"][0].update(run_id="run_" + "3" * 32), "external access"),
    ("change-set/preset-controlled.json", lambda d: d["data"]["commit"].update(commit=True, reason=None),
     "privilege-expanding"),
    ("errors/config-revision-conflict.json", lambda d: d["errors"][0]["details"].update(env={"A": "1"}), "allowlist"),
    ("requests/running.json", lambda d: d["data"]["items"][8].update(state_reason="waiting_approval"),
     "needs_approval"),
    ("requests/running.json", lambda d: d["data"]["items"][1].update(state_reason="server_restart"),
     "cannot accompany"),
    ("requests/running.json", lambda d: d["data"]["items"][1].update(state_reason="denied"), "STATE_REASONS"),
    ("requests/running.json", lambda d: d["data"]["items"][4].update(needs_approval=False), "needs_approval"),
    ("presets/running.json", lambda d: d["data"]["overrides"][0].update(setting_id="execution.grants.enabled"),
     "registered setting id"),
    ("bootstrap/running.json", lambda d: d["data"].update(config_revision="cfg_r41"), "config_revision"),
    ("dashboard/running.json", lambda d: d["data"].update(pending_restart_count=None),
     "pending_restart_reason is set exactly when pending_restart_count is null"),
    ("dashboard/running.json", lambda d: d["data"]["stats"].update(pending_approvals_reason="approvals_not_observable"),
     "pending_approvals_reason is set exactly"),
    ("dashboard/unobserved.json", lambda d: d["data"].update(recent_requests_reason=None),
     "recent_requests_reason is set exactly"),
    ("dashboard/unobserved.json", lambda d: d["data"]["stats"].update(pending_approvals_reason="not_implemented"),
     "UNKNOWN_VALUE_REASONS"),
    ("dashboard/running.json", lambda d: d["data"]["storage"].update(admission_ready=None), "unknown admission"),
    ("dashboard/unobserved.json", lambda d: d["data"]["storage"].update(admission_reason="record_capacity"),
     "unknown admission"),
    ("storage/healthy.json", lambda d: d["data"].update(admission_reason="record_capacity"), "ready admission"),
    ("presets/running.json", lambda d: d["data"]["presets"][3]["backend"].update(external_exec=True),
     "unexpected external_exec"),
    ("presets/stopped.json", lambda d: d["data"]["state"].update(active_preset_id="workspace"), "runtime_unknown"),
    ("presets/unobserved.json", lambda d: d["data"]["state"].update(reason_code=None), "needs reason_code"),
    ("presets/unobserved.json", lambda d: d["data"]["state"].update(reason_code="invented_here"),
     "PRESET_STATE_REASONS"),
    ("storage/capacity.json", lambda d: d["data"].update(admission_reason="storage_unreadable"),
     "refused admission"),
    ("storage/capacity.json", lambda d: d["data"].update(admission_reason="storage_not_initialized"),
     "refused admission"),
    ("storage/capacity.json", lambda d: d["data"].update(admission_reason=None), "refused admission"),
    ("dashboard/running.json", lambda d: d["data"].update(pending_restart_count=None,
                                                           pending_restart_reason="active_snapshot_unavailable"),
     "needs active_config runtime_unknown"),
    ("dashboard/unobserved.json", lambda d: d["data"]["runtime"]["active_config"].update(
        state="readable", reason_code=None), "needs active_config runtime_unknown"),
    ("dashboard/unobserved.json", lambda d: d["data"]["stats"].update(requests_reason=None),
     "requests_reason is set exactly"),
    ("dashboard/running.json", lambda d: d["data"]["stats"].update(failed_reason="storage_unreadable"),
     "failed_reason is set exactly"),
])
def test_validator_rejects_contract_violations(name: str, change, needle: str) -> None:
    errors = _mutated(name, change)
    assert any(needle in err for err in errors), errors


def test_contract_modules_import_nothing_with_side_effects() -> None:
    package = Path(contract.__file__).parent
    # The server, read model and probe live beside the contract; the contract itself stays pure.
    for source in (package / "__init__.py", package / "contract.py", package / "schemas.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                assert node.module in (None, "contract"), f"{source.name} imports .{node.module}"
            elif isinstance(node, ast.ImportFrom):
                assert node.module in ("__future__", "datetime", "typing"), f"{source.name}: {node.module}"
            elif isinstance(node, ast.Import):
                assert {a.name for a in node.names} <= {"re", "json", "hashlib"}, source.name
