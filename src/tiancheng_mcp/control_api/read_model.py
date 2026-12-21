"""Build the read-only API v1 DTOs from existing local facts.

Sources: the launcher configuration (``runtime_config.launcher_config``), the
configuration files it names (for ``config_revision``; the settings catalogue
alone reads the command preset selection and the Agent Profile definitions,
each bounded, without resolving rules, registries or providers), the tunnel supervisor state file (``runtime_probe``), local tool
versions (``environment_probe``) and the history store's read-only status and
request metadata (``runtime_admin.inspect``, mapped by ``request_history``).
Nothing is started, written, recovered or locked; no second service owner is
created.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any

from .. import __version__, runtime_admin
from ..execution_config import CaptureSettings
from ..execution_query import ExecutionQuery
from .. import command_policy
from ..agents import load_agent_profile_definitions
from ..runtime_config import TracedConfig, launcher_config_traced
from . import (
    connection_probe, connection_secrets, contract, environment_probe, preset_catalog, request_history, request_merge,
    launch_view, request_timeline, runtime_probe, settings_catalog,
)
from .request_history import _epoch
from .request_index import IndexUnavailable, RequestIndex, index_directory, job_title

_SOURCE_MAX_BYTES = 8 * 1024 * 1024
# The settings catalogue parses these two files itself; each read is bounded.
_COMMAND_POLICY_MAX_BYTES = 64 * 1024
_AGENT_PROFILES_MAX_BYTES = 1024 * 1024
# Version probes spawn processes; a page refresh within this window reuses them.
_ENVIRONMENT_CACHE_SECONDS = 30.0
_CONFIG_PATH_KEYS = {"access_policy": "accessPolicyPath", "command_policy": "commandPolicyPath",
                     "agent_profiles": "agentProfilesPath", "agent_sources": "agentSourcesPath"}
_NOT_IMPLEMENTED = "not_implemented"
_CAPACITY_FIELDS = ("records_used", "records_max", "database_bytes_used", "database_bytes_max",
                    "result_bytes_used", "result_bytes_max")
_RECENT_REQUESTS = 5


class ConfigUnavailable(Exception):
    """The launcher configuration cannot be loaded; the reason stays local."""


class HistoryUnavailable(Exception):
    """A request read failed with an API error code and a registered reason."""

    def __init__(self, code: str, reason: str | None = None) -> None:
        super().__init__(code)
        self.code, self.reason = code, reason


def current_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    raise RuntimeError("the control plane supports Windows and Linux only")


@dataclass(frozen=True)
class Snapshot:
    config: dict[str, Any]
    config_revision: str | None
    runtime: runtime_probe.RuntimeObservation
    observed_at: float
    traced: TracedConfig | None = None

    @property
    def server_revision(self) -> str:
        return contract.server_revision_for(self.config_revision, self.runtime.generation)


def _digest(path: Path) -> str | None:
    """SHA-256 of the file, ``None`` when absent; raises when present but unreadable."""

    try:
        with path.open("rb") as handle:
            raw = handle.read(_SOURCE_MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(raw) > _SOURCE_MAX_BYTES:
        raise OSError("configuration source exceeds the digest budget")
    return hashlib.sha256(raw).hexdigest()


class ReadModel:
    def __init__(self, project_root: Path, local_path: Path, *, platform: str | None = None,
                 state_dir: Path | None = None, environ: Mapping[str, str] | None = None,
                 clock=time.time, process=runtime_probe.process_status,
                 environment: environment_probe.EnvironmentProbe | None = None) -> None:
        self.project_root = project_root.resolve()
        self.local_path = local_path.resolve()
        self.platform = platform or current_platform()
        self.state_dir = (state_dir or self.project_root / "state").resolve()
        self.environ = os.environ if environ is None else environ
        self.clock = clock
        self.process = process
        self.environment_probe = environment or environment_probe.EnvironmentProbe(self.platform)
        self._environment_lock = threading.Lock()
        self._environment_cache: tuple[str | None, float, dict[str, Any]] | None = None
        # One index per (records root, workspace): it keeps measured fragment costs between rounds.
        self._indexes: dict[tuple[str, str | None], RequestIndex] = {}
        self._indexes_lock = threading.Lock()
        identity = f"tiancheng-instance/1\n{os.path.normcase(self.project_root)}\n{os.path.normcase(self.local_path)}"
        self.instance_id = "inst_" + hashlib.sha256(identity.encode()).hexdigest()[:24]

    # ----------------------------------------------------------- snapshot

    def snapshot(self) -> Snapshot:
        try:
            traced = launcher_config_traced(self.project_root, self.local_path, self.environ)
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise ConfigUnavailable(type(exc).__name__) from None
        config = traced.config
        now = self.clock()
        supervisor = config.get("supervisor")
        enabled = not isinstance(supervisor, dict) or supervisor.get("enabled", True) is not False
        profile = config.get("defaultProfile")
        # tc always starts the supervisor with --state-dir <project>/state and
        # reads it back from there; runtimeStateDirectory is the MCP runtime
        # store (runtime.sqlite3), not the supervisor's directory.
        runtime = runtime_probe.observe(
            self.state_dir, profile if isinstance(profile, str) else None, platform=self.platform,
            supervisor_enabled=enabled, now=now, process=self.process)
        return Snapshot(config, self._config_revision(config), runtime, now, traced)

    def _config_revision(self, config: dict[str, Any]) -> str | None:
        paths = {"launcher_defaults": self.project_root / "config" / "launcher.defaults.json",
                 "launcher_local": self.local_path}
        for source, key in _CONFIG_PATH_KEYS.items():
            value = config.get(key)
            paths[source] = Path(value) if isinstance(value, str) and value else None
        try:
            digests = {source: _digest(path) if path is not None else None for source, path in paths.items()}
        except OSError:
            return None
        override = self.environ.get("TIANCHENG_WORKSPACE")
        digests["workspace_override"] = hashlib.sha256(override.encode()).hexdigest() if override else None
        return contract.config_revision_for(digests)

    # --------------------------------------------------------------- DTOs

    def warnings(self, snapshot: Snapshot, *, partial_history: bool = False) -> list[dict[str, Any]]:
        messages = dict(contract.WARNING_CODES)
        if snapshot.runtime.service["state"] != "stopped":
            # The registry text assumes a stopped service.
            messages["RUNTIME_UNKNOWN_ACTIVE"] = "控制面读不到服务当前的生效值；下次启动值仍可查询。"
        codes = ["PLATFORM_NOT_NATIVELY_VERIFIED"]
        if snapshot.runtime.active_config["state"] == "runtime_unknown":
            codes.insert(0, "RUNTIME_UNKNOWN_ACTIVE")
        if partial_history:
            codes.append("REQUEST_HISTORY_PARTIAL")
        return [{"code": code, "message": messages[code], "field": None} for code in codes]

    def runtime(self, snapshot: Snapshot) -> dict[str, Any]:
        observed = snapshot.runtime
        return {"service": observed.service, "tunnel": observed.tunnel, "mcp_roundtrip": observed.mcp_roundtrip,
                "active_config": observed.active_config, "generation": observed.generation,
                # The supervisor keeps no history of earlier generations.
                "last_generation": None, "started_at": observed.started_at,
                "last_known": observed.last_known, "operation": None}

    def environment(self, snapshot: Snapshot) -> dict[str, Any]:
        """Checks are cached briefly per config revision; concurrent misses probe once."""

        with self._environment_lock:
            cached = self._environment_cache
            if (cached is not None and cached[0] is not None and cached[0] == snapshot.config_revision
                    and 0 <= snapshot.observed_at - cached[1] < _ENVIRONMENT_CACHE_SECONDS):
                return cached[2]
            data = environment_probe.environment(
                self.environment_probe, snapshot.config, config_dir=self.local_path.parent,
                state_dir=self.state_dir, at=contract.utc_timestamp(snapshot.observed_at))
            self._environment_cache = (snapshot.config_revision, snapshot.observed_at, data)
            return data

    def connection(self, snapshot: Snapshot, *, warnings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        data = connection_probe.connection(snapshot.config, snapshot.runtime, platform=self.platform,
                                           at=contract.utc_timestamp(snapshot.observed_at),
                                           probe=self.environment_probe)
        secret = connection_secrets.secret_status(platform=self.platform, environ=self.environ,
                                                  env_file=snapshot.config.get("envFile"))
        if secret is not None:
            data["secrets"] = [secret]
        if warnings is not None:
            if secret is None:
                warning = self._warning("SECRET_STATUS_UNKNOWN")
                warning["field"] = "secrets"
                warnings.append(warning)
            warning = self._warning("TUNNEL_ID_NOT_READ")
            if self.platform == "linux":
                warning["message"] = "Linux 运行配置尚未接入控制面，读不到 Tunnel ID。"
            warning["field"] = "tunnel_id"
            warnings.append(warning)
        return data

    @staticmethod
    def _workspace(config: dict[str, Any]) -> dict[str, Any] | None:
        workspace = config.get("workspace") if isinstance(config.get("workspace"), str) else ""
        return ({"label": Path(workspace).name or workspace, "path": workspace, "sensitivity": "local_identity"}
                if workspace else None)

    @staticmethod
    def _setup_completed(config: dict[str, Any]) -> bool:
        workspace = config.get("workspace") if isinstance(config.get("workspace"), str) else ""
        client = config.get("tunnelClient") if isinstance(config.get("tunnelClient"), str) else ""
        return bool(workspace and Path(workspace).is_dir() and client and Path(client).is_file())

    @staticmethod
    def _runtime_summary(observed: runtime_probe.RuntimeObservation) -> dict[str, Any]:
        return {"service": observed.service, "tunnel": observed.tunnel, "mcp_roundtrip": observed.mcp_roundtrip,
                "active_config": observed.active_config, "generation": observed.generation}

    def storage(self, snapshot: Snapshot) -> dict[str, Any]:
        """History store health from ``runtime_admin``'s read-only status query; nothing else is called.

        Capacity is checked against the configured (next-start) budget, not the
        running service's admission.  An unread store is null with a reason,
        never ``false`` and never a capacity fault.
        """

        config = snapshot.config
        persistence = config.get("persistence") if isinstance(config.get("persistence"), dict) else {}
        health: dict[str, Any] = {
            "enabled": True, "state": "unknown", "reason_code": "storage_unreadable", "admission_ready": None,
            "admission_reason": "storage_unreadable", **dict.fromkeys(_CAPACITY_FIELDS), "recovered_tasks": None,
            "last_error_code": None, "metadata_retention_seconds": None, "result_retention_seconds": None,
            "observed_at": contract.utc_timestamp(snapshot.observed_at)}
        if persistence.get("enabled") is not True:
            # The next-start configuration disables history admission budgets;
            # this does not establish whether the running service records work.
            return {**health, "enabled": False, "state": "disabled", "reason_code": "persistence_disabled",
                    "admission_ready": True, "admission_reason": None}
        workspace = config.get("workspace") if isinstance(config.get("workspace"), str) else None
        try:
            report = runtime_admin.inspect(self.project_root, self.local_path, "status",
                                           workspace_override=workspace, config_snapshot=config,
                                           environment=self.environ)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            return health  # the exception text stays local
        retention = {"metadata_retention_seconds": report["configured"]["metadata_seconds"],
                     "result_retention_seconds": report["configured"]["result_seconds"]}
        if not report["available"]:
            return {**health, **retention, "state": "unavailable", "reason_code": "storage_not_initialized",
                    "admission_reason": "storage_not_initialized"}
        ready, reason = report["admission_ready"], report["admission_reason"]
        return {**health, **retention, **{k: report["capacity"][k] for k in _CAPACITY_FIELDS},
                "state": "healthy" if ready else "degraded", "reason_code": reason,
                "admission_ready": ready, "admission_reason": reason}

    # ----------------------------------------------------------- requests

    def _history(self, snapshot: Snapshot, action: str, **query: Any) -> dict[str, Any]:
        config = snapshot.config
        workspace = config.get("workspace") if isinstance(config.get("workspace"), str) else None
        return runtime_admin.inspect(self.project_root, self.local_path, action, workspace_override=workspace,
                                     config_snapshot=config, environment=self.environ, **query)

    @staticmethod
    def _warning(code: str, reason: str | None = None) -> dict[str, Any]:
        """A registered warning; a concrete reason code is appended to its message (Warning has no reason field)."""
        message = contract.WARNING_CODES[code]
        return {"code": code, "message": f"{message}（原因：{reason}）" if reason else message, "field": None}

    def _history_side(self, storage: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]]]:
        """``(reason the store cannot be listed, warnings)``; no reason when it can."""

        if not storage["enabled"]:
            return "persistence_disabled", [self._warning("PERSISTENCE_DISABLED")]
        if storage["state"] not in ("healthy", "degraded"):
            reason = storage["reason_code"]
            return reason, [self._warning("REQUEST_HISTORY_UNAVAILABLE", reason)]
        return None, []

    def _request_index(self, root: Path, workspace: str | None, config: dict[str, Any]) -> RequestIndex:
        key = (os.path.normcase(str(root)), workspace)
        with self._indexes_lock:
            if key not in self._indexes:
                try:
                    history_root = runtime_admin.resolve(self.project_root, self.local_path, workspace,
                                                         config_snapshot=config, environment=self.environ)[2]
                except (OSError, ValueError):
                    history_root = None  # no history store to overlap with
                place = Path(workspace) if workspace else None
                directory = index_directory(self.state_dir, records_root=root, history_root=history_root,
                                            workspace=place)
                self._indexes[key] = RequestIndex(directory, ExecutionQuery(root, workspace=place))
            return self._indexes[key]

    def _call_side(self, snapshot: Snapshot, detail_of: str | None = None
                   ) -> tuple[dict[str, Any] | None, str | None, list[dict[str, Any]]]:
        """``(index view, reason it is missing, warnings)`` after one budgeted catch-up round (§3.4, §5).

        With ``detail_of``, the view's ``detail`` holds that call's row and facts from one read.
        """

        index, _, reason = launch_view.open_index(self, snapshot)
        if reason is not None:
            return None, reason, [self._warning("REQUEST_RECORDS_OFF") if reason == "execution_records_off"
                                  else self._warning("REQUEST_RECORDS_UNREADABLE", reason)]
        empty = {"build_id": None, "calls": [], "by_id": {}, "keys": [], "links": {}, "incomplete": False,
                 "gap_through": None}
        if index is None:
            return empty, None, []  # nothing recorded yet
        try:
            report = index.catch_up()
            view = index.snapshot()
            if view is not None and detail_of is not None:
                view = {**view, "detail": index.call(detail_of)}
        except IndexUnavailable as failed:
            return None, failed.reason, [self._warning("REQUEST_RECORDS_UNREADABLE", failed.reason)]
        except (OSError, ValueError, sqlite3.Error):
            reason = "request_index_unreadable"
            return None, reason, [self._warning("REQUEST_RECORDS_UNREADABLE", reason)]
        notes = []
        if view is None or not report["caught_up"]:
            notes.append(self._warning("REQUEST_INDEX_BEHIND"))
        view = view or empty
        if view["incomplete"]:
            notes.append(self._warning("REQUEST_RECORDS_INCOMPLETE"))
        return view, None, notes

    @staticmethod
    def _gate(history_reason: str | None, calls_reason: str | None) -> None:
        """Either source is enough (§5); with neither, say why on both sides."""

        if history_reason is None or calls_reason is None:
            return
        if history_reason == "persistence_disabled" and calls_reason == "execution_records_off":
            raise HistoryUnavailable("STATE_DISABLED", "persistence_disabled")
        raise HistoryUnavailable("STATE_NOT_READY",
                                 calls_reason if history_reason == "persistence_disabled" else history_reason)

    @staticmethod
    def _object(row: dict[str, Any], view: dict[str, Any] | None, by_call: dict[str, dict[str, Any]],
                observed_at: float) -> dict[str, Any] | None:
        """A history row's summary with its creating call (Q2) and the job title from its response (§4.5)."""

        item = request_history.summary(row, observed_at)
        if item is None:
            return item
        creator = view["links"].get((row["kind"], row["id"])) if view else None
        if isinstance(creator, str) and contract.ID_PATTERNS["invocation_id"].fullmatch(creator):
            item["invocation_id"] = creator
        if item["kind"] == "job":
            call = by_call.get(creator)
            item["title"] = job_title(item["tool"], call["response"] if call else None)
        return item

    def requests(self, snapshot: Snapshot, *, cursor: str | None = None, limit: int = 50,
                 storage: dict[str, Any] | None = None,
                 warnings: list[dict[str, Any]] | None = None,
                 counts: dict[str, Any] | None = None, since: float = 0.0) -> dict[str, Any]:
        """A RequestPage merging the history store's jobs, runs and processes with indexed tool calls (§3.5).

        Warnings about either source are appended to ``warnings``. With ``counts``,
        the visible requests created since ``since`` are counted in the same
        snapshots (C2-4b-2 §2): ``requests``, ``failed`` and the ``reason`` they are None.
        """

        try:
            before = request_merge.decode_cursor(cursor) if cursor is not None else None
        except ValueError:
            raise HistoryUnavailable("INVALID_CURSOR") from None
        history_reason, notes = self._history_side(storage or self.storage(snapshot))
        view, calls_reason, call_notes = self._call_side(snapshot)
        self._gate(history_reason, calls_reason)
        calls = view["keys"] if view else None
        by_call = view["by_id"] if view else {}

        links = view["links"] if view else {}

        def choose(keys: list[tuple] | None) -> tuple[list[tuple], dict[str, Any]]:
            chosen = request_merge.plan(keys, calls, links, view and view["build_id"], before, limit,
                                        snapshot.observed_at)
            picked = [row[1:4] for row in chosen["page"] if row[1] != "call"]
            if counts is not None:
                call_visible, object_visible = request_merge.visibility(
                    {(row[1], row[2]) for row in keys or []}, links)
                # An object created today was written today, so older keys need no read.
                today = [row[1:4] for row in keys or [] if row[3] >= since and object_visible(row[1], row[2])]
                picked = list(dict.fromkeys(picked + today))
                chosen = {**chosen, "today": [key[:2] for key in today], "call_visible": call_visible}
            return picked, chosen

        try:
            if history_reason is None:
                report = self._history(snapshot, "request_scan", kinds=tuple(request_history.STORE_KINDS.values()),
                                       choose=choose)
                rows, chosen = report["rows"], report["result"]
            else:
                rows, chosen = {}, choose(None)[1]
        except request_merge.PageChanged:
            raise HistoryUnavailable("INVALID_CURSOR", "request_history_changed") from None
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            raise HistoryUnavailable("STATE_NOT_READY", "storage_unreadable") from None
        items = []
        for _, kind, object_id, *_ in chosen["page"]:
            item = (request_merge.call_summary(by_call[object_id], snapshot.observed_at) if kind == "call"
                    else self._object(rows[(kind, object_id)], view, by_call, snapshot.observed_at))
            if item is not None:
                items.append(item)
        if warnings is not None:
            warnings.extend(notes + call_notes)
        if counts is not None:
            counts.update(self._counts(since, history_reason, calls_reason, call_notes, view, rows, chosen,
                                       snapshot.observed_at))
        return {"items": items,
                "next_cursor": request_merge.encode_cursor(chosen["next"]) if chosen["next"] else None,
                "snapshot_time": contract.utc_timestamp(chosen["snapshot_time"]), "total_estimate": chosen["total"]}

    @staticmethod
    def _counts(since: float, history_reason: str | None, calls_reason: str | None, call_notes: list[dict[str, Any]],
                view: dict[str, Any] | None, rows: dict[tuple, dict[str, Any]], chosen: dict[str, Any],
                observed_at: float) -> dict[str, Any]:
        """Today's visible requests and failures, or None with why they cannot be complete (§2.3, §2.4)."""

        reason = None
        if history_reason not in (None, "persistence_disabled"):
            reason = history_reason if history_reason in contract.UNKNOWN_VALUE_REASONS else "storage_unreadable"
        elif calls_reason == "execution_records_off":
            reason = "tool_calls_not_recorded"
        elif calls_reason is not None:
            reason = "execution_records_unreadable"
        elif any(note["code"] == "REQUEST_INDEX_BEHIND" for note in call_notes):
            reason = "request_index_behind"
        elif view["gap_through"] is not None and view["gap_through"] >= since:
            reason = "execution_records_incomplete"
        if reason is not None:
            return {"requests": None, "failed": None, "reason": reason}
        states = []
        for key in chosen["today"]:
            item = request_history.summary(rows[key], observed_at)
            if item is not None and _epoch(item["created_at"]) >= since:
                states.append(item["state"])
        for call in view["calls"]:
            if call["updated"] < since:
                continue  # created is never later than the last kept event
            created = _epoch(call["created"]) or call["updated"]
            if created >= since and chosen["call_visible"](call["invocation_id"]):
                if (call["reused_job_id"] and call["state"] in ("running", "outcome_unknown")
                        and view["gap_through"] is not None):
                    # It waits on the reused job's end, which a gap of any day may have lost.
                    return {"requests": None, "failed": None, "reason": "execution_records_incomplete"}
                states.append(call["state"])
        return {"requests": len(states), "failed": states.count("failed"), "reason": None}

    def request(self, snapshot: Snapshot, request_id: str,
                warnings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        try:
            kind, primary = contract.parse_request_id(request_id)
        except ValueError:
            raise HistoryUnavailable("INVALID_REQUEST") from None
        if kind not in (*request_history.STORE_KINDS, "tool_call"):
            raise HistoryUnavailable("REQUEST_NOT_FOUND")  # access requests are not stored
        history_reason, notes = self._history_side(self.storage(snapshot))
        view, calls_reason, call_notes = self._call_side(snapshot, primary if kind == "tool_call" else None)
        self._gate(history_reason, calls_reason)
        if warnings is not None:
            warnings.extend(notes + call_notes)
        by_call = view["by_id"] if view else {}
        if kind == "tool_call":
            # A call represented by an object is still readable by its id (Q15).
            found = view.get("detail") if view else None
            data = request_merge.call_detail(found["call"], found["facts"], snapshot.observed_at) if found else None
            if data is None:
                raise HistoryUnavailable("REQUEST_NOT_FOUND")
            return data
        if history_reason is not None:
            raise HistoryUnavailable("REQUEST_NOT_FOUND")  # only the history store holds objects
        try:
            row = self._history(snapshot, "request", kind=request_history.STORE_KINDS[kind], object_id=primary)
        except FileNotFoundError:
            raise HistoryUnavailable("REQUEST_NOT_FOUND") from None
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            raise HistoryUnavailable("STATE_NOT_READY", "storage_unreadable") from None
        data = request_history.detail(row, snapshot.observed_at)
        if data is None:
            raise HistoryUnavailable("REQUEST_NOT_FOUND")
        data["summary"] = self._object(row, view, by_call, snapshot.observed_at)
        data["timeline"] = request_timeline.for_object(data["summary"], row)
        return data

    def _recent(self, snapshot: Snapshot, storage: dict[str, Any], warnings: list[dict[str, Any]] | None,
                counts: dict[str, Any], since: float) -> tuple[list[dict[str, Any]] | None, str | None]:
        try:
            return self.requests(snapshot, limit=_RECENT_REQUESTS, storage=storage, warnings=warnings,
                                 counts=counts, since=since)["items"], None
        except HistoryUnavailable as missing:
            reason = missing.reason if missing.reason in contract.UNKNOWN_VALUE_REASONS else "storage_unreadable"
            return None, reason

    def dashboard(self, snapshot: Snapshot, warnings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Only facts the control plane read; everything else is null with the reason it could not."""

        observed, config = snapshot.runtime, snapshot.config
        storage = self.storage(snapshot)
        presets = self._preset_state()
        attention = self._attention(self._setup_completed(config), observed, storage, presets)
        attention += launch_view.attention(self, snapshot)
        day = time.localtime(snapshot.observed_at)
        since = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, 0, 0, 0, 0, 0, -1))
        # Recent requests are the merged first page; today's counts come from the same snapshots.
        counts: dict[str, Any] = {}
        recent, recent_reason = self._recent(snapshot, storage, warnings, counts, since)
        history = counts["reason"] if recent is not None else recent_reason
        return {
            "runtime": self._runtime_summary(observed), "workspace": self._workspace(config), "presets": presets,
            # runtime_probe never reads the active snapshot, so active_config is always runtime_unknown.
            "pending_restart_count": None, "pending_restart_reason": "active_snapshot_unavailable",
            "attention": attention,
            "stats": {"since": contract.utc_timestamp(since), "requests": counts.get("requests"),
                      "requests_reason": history, "failed": counts.get("failed"), "failed_reason": history,
                      "attention": len(attention),
                      "pending_approvals": None, "pending_approvals_reason": "approvals_not_observable"},
            "recent_requests": recent, "recent_requests_reason": recent_reason,
            "storage": storage,
            # The D-phase receipt format is not settled; transaction receipts carry no time or label.
            "last_receipt": None,
        }

    def _preset_state(self) -> dict[str, Any]:
        """Shared by the dashboard and the preset catalog so both say the same thing.

        Windows keeps the profile mode inside tunnel-client's profile store and
        the Linux runtime JSON is not located yet, so no switch is read.  The
        command-policy preset alone cannot pick a preset (balanced is workspace,
        controlled or, with exec off, safe), so next_start stays unknown too.
        """

        reason = "runtime_switches_not_located" if self.platform == "linux" else "profile_not_inspectable"
        return {"active_preset_id": None, "next_start_preset_id": None, "value_state": "runtime_unknown",
                "reason_code": reason}

    def presets(self, snapshot: Snapshot) -> dict[str, Any]:
        """The built-in definitions plus an unknown state; no profile, secret or process is touched."""

        return {**preset_catalog.catalog(), "state": self._preset_state(),
                "config_revision": snapshot.config_revision}

    def settings_catalog(self, snapshot: Snapshot) -> dict[str, Any]:
        """Configured values with per-leaf sources; running values stay unknown, nothing is resolved."""

        for document in (snapshot.config, snapshot.traced.baseline):
            if document is not None and not settings_catalog.proxy_is_valid(document):
                raise ConfigUnavailable("proxy")
        return settings_catalog.catalog(
            snapshot.traced, preset=self._command_preset(snapshot.config),
            profiles=self._agent_profiles(snapshot.config), active_config=snapshot.runtime.active_config,
            config_revision=snapshot.config_revision)

    @staticmethod
    def _bounded_json(path: Path, limit: int) -> Any:
        with path.open("rb") as handle:
            raw = handle.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("file exceeds the read budget")
        try:  # Strict like the policy loader: a repeated field is ambiguous, too deep is unreadable.
            return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=command_policy._unique_pairs)
        except RecursionError:
            raise ValueError("document nests too deeply") from None

    def _command_preset(self, config: dict[str, Any]) -> settings_catalog.Item:
        """The preset name the command policy selects; the rules themselves are not validated."""

        failed = settings_catalog.Item(None, "读取失败", errors=[("command_policy_unreadable", "命令策略文件无法读取，或选择的预设不存在。")])
        try:
            base = self._bounded_json(command_policy.defaults_path(), _COMMAND_POLICY_MAX_BYTES)
            presets = {command_policy.command_name(name) for name in base["presets"]}
            default = command_policy.command_name(base["default_preset"])
            raw = config.get("commandPolicyPath")
            local: Any = {}
            if isinstance(raw, str) and raw:
                try:
                    local = self._bounded_json(Path(raw), _COMMAND_POLICY_MAX_BYTES)
                except FileNotFoundError:
                    local = {}
            if not isinstance(local, dict):
                return failed
            chosen = command_policy.command_name(local.get("preset", default))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, command_policy.CommandPolicyError):
            return failed
        if chosen not in presets or default not in presets:
            return failed
        return settings_catalog.Item(chosen, chosen, "policy_file" if "preset" in local else "defaults", default)

    @staticmethod
    def _agent_profiles(config: dict[str, Any]) -> settings_catalog.Item:
        """What the profile file defines; no registry is built and no provider or secret is touched."""

        raw = config.get("agentProfilesPath")
        if not isinstance(raw, str) or not raw:
            return settings_catalog.Item({"status": "not_configured"}, "未配置 Profile 文件（只用内置定义）")
        path = Path(raw)
        invalid = settings_catalog.Item(None, "Profile 文件无效", errors=[("agent_profiles_invalid", "Agent Profile 文件无法读取或格式不正确。")])
        try:
            if path.stat().st_size > _AGENT_PROFILES_MAX_BYTES:
                return invalid
        except FileNotFoundError:
            return settings_catalog.Item(None, "Profile 文件不存在", errors=[("agent_profiles_missing", "Agent Profile 文件不存在。")])
        except OSError:
            return invalid
        try:
            definitions = load_agent_profile_definitions(path)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return invalid
        profiles = [{"name": p["name"], "provider": p["provider"], "enabled": p["enabled"]}
                    for p in definitions.profiles]
        enabled = sum(1 for p in profiles if p["enabled"])
        inherit = definitions.inherit_defaults
        display = f"文件定义 {len(profiles)} 条，其中 {enabled} 条 enabled；继承内置定义：{'是' if inherit else '否'}"
        return settings_catalog.Item({"status": "valid", "inherit_defaults": inherit, "defined": len(profiles),
                                      "enabled": enabled, "profiles": profiles}, display)

    @staticmethod
    def _attention(setup_completed: bool, observed: runtime_probe.RuntimeObservation, storage: dict[str, Any],
                   presets: dict[str, Any]) -> list[dict[str, Any]]:
        """Only confirmed problems; an unknown or disabled fact is shown where it lives, not raised here."""

        items: list[dict[str, Any]] = []

        def add(code: str, severity: str, message: str, page: str) -> None:
            items.append({"code": code, "severity": severity, "message": message, "target_page": page,
                          "request_id": None, "setting_id": None})

        if not setup_completed:
            add("setup_incomplete", "info", "完成首次配置后才能启动服务。", "setup")
        service, tunnel = observed.service, observed.tunnel
        if service["state"] == "failed":
            add(service["reason_code"] or "service_failed", "error", "服务没有正常运行。", "connect")
        elif service["state"] == "running" and tunnel["state"] == "failed":
            add(tunnel["reason_code"] or "tunnel_failed", "error", "Tunnel 尚未就绪，工具调用无法到达本机。", "connect")
        if storage["admission_ready"] is False:
            add(storage["admission_reason"], "warning", "按下次启动配置的预算，历史库已满，新任务可能无法记录。", "settings")
        if presets["reason_code"] == "profile_not_inspectable":
            add("profile_not_inspectable", "info", "控制面不读取 Tunnel profile，当前预设请在 tc 中查看", "presets")
        elif presets["reason_code"] == "runtime_switches_not_located":
            add("runtime_switches_not_located", "info", "控制面尚未定位运行能力声明，当前预设请在本机启动入口查看。", "presets")
        return items

    def bootstrap(self, snapshot: Snapshot, ui_session: dict[str, Any]) -> dict[str, Any]:
        observed, config = snapshot.runtime, snapshot.config
        return {
            "api_base": contract.API_BASE,
            "ui": {"version": __version__, "sse_supported": True},
            "ui_session": ui_session,
            "instance": {
                "instance_id": self.instance_id, "platform": self.platform,
                "workspace": self._workspace(config), "setup_completed": self._setup_completed(config),
            },
            "runtime": self._runtime_summary(observed),
            "server_revision": snapshot.server_revision,
            "config_revision": snapshot.config_revision,
            "capabilities": self.capabilities(config),
            "platform_capabilities": dict(contract.PLATFORM_BASELINES[self.platform]),
            "retry_after_ms": None,
        }

    @staticmethod
    def capabilities(config: dict[str, Any]) -> dict[str, Any]:
        """Read catalogues and runtime facts; configuration changes remain closed."""

        def action(read: bool, names: tuple[str, ...], reason: str) -> dict[str, Any]:
            return {"read": read, "actions": dict.fromkeys(names, False), "reason": reason}

        def feature(configured: bool, off_reason: str = "not_configured") -> dict[str, Any]:
            if not configured:
                return {"status": "unavailable", "reason": off_reason}
            return {"status": "planned", "reason": _NOT_IMPLEMENTED}

        media = config.get("media") or {}
        attachments = media.get("attachments") or {}
        history = (config.get("persistence") or {}).get("enabled") is True
        try:
            records = CaptureSettings.parse(config.get("observability")).mode != "off"
        except (ValueError, TypeError):
            records = False
        return {
            "dashboard": action(True, (), None),
            "environment": action(True, (), None),
            "settings": {"catalog": True, "prepare": False, "commit": False, "reason": "read_only_phase"},
            "presets": {"catalog": True, "prepare": False, "commit": False, "reason": "read_only_phase"},
            "connection": {"catalog": True, "prepare": False, "commit": False, "reason": "read_only_phase"},
            "secrets": {"write": False, "replace": False, "read": False, "reason": _NOT_IMPLEMENTED},
            "runtime": action(True, contract.LIFECYCLE_ACTIONS, "read_only_phase"),
            # Requests come from the history store and the execution records; either is enough.
            "requests": action(history or records, ("cancel",),
                               "read_only_phase" if history or records else "persistence_disabled"),
            "approvals": action(False, ("respond",), _NOT_IMPLEMENTED),
            "diagnostics": action(True, ("export",), "read_only_phase"),
            "events": feature(True),
            "runtime_history": feature(bool((config.get("persistence") or {}).get("enabled")), "persistence_disabled"),
            "execution_history": feature((config.get("observability") or {}).get("mode", "off") != "off"),
            "agent_sessions": feature(True),
            "media": {"images": feature(bool(media.get("images"))),
                      "attachment_imports": feature(attachments.get("mode", "off") != "off"),
                      "file_exports": feature(bool(media.get("exports")))},
        }
