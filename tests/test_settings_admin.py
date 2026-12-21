from __future__ import annotations

import json
from pathlib import Path

from tiancheng_mcp.settings_admin import build_catalog, query_catalog


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    (tmp_path / "config").mkdir()
    (tmp_path / "workspace").mkdir()
    defaults = {
        "version": 1,
        "workspace": "workspace",
        "python": "python",
        "commandPolicyPath": "config/command-policy.local.json",
        "accessPolicyPath": "config/access-policy.json",
        "agentProfilesPath": "config/agent-profiles.json",
        "media": {"images": True, "exports": False, "attachments": {"mode": "off", "hosts": ["files.oaiusercontent.com"]}},
        "proxy": {"http": "", "https": "", "agent": "off"},
        "persistence": {"enabled": False},
    }
    (tmp_path / "config" / "launcher.defaults.json").write_text(json.dumps(defaults), encoding="utf-8")
    local = tmp_path / "config" / "launcher.local.json"
    local.write_text(json.dumps({"proxy": {"https": "http://user:secret@127.0.0.1:7890"}, "media": {"exports": True}}), encoding="utf-8")
    return tmp_path, local


def test_catalog_has_stable_descriptors_and_distinguishes_next_start(tmp_path: Path) -> None:
    root, local = _setup(tmp_path)
    catalog = build_catalog(root, local)
    assert catalog["schema_version"] == 1
    assert catalog["runtime"]["status"] == "runtime_unknown"
    ids = {item["id"] for item in catalog["settings"]}
    assert {"instance.workspace", "media.exports", "agent.proxy.mode", "records.persistence.enabled"} <= ids
    exports = next(item for item in catalog["settings"] if item["id"] == "media.exports")
    assert exports["next_start"] is True
    assert exports["pending_restart"] is None
    assert exports["source"] == str(local.resolve())


def test_catalog_redacts_proxy_credentials_and_supports_queries(tmp_path: Path) -> None:
    root, local = _setup(tmp_path)
    catalog = build_catalog(root, local)
    proxy = next(item for item in catalog["settings"] if item["id"] == "connection.proxy.https")
    encoded = json.dumps(catalog, ensure_ascii=False)
    assert "secret" not in encoded and "user@" not in encoded
    assert proxy["value"] == "http://127.0.0.1:7890"
    assert len(query_catalog(catalog, "find", "附件" )["settings"]) >= 1
    assert query_catalog(catalog, "explain", "media.exports")["risk"] == "high"


def test_catalog_validate_is_read_only(tmp_path: Path) -> None:
    root, local = _setup(tmp_path)
    before = local.read_bytes()
    report = query_catalog(build_catalog(root, local), "validate")
    assert report["valid"] is True
    assert local.read_bytes() == before


def test_cli_keeps_coarse_sources_over_the_shared_description(tmp_path: Path) -> None:
    from tiancheng_mcp.runtime_config import launcher_config
    from tiancheng_mcp.settings_admin import describe

    root, local = _setup(tmp_path)
    catalog = build_catalog(root, local)
    entries = describe(launcher_config(root, local), profile_summary=None)
    keep = ("id", "category", "label", "scope", "risk", "explanation", "apply_mode", "depends_on")
    assert [{k: d[k] for k in keep} for d in catalog["settings"]] == [{k: e[k] for k in keep} for e in entries]
    settings = {item["id"]: item for item in catalog["settings"]}
    # The CLI's source is per top-level key: images is inherited from defaults yet still names the local file.
    assert settings["media.images"]["source"] == str(local.resolve())
    assert settings["connection.proxy.https"]["value"] == "http://127.0.0.1:7890"
