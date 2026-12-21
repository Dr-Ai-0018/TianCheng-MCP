"""Read-only environment checks behind GET /api/v1/environment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform as host_platform
import signal
import subprocess
import sys
import threading
import time

import pytest

from tiancheng_mcp.control_api import environment_probe, schemas
from tiancheng_mcp.control_api.environment_probe import EnvironmentProbe, VersionProbe
from tiancheng_mcp.control_api.read_model import ReadModel

AT = "2026-10-26T00:00:00.000Z"
VERSIONS = {"pwsh": "7.4.6", "uv": "0.5.11", "git": "2.47.1"}


class FakeTools:
    """``which`` and ``--version`` stand-ins that record every probed executable."""

    def __init__(self, missing=(), outcomes=None, python="3.12.7") -> None:
        self.missing, self.outcomes, self.python = set(missing), dict(outcomes or {}), python
        self.probed: list[str] = []

    def which(self, name: str) -> str | None:
        return None if name in self.missing else f"/usr/bin/{name}"

    def version(self, executable: str) -> VersionProbe:
        self.probed.append(executable)
        name = Path(executable).name
        if name in self.outcomes:
            return self.outcomes[name]
        return VersionProbe("ok", VERSIONS.get(name, self.python))

    def probe(self, platform: str = "windows") -> EnvironmentProbe:
        return EnvironmentProbe(platform, which=self.which, version=self.version)


@pytest.fixture
def setup(tmp_path: Path) -> dict:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = tmp_path / "tools" / "tunnel-client.exe"
    client.parent.mkdir()
    client.write_bytes(b"MZ")
    python = tmp_path / "venv" / "python.exe"
    python.parent.mkdir()
    python.write_bytes(b"")
    config_dir = tmp_path / "install" / "config"
    config_dir.mkdir(parents=True)
    config = {"workspace": str(workspace), "tunnelClient": str(client), "python": str(python)}
    return {"config": config, "config_dir": config_dir, "state_dir": tmp_path / "install" / "state",
            "client": client, "python": python, "workspace": workspace}


def _checks(tools: FakeTools, setup: dict, platform: str = "windows", **config) -> dict[str, dict]:
    data = environment_probe.environment(tools.probe(platform), {**setup["config"], **config},
                                         config_dir=setup["config_dir"], state_dir=setup["state_dir"], at=AT)
    assert schemas.validate("Environment", data) == []
    assert data["workspace_candidates"] == [] and data["tunnel_client_candidates"] == []
    return {check["check_id"]: check for check in data["checks"]}


def test_a_ready_windows_machine(setup) -> None:
    checks = _checks(FakeTools(), setup)
    assert list(checks) == ["powershell", "python", "uv", "git", "tunnel_client", "config_dir"]
    assert {k: c["state"] for k, c in checks.items()} == dict.fromkeys(checks, "ready")
    assert checks["python"]["version"] == "3.12.7" and checks["powershell"]["version"] == "7.4.6"
    assert checks["git"]["required"] is False
    assert all(c["checked_at"] == AT for c in checks.values())
    assert checks["config_dir"]["path"] == {"label": "配置目录", "path": None, "sensitivity": "sensitive"}


def test_the_tunnel_client_is_looked_at_but_never_run(setup) -> None:
    tools = FakeTools()
    checks = _checks(tools, setup)
    assert str(setup["client"]) not in tools.probed
    assert sorted(Path(p).name for p in tools.probed) == ["git", "pwsh", "python.exe", "uv"]
    assert checks["tunnel_client"]["version"] is None
    assert checks["tunnel_client"]["path"]["path"] == str(setup["client"])
    assert _checks(tools, setup, tunnelClient="")["tunnel_client"]["reason_code"] == "not_configured"
    missing = _checks(tools, setup, tunnelClient=str(setup["client"]) + ".gone")["tunnel_client"]
    assert (missing["state"], missing["reason_code"]) == ("missing", "not_found")


@pytest.mark.parametrize(("outcome", "state", "reason"), [
    (VersionProbe("timeout"), "unknown", "probe_timeout"),
    (VersionProbe("failed"), "failed", "probe_failed"),
    (VersionProbe("ok", None), "warning", "version_unrecognized"),
])
def test_probe_outcomes_become_check_states(setup, outcome, state, reason) -> None:
    check = _checks(FakeTools(outcomes={"uv": outcome}), setup)["uv"]
    assert (check["state"], check["reason_code"], check["version"]) == (state, reason, None)


def test_missing_tools_and_python_versions(setup) -> None:
    checks = _checks(FakeTools(missing={"pwsh", "git"}, python="3.11.9"), setup)
    assert (checks["powershell"]["state"], checks["powershell"]["reason_code"]) == ("missing", "not_found")
    assert (checks["git"]["state"], checks["git"]["required"]) == ("missing", False)
    assert (checks["python"]["state"], checks["python"]["reason_code"]) == ("warning", "version_too_old")
    assert checks["python"]["version"] == "3.11.9"
    assert _checks(FakeTools(), setup, python="")["python"]["reason_code"] == "not_configured"
    gone = _checks(FakeTools(), setup, python=str(setup["python"]) + ".gone")["python"]
    assert (gone["state"], gone["reason_code"]) == ("missing", "not_found")


def test_config_directory_inside_the_workspace_is_a_warning(setup) -> None:
    inside = setup["workspace"] / "config"
    inside.mkdir()
    check = _checks(FakeTools(), {**setup, "config_dir": inside})["config_dir"]
    assert (check["state"], check["reason_code"]) == ("warning", "inside_workspace")
    gone = _checks(FakeTools(), {**setup, "config_dir": setup["workspace"] / "nope"})["config_dir"]
    assert (gone["state"], gone["reason_code"]) == ("missing", "not_found")


def test_linux_has_no_powershell_check_and_reports_the_state_directory(setup) -> None:
    checks = _checks(FakeTools(), setup, platform="linux")
    assert "powershell" not in checks
    assert (checks["state_dir_mode"]["state"], checks["state_dir_mode"]["reason_code"]) == ("not_checked", "not_found")


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes and execute bits")
def test_linux_modes_and_execute_bit(setup) -> None:
    setup["state_dir"].mkdir(mode=0o755)
    os.chmod(setup["state_dir"], 0o755)
    os.chmod(setup["client"], 0o644)
    checks = _checks(FakeTools(), setup, platform="linux")
    assert checks["state_dir_mode"]["reason_code"] == "mode_not_0700"
    assert checks["state_dir_mode"]["explanation"] == "期望 0700，当前 0755"
    assert checks["tunnel_client"]["reason_code"] == "not_executable"
    os.chmod(setup["state_dir"], 0o700)
    os.chmod(setup["client"], 0o755)
    checks = _checks(FakeTools(), setup, platform="linux")
    assert checks["state_dir_mode"]["state"] == checks["tunnel_client"]["state"] == "ready"


# ------------------------------------------------------------- real probe

def _child(monkeypatch, script: str) -> dict:
    """Run ``script`` under this Python in place of the probed tool, keeping every other Popen argument."""

    real, seen = subprocess.Popen, {}

    def popen(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        seen["proc"] = real([sys.executable, "-c", script], **kwargs)
        return seen["proc"]

    monkeypatch.setattr(environment_probe.subprocess, "Popen", popen)
    return seen


def test_version_probe_runs_a_fixed_argv_without_shell_or_stdin(monkeypatch) -> None:
    seen = _child(monkeypatch, "print('uv 0.5.11 (c4d0caa 2024-12-19)')")
    assert environment_probe.probe_version("uv") == VersionProbe("ok", "0.5.11")
    assert seen["argv"] == ["uv", "--version"]
    assert seen["stdin"] is subprocess.DEVNULL and "shell" not in seen
    assert seen["proc"].returncode == 0 and seen["proc"].stdout.closed and seen["proc"].stderr.closed


def test_version_probe_does_not_inherit_credentials(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("CONTROL_PLANE_API_KEY", "secret")
    monkeypatch.setenv("TIANCHENG_WORKSPACE", "private")
    seen = _child(monkeypatch, "print('uv 0.5.11')")
    assert environment_probe.probe_version("uv") == VersionProbe("ok", "0.5.11")
    assert seen["env"]["PATH"] == os.environ["PATH"]
    assert {"OPENAI_API_KEY", "CONTROL_PLANE_API_KEY", "TIANCHENG_WORKSPACE"}.isdisjoint(seen["env"])


def test_version_probe_failures(monkeypatch, tmp_path) -> None:
    assert environment_probe.probe_version(str(tmp_path / "missing.exe")) == VersionProbe("failed")
    seen = _child(monkeypatch, "import sys; print('uv 0.5.11'); sys.exit(3)")
    assert environment_probe.probe_version("uv") == VersionProbe("failed")
    assert seen["proc"].returncode == 3


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_endless_output_is_cut_off_and_the_child_reaped(monkeypatch, stream) -> None:
    monkeypatch.setattr(environment_probe, "VERSION_TIMEOUT_SECONDS", 30.0)
    seen = _child(monkeypatch, f"import sys\nwhile True: sys.{stream}.buffer.write(b'1.2.3 ' * 8192)")
    started = time.monotonic()
    assert environment_probe.probe_version("uv") == VersionProbe("failed")
    assert time.monotonic() - started < 10, "overflow must not wait for the timeout"
    assert seen["proc"].returncode is not None


def test_a_hung_tool_times_out_and_is_reaped(monkeypatch) -> None:
    monkeypatch.setattr(environment_probe, "VERSION_TIMEOUT_SECONDS", 0.5)
    seen = _child(monkeypatch, "import time\nprint('uv 0.5.11', flush=True)\ntime.sleep(60)")
    started = time.monotonic()
    assert environment_probe.probe_version("uv") == VersionProbe("timeout")
    assert time.monotonic() - started < 5
    assert seen["proc"].returncode is not None


def test_finite_output_over_the_cap_is_never_a_success(monkeypatch) -> None:
    _child(monkeypatch, "import sys\nsys.stdout.write('1.2.3 ' * 1000)")
    assert environment_probe.probe_version("uv") == VersionProbe("failed")


class Exited:
    def poll(self) -> int:
        return 0


def test_a_child_that_exited_after_writing_too_much_is_an_overflow(monkeypatch) -> None:
    # The window a real child can hit: it has already exited cleanly, with more than the cap still buffered.
    monkeypatch.setattr(environment_probe, "_read_ready", Pipe(environment_probe._VERSION_OUTPUT_BYTES + 900))
    assert environment_probe._collect(Exited(), {0: bytearray()}) == "overflow"


def test_a_grandchild_holding_the_pipes_leaves_nothing_behind(monkeypatch, tmp_path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    seen = _child(monkeypatch, (
        "import subprocess, sys\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " stdout=sys.stdout, stderr=sys.stderr)\n"
        f"open({str(pid_file)!r}, 'w').write(str(g.pid))\n"
        "print('uv 0.5.11', flush=True)\n"))
    threads = threading.active_count()
    started = time.monotonic()
    try:
        assert environment_probe.probe_version("uv") == VersionProbe("ok", "0.5.11")
        assert time.monotonic() - started < environment_probe.VERSION_TIMEOUT_SECONDS
        assert seen["proc"].stdout.closed and seen["proc"].stderr.closed
        assert threading.active_count() == threads
    finally:
        os.kill(int(pid_file.read_text()), signal.SIGTERM)


class Pipe:
    """Stands in for ``_read_ready``: ``size`` bytes, served in whatever pieces are asked for, then EOF."""

    def __init__(self, size: int) -> None:
        self.left, self.asked = size, []

    def __call__(self, fd: int, n: int) -> bytes | None:
        if not self.left:
            return None
        self.asked.append(n)
        n = min(n, self.left)
        self.left -= n
        return b"9" * n


def test_drain_never_reads_past_one_byte_over_the_cap(monkeypatch) -> None:
    cap = environment_probe._VERSION_OUTPUT_BYTES
    monkeypatch.setattr(environment_probe, "_read_ready", pipe := Pipe(10 * cap))
    kept = bytearray()
    assert environment_probe._drain(0, kept) is True
    assert len(kept) == cap + 1 and sum(pipe.asked) == cap + 1

    monkeypatch.setattr(environment_probe, "_read_ready", pipe := Pipe(cap))
    kept = bytearray()
    assert environment_probe._drain(0, kept) is False
    assert len(kept) == cap


def test_version_probe_reads_this_python() -> None:
    assert environment_probe.probe_version(sys.executable) == VersionProbe("ok", host_platform.python_version())


# ------------------------------------------------------------------ cache

class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def test_checks_are_cached_per_config_revision(tmp_path, setup) -> None:
    root = tmp_path / "install"
    repo = Path(__file__).resolve().parents[1]
    (root / "config" / "launcher.defaults.json").write_bytes((repo / "config" / "launcher.defaults.json").read_bytes())
    local = root / "config" / "launcher.local.json"
    local.write_text(json.dumps(setup["config"]), encoding="utf-8")
    tools, clock = FakeTools(), Clock()
    model = ReadModel(root, local, platform="windows", environ={}, clock=clock, environment=tools.probe())

    first = model.environment(model.snapshot())
    clock.now += 10
    assert model.environment(model.snapshot()) is first
    assert len(tools.probed) == 4

    clock.now += 25
    later = model.environment(model.snapshot())
    assert later is not first and len(tools.probed) == 8

    local.write_text(json.dumps({**setup["config"], "tunnelClient": ""}), encoding="utf-8")
    changed = model.environment(model.snapshot())
    assert changed["checks"][4]["reason_code"] == "not_configured" and len(tools.probed) == 12
