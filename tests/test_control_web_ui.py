"""Phase C1: the web UI served by the control plane, its fixture mode and its boundaries."""
from __future__ import annotations

import http.client
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading

import pytest

from tiancheng_mcp.control_api import contract
from tiancheng_mcp.control_api.read_model import ReadModel
from tiancheng_mcp.control_api.server import ControlPlane

REPO = Path(__file__).resolve().parents[1]
WEB = REPO / "src" / "tiancheng_mcp" / "control_api" / "web"
SOURCES = sorted(p for p in WEB.rglob("*") if p.suffix in (".mjs", ".html", ".css") and p.name != "fixtures.mjs")


@pytest.fixture
def plane(tmp_path: Path):
    root = tmp_path / "install"
    (root / "config").mkdir(parents=True)
    (root / "config" / "launcher.defaults.json").write_bytes((REPO / "config" / "launcher.defaults.json").read_bytes())
    local = root / "config" / "launcher.local.json"
    local.write_text(json.dumps({"workspace": str(tmp_path)}), encoding="utf-8")
    server = ControlPlane(ReadModel(root, local, platform="windows", environ={}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.close()
    thread.join(5)


def _get(plane: ControlPlane, path: str) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", plane.port, timeout=10)
    try:
        connection.request("GET", path, headers={"Host": f"127.0.0.1:{plane.port}"})
        response = connection.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        connection.close()


def test_node_unit_tests_pass() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; the UI logic tests need Node 20+")
    result = subprocess.run([node, "--test", str(REPO / "tests" / "web" / "control_ui.test.mjs")], cwd=REPO,
                            capture_output=True, text=True, encoding="utf-8", timeout=180)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]


def test_fixture_bundle_matches_the_frozen_fixtures() -> None:
    spec = importlib.util.spec_from_file_location("bundle", REPO / "scripts" / "build_web_fixture_bundle.py")
    bundle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bundle)
    assert (WEB / "fixtures.mjs").read_text(encoding="utf-8") == bundle.render(), \
        "run scripts/build_web_fixture_bundle.py after changing tests/fixtures/web_api_v1"


def test_page_is_the_real_ui_with_the_nonce_in_its_meta(plane: ControlPlane) -> None:
    status, headers, body = _get(plane, "/")
    page = body.decode("utf-8")
    assert status == 200 and headers["content-type"].startswith("text/html")
    assert f'<meta name="{contract.NONCE_META_NAME}" content="{plane._nonce}">' in page
    assert '<script type="module" src="app.mjs"></script>' in page and "tc:session" not in page
    policy = headers["content-security-policy"]
    for directive in ("default-src 'none'", "script-src 'self'", "style-src 'self'", "img-src 'self' data:",
                      "connect-src 'self'", "frame-ancestors 'none'"):
        assert directive in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy


def test_every_asset_the_page_references_is_served_with_its_type(plane: ControlPlane) -> None:
    referenced = set(re.findall(r'(?:href|src)="([^"]+)"', (WEB / "index.html").read_text(encoding="utf-8")))
    for source in WEB.rglob("*.mjs"):
        for target in re.findall(r"from '(\.[^']+)'", source.read_text(encoding="utf-8")):
            referenced.add((source.parent / target).resolve().relative_to(WEB.resolve()).as_posix())
    referenced.discard("fixtures.mjs")
    for path in sorted(referenced):
        status, headers, body = _get(plane, "/" + path.lstrip("./"))
        assert status == 200, path
        expected = "text/css" if path.endswith(".css") else "text/javascript"
        assert headers["content-type"].startswith(expected) and headers["cache-control"] == "no-store"
        assert plane._nonce.encode() not in body


@pytest.mark.parametrize("path", ["/fixtures.mjs", "/index.html", "/../server.py", "/pages/../fixtures.mjs",
                                  "/web/app.mjs", "/app.mjs?x", "/APP.MJS", "/ui/preview.js"])
def test_the_fixture_bundle_and_anything_unlisted_is_not_served(plane: ControlPlane, path: str) -> None:
    status, _, body = _get(plane, path)
    if path == "/app.mjs?x":
        assert status == 200  # query strings are ignored, not a different file
        return
    assert status == 404 and json.loads(body)["errors"][0]["code"] == "UNKNOWN_ROUTE"


def test_only_the_api_client_touches_the_network() -> None:
    for path in SOURCES:
        text = path.read_text(encoding="utf-8")
        if path.name != "api.mjs":
            assert not re.search(r"\bfetch\(|EventSource|XMLHttpRequest|WebSocket", text), path.name
    for page in (WEB / "pages").glob("*.mjs"):
        assert "api.mjs" not in page.read_text(encoding="utf-8"), f"{page.name} imports the network client"


def test_no_inline_script_style_or_external_resource() -> None:
    for path in SOURCES:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r'\sstyle="', text), f"{path.name} uses an inline style (blocked by CSP)"
        assert not re.search(r"\son[a-z]+=\"", text), f"{path.name} uses an inline event handler"
        assert not re.search(r"https?://(?!www\.w3\.org/2000/svg)", text), f"{path.name} loads or links an external URL"
    page = (WEB / "index.html").read_text(encoding="utf-8")
    assert re.findall(r"<script[^>]*>([^<]*)</script>", page) == [""]


def test_pages_render_dtos_and_never_the_prototype_sample_state() -> None:
    for path in SOURCES:
        text = path.read_text(encoding="utf-8")
        for name in ("REQS", "SETTINGS", "CAPS", "PRESETS", "OVERRIDES", "STREAM_SCRIPT", "LOG_SEED", "ENV_CHECKS", "S.scenario"):
            assert not re.search(rf"\b{re.escape(name)}\b", text), f"{path.name} still uses prototype state {name}"
        assert "launcher.local.json" not in text and "config/" not in text, f"{path.name} names a raw config path"
