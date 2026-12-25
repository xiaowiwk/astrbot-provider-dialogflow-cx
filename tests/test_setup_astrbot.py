from __future__ import annotations

import json
from pathlib import Path

from scripts.setup_astrbot import patch_astrbot_cmd_config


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
