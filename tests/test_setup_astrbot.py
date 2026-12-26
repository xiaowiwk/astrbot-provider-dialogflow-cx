from __future__ import annotations

import ast
import asyncio
import json
import re
from pathlib import Path

from scripts import setup_astrbot
from scripts.setup_astrbot import normalize_proxy_input, patch_astrbot_cmd_config

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_setup_astrbot_has_zero_third_party_top_level_imports() -> None:
    source = (REPO_ROOT / "scripts" / "setup_astrbot.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"cx_client", "google", "httpx", "requests"}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden


def test_patch_astrbot_cmd_config_creates_backup_and_is_idempotent(tmp_path: Path) -> None:
    cmd_cfg = tmp_path / "cmd_config.json"
    cmd_cfg.write_text(
        json.dumps({"platform": [], "provider": [], "provider_sources": []}),
        encoding="utf-8",
    )

    env = {
        "CX_KEY_FILE": "gcp-cx-key.json",
        "CX_PROJECT_ID": "demo-proj",
        "CX_AGENT_ID": "demo-agent",
        "CX_LOCATION": "global",
        "CX_LANGUAGE_CODE": "zh-cn",
    }

    # Dry-run must not modify file or create backup.
    dry_actions = patch_astrbot_cmd_config(
        cmd_cfg,
        env=env,
        proxy="http://127.0.0.1:7890",
        ffmpeg_path="",
        dry_run=True,
    )
    assert all(a.startswith("[dry-run]") for a in dry_actions)
    assert list(tmp_path.glob("*.bak")) == []

    # Real run writes config and backup cleanly.
    patch_astrbot_cmd_config(
        cmd_cfg,
        env=env,
        proxy="http://127.0.0.1:7890",
        ffmpeg_path="",
        enable_cx_stt=False,
        dry_run=False,
    )
    assert len(list(tmp_path.glob("*.bak"))) == 1
    data = json.loads(cmd_cfg.read_text(encoding="utf-8"))
    assert data["agent"]["config"]["model"]["provider_id"] == "dialogflow_cx/dialogflow-cx-playbook"
    assert not any(p["id"] == "dialogflow_cx_stt" for p in data["provider"])


def test_patch_astrbot_cmd_config_preserves_existing_credentials_on_rerun(tmp_path: Path) -> None:
    cmd_cfg = tmp_path / "cmd_config.json"
    cmd_cfg.write_text(
        json.dumps(
            {
                "platform": [],
                "provider": [],
                "provider_sources": [
                    {
                        "id": "dialogflow_cx",
                        "type": "dialogflow_cx_chat_completion",
                        "cx_key_file": "/secure/custom-key.json",
                        "cx_project_id": "existing-proj",
                        "cx_agent_id": "existing-agent",
                        "cx_location": "us-central1",
                        "proxy": "http://127.0.0.1:7890",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    patch_astrbot_cmd_config(
        cmd_cfg,
        env={},
        proxy="",
        ffmpeg_path="",
        dry_run=False,
    )
    data = json.loads(cmd_cfg.read_text(encoding="utf-8"))
    src = next(s for s in data["provider_sources"] if s["id"] == "dialogflow_cx")
    assert src["cx_key_file"] == "/secure/custom-key.json"
    assert src["cx_project_id"] == "existing-proj"
    assert src["cx_agent_id"] == "existing-agent"
    assert src["cx_location"] == "us-central1"
    assert src["proxy"] == "http://127.0.0.1:7890"


def test_cli_main_accepts_credentials_and_direct_proxy_sentinel(tmp_path: Path, monkeypatch) -> None:
    astrbot_dir = tmp_path / "AstrBot"
    data_dir = astrbot_dir / "data"
    (data_dir / "plugins" / setup_astrbot.PLUGIN_FOLDER_NAME).mkdir(parents=True)
    cmd_cfg = data_dir / "cmd_config.json"
    cmd_cfg.write_text(json.dumps({"provider": [], "provider_sources": []}), encoding="utf-8")

    key_file = tmp_path / "sa.json"
    key_file.write_text(json.dumps({"project_id": "inferred-proj"}), encoding="utf-8")

    monkeypatch.setattr(setup_astrbot, "load_env_file", lambda _p: {})
    assert normalize_proxy_input("无") == ""
    assert normalize_proxy_input("direct") == ""
    assert normalize_proxy_input("http://127.0.0.1:7897") == "http://127.0.0.1:7897"

    rc = setup_astrbot.main(
        [
            "--astrbot-dir",
            str(astrbot_dir),
            "--key-file",
            str(key_file),
            "--agent-id",
            "agent-xyz",
            "--proxy",
            "无",
            "--skip-deps",
        ]
    )
    assert rc == 0
    data = json.loads(cmd_cfg.read_text(encoding="utf-8"))
    src = next(s for s in data["provider_sources"] if s["id"] == "dialogflow_cx")
    assert src["cx_key_file"] == str(key_file)
    assert src["cx_project_id"] == "inferred-proj"
    assert src["cx_agent_id"] == "agent-xyz"
    assert src["proxy"] == ""


def test_run_doctor_passes_when_optional_deps_and_webui_absent(tmp_path: Path, monkeypatch, capsys) -> None:
    astrbot_dir = tmp_path / "AstrBot"
    plugin_dir = astrbot_dir / "data" / "plugins" / setup_astrbot.PLUGIN_FOLDER_NAME
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "main.py").write_text("# stub\n", encoding="utf-8")

    key_file = tmp_path / "sa.json"
    key_file.write_text(json.dumps({"project_id": "demo-proj"}), encoding="utf-8")
    (astrbot_dir / "data" / "cmd_config.json").write_text(
        json.dumps(
            {
                "provider_sources": [
                    {
                        "id": "dialogflow_cx",
                        "type": "dialogflow_cx_chat_completion",
                        "cx_key_file": str(key_file),
                        "cx_project_id": "demo-proj",
                        "cx_agent_id": "demo-agent",
                        "proxy": "",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        setup_astrbot,
        "probe_python_modules",
        lambda _py, _mods: {
            "google.oauth2": True,
            "httpx": True,
            "requests": True,
            "ddgs": False,
            "rapidocr_onnxruntime": False,
        },
    )
    monkeypatch.setattr(setup_astrbot, "is_port_listening", lambda _h, _p: False)

    async def _fake_probe(_dir, _py, proxy_override=None):
        return True, "120 ms，代理=直连"

    monkeypatch.setattr(setup_astrbot, "_probe_cx_connectivity", _fake_probe)

    rc = asyncio.run(setup_astrbot.run_doctor(astrbot_dir))
    out = capsys.readouterr().out
    assert rc == 0
    assert "[INFO] 免 Key 搜索 (ddgs): 未安装（可选）" in out
    assert "[INFO] 本地 OCR (rapidocr): 未安装（可选）" in out
    assert "[PASS] Dialogflow CX 实时连通: 120 ms，代理=直连" in out


def test_project_versions_stay_in_sync() -> None:
    meta_text = (REPO_ROOT / "metadata.yaml").read_text(encoding="utf-8")
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    main_text = (REPO_ROOT / "main.py").read_text(encoding="utf-8")

    meta_ver = re.search(r"^version:\s*([0-9]+\.[0-9]+\.[0-9]+)\s*$", meta_text, re.M)
    pyproject_ver = re.search(r'^version\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"\s*$', pyproject_text, re.M)
    main_ver = re.search(r'@register\([\s\S]*?"([0-9]+\.[0-9]+\.[0-9]+)",\s*\)', main_text)

    assert meta_ver and pyproject_ver and main_ver
    assert meta_ver.group(1) == pyproject_ver.group(1) == main_ver.group(1)


def test_probe_python_modules_handles_missing_parent_package() -> None:
    import sys

    result = setup_astrbot.probe_python_modules(
        Path(sys.executable),
        ["json", "nonexistent_parent_pkg_xyz.submod"],
    )
    assert result == {"json": True, "nonexistent_parent_pkg_xyz.submod": False}


def test_parse_console_url_and_cli_console_url_option(tmp_path: Path, monkeypatch) -> None:
    url = (
        "https://conversational-agents.cloud.google.com/projects/my-proj-123"
        "/locations/us-central1/agents/11111111-2222-3333-4444-555555555555/playbooks"
    )
    parsed = setup_astrbot.parse_console_url(url)
    assert parsed == {
        "project_id": "my-proj-123",
        "location": "us-central1",
        "agent_id": "11111111-2222-3333-4444-555555555555",
    }

    astrbot_dir = tmp_path / "AstrBot"
    data_dir = astrbot_dir / "data"
    (data_dir / "plugins" / setup_astrbot.PLUGIN_FOLDER_NAME).mkdir(parents=True)
    cmd_cfg = data_dir / "cmd_config.json"
    cmd_cfg.write_text(json.dumps({"provider": [], "provider_sources": []}), encoding="utf-8")

    monkeypatch.setattr(setup_astrbot, "load_env_file", lambda _p: {})
    rc = setup_astrbot.main(
        [
            "--astrbot-dir",
            str(astrbot_dir),
            "--key-file",
            "/tmp/sa.json",
            "--console-url",
            url,
            "--proxy",
            "无",
            "--skip-deps",
        ]
    )
    assert rc == 0
    data = json.loads(cmd_cfg.read_text(encoding="utf-8"))
    src = next(s for s in data["provider_sources"] if s["id"] == "dialogflow_cx")
    assert src["cx_project_id"] == "my-proj-123"
    assert src["cx_location"] == "us-central1"
    assert src["cx_agent_id"] == "11111111-2222-3333-4444-555555555555"
