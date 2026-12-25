"""Idempotent, backup-first AstrBot deployment & health-check helper.

Goal: keep manual work down to obtaining the GCP key (gcp-cx-key.json) and filling
project/agent IDs; an AI assistant or user can run this script to link the plugin,
patch cmd_config.json safely, install optional extras, and verify connectivity.

Examples:
    # Read-only health check
    python scripts/setup_astrbot.py --astrbot-dir /path/to/AstrBot --doctor

    # Preview changes without touching files
    python scripts/setup_astrbot.py --astrbot-dir /path/to/AstrBot --dry-run

    # Apply setup (auto-backs up cmd_config.json before editing)
    python scripts/setup_astrbot.py --astrbot-dir /path/to/AstrBot --install-extras
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from cx_client import (  # noqa: E402
    CXConfig,
    DialogflowCXClient,
    detect_windows_system_proxy,
    load_env_file,
    parse_inline_service_account_json,
    resolve_key_path,
)

PLUGIN_FOLDER_NAME = "astrbot_plugin_dialogflow_cx"
DEFAULT_CHAT_ID = "dialogflow_cx/dialogflow-cx-playbook"


def find_astrbot_python(astrbot_dir: Path) -> Path:
    candidates = [
        astrbot_dir / ".venv" / "Scripts" / "python.exe",
        astrbot_dir / ".venv" / "bin" / "python",
        Path(sys.executable),
    ]
    for path in candidates:
        if path.is_file():
            return path
    return Path(sys.executable)


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    win_default = Path.home() / "AppData" / "Local" / "Programs" / "ffmpeg" / "bin" / "ffmpeg.exe"
    if win_default.is_file():
        return str(win_default)
    return ""


def is_port_listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.6):
            return True
    except OSError:
        return False


def ensure_plugin_link(astrbot_dir: Path, repo_dir: Path, *, dry_run: bool = False) -> str:
    plugins_dir = astrbot_dir / "data" / "plugins"
    target = plugins_dir / PLUGIN_FOLDER_NAME
    if target.exists() or target.is_symlink():
        return f"已存在插件目录：{target}"
    if dry_run:
        return f"[dry-run] 将创建联接 {target} -> {repo_dir}"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    if platform.system() == "Windows":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(target), str(repo_dir)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    else:
        os.symlink(str(repo_dir), str(target), target_is_directory=True)
    return f"已创建插件联接：{target} -> {repo_dir}"


def patch_astrbot_cmd_config(
    cmd_cfg_path: Path,
    *,
    env: dict[str, str],
    proxy: str,
    ffmpeg_path: str,
    enable_cx_stt: bool = False,
    dry_run: bool = False,
) -> list[str]:
    """Idempotently patch AstrBot data/cmd_config.json with automatic backup."""
    actions: list[str] = []
    if not cmd_cfg_path.is_file():
        raise FileNotFoundError(f"未找到 AstrBot 配置文件：{cmd_cfg_path}")

    cfg: dict[str, Any] = json.loads(cmd_cfg_path.read_text(encoding="utf-8-sig"))

    # 1. Upsert provider_sources entry for dialogflow_cx (keep provider form clean)
    sources: list[dict[str, Any]] = cfg.setdefault("provider_sources", [])
    src_payload: dict[str, Any] = {
        "id": "dialogflow_cx",
        "provider": "dialogflow_cx",
        "type": "dialogflow_cx_chat_completion",
        "provider_type": "chat_completion",
        "enable": True,
        "key": [],
        "cx_key_file": env.get("CX_KEY_FILE") or "gcp-cx-key.json",
        "cx_project_id": env.get("CX_PROJECT_ID", ""),
        "cx_location": env.get("CX_LOCATION") or "global",
        "cx_agent_id": env.get("CX_AGENT_ID", ""),
        "cx_language_code": env.get("CX_LANGUAGE_CODE") or "zh-cn",
        "proxy": proxy,
        "timeout": 45,
        "max_system_chars": 2600,
        "max_history_chars": 3500,
        "modalities": ["text", "image"],
    }
    existing_src = next((s for s in sources if s.get("id") == "dialogflow_cx"), None)
    if existing_src is None:
        sources.append(src_payload)
        actions.append("新增 provider_source: dialogflow_cx")
    else:
        for k, v in src_payload.items():
            if k in {"cx_project_id", "cx_agent_id", "cx_key_file"} and not v and existing_src.get(k):
                continue
            existing_src[k] = v
        actions.append("更新 provider_source: dialogflow_cx")

    # 2. Upsert chat provider entry
    providers: list[dict[str, Any]] = cfg.setdefault("provider", [])
    chat_entry = next((p for p in providers if p.get("id") == DEFAULT_CHAT_ID), None)
    chat_payload: dict[str, Any] = {
        "id": DEFAULT_CHAT_ID,
        "enable": True,
        "provider_source_id": "dialogflow_cx",
        "model": "dialogflow-cx-playbook",
        "modalities": ["text", "image"],
    }
    if chat_entry is None:
        providers.append(chat_payload)
        actions.append(f"新增默认对话模型: {DEFAULT_CHAT_ID}")
    else:
        chat_entry.update(chat_payload)
        actions.append(f"更新默认对话模型: {DEFAULT_CHAT_ID}")

    # 3. Set default chat model on agent config
    agent_model = cfg.setdefault("agent", {}).setdefault("config", {}).setdefault("model", {})
    agent_model["provider_id"] = DEFAULT_CHAT_ID
    actions.append(f"设置 agent 默认对话模型为 {DEFAULT_CHAT_ID}")

    # 4. Optional Dialogflow CX STT (opt-in only to avoid unexpected GCP audio charges)
    if enable_cx_stt:
        stt_payload = {
            "id": "dialogflow_cx_stt",
            "provider": "dialogflow_cx",
            "type": "dialogflow_cx_stt",
            "provider_type": "speech_to_text",
            "enable": True,
            "cx_key_file": existing_src.get("cx_key_file", src_payload["cx_key_file"]) if existing_src else src_payload["cx_key_file"],
            "cx_project_id": existing_src.get("cx_project_id", src_payload["cx_project_id"]) if existing_src else src_payload["cx_project_id"],
            "cx_location": src_payload["cx_location"],
            "cx_agent_id": existing_src.get("cx_agent_id", src_payload["cx_agent_id"]) if existing_src else src_payload["cx_agent_id"],
            "cx_language_code": src_payload["cx_language_code"],
            "proxy": proxy,
            "timeout": 45,
            "ffmpeg_path": ffmpeg_path,
        }
        existing_stt = next((p for p in providers if p.get("id") == "dialogflow_cx_stt"), None)
        if existing_stt is None:
            providers.append(stt_payload)
        else:
            existing_stt.update(stt_payload)
        stt_cfg = cfg.setdefault("provider_stt_settings", {})
        stt_cfg["enable"] = True
        stt_cfg["provider_id"] = "dialogflow_cx_stt"
        actions.append("启用可选 Dialogflow CX STT（已显式确认）")

    if dry_run:
        return [f"[dry-run] {item}" for item in actions]

    backup_path = cmd_cfg_path.with_suffix(f".{time.strftime('%Y%m%d_%H%M%S')}.bak")
    shutil.copy2(cmd_cfg_path, backup_path)
    cmd_cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=4), encoding="utf-8")
    actions.insert(0, f"已自动备份原配置到：{backup_path.name}")
    return actions


def install_optional_packages(astrbot_python: Path, *, dry_run: bool = False) -> str:
    pkgs = ["google-auth", "httpx", "requests", "ddgs", "rapidocr-onnxruntime"]
    uv_bin = shutil.which("uv")
    if uv_bin:
        cmd = [uv_bin, "pip", "install", "--python", str(astrbot_python), *pkgs]
    else:
        cmd = [str(astrbot_python), "-m", "pip", "install", *pkgs]
    if dry_run:
        return f"[dry-run] 将安装依赖：{' '.join(pkgs)}"
    subprocess.run(cmd, check=True)
    return f"已安装依赖：{', '.join(pkgs)}"


async def run_doctor(astrbot_dir: Path, proxy_override: str = "") -> int:
    print("=== astrbot-provider-dialogflow-cx 环境体检（脱敏） ===")
    cmd_cfg_path = astrbot_dir / "data" / "cmd_config.json"
    src_cfg: dict[str, Any] = {}
    if cmd_cfg_path.is_file():
        data = json.loads(cmd_cfg_path.read_text(encoding="utf-8-sig"))
        src_cfg = next(
            (s for s in data.get("provider_sources", []) if s.get("type") == "dialogflow_cx_chat_completion"),
            {},
        )

    env = load_env_file(REPO_DIR / "config.env")
    raw_key = str(src_cfg.get("cx_key_file") or env.get("CX_KEY_FILE") or "gcp-cx-key.json").strip()
    inline_info = parse_inline_service_account_json(raw_key)
    key_path = None if inline_info is not None else resolve_key_path(raw_key, [REPO_DIR, astrbot_dir / "data"])
    project_id = str(src_cfg.get("cx_project_id") or env.get("CX_PROJECT_ID") or "").strip()
    agent_id = str(src_cfg.get("cx_agent_id") or env.get("CX_AGENT_ID") or "").strip()
    proxy = proxy_override or str(src_cfg.get("proxy") or env.get("CX_PROXY") or detect_windows_system_proxy() or "")

    ok = True

    def report(name: str, passed: bool, detail: str) -> None:
        nonlocal ok
        if not passed:
            ok = False
        print(f"[{'PASS' if passed else 'FAIL'}] {name}: {detail}")

    report("GCP 凭据", bool(inline_info) or bool(key_path and key_path.is_file()), "内联 JSON" if inline_info else (key_path.name if key_path else "缺失"))
    report("cx_project_id", bool(project_id), "已配置" if project_id else "缺失")
    report("cx_agent_id", bool(agent_id), "已配置" if agent_id else "缺失")
    report("插件安装目录", (astrbot_dir / "data" / "plugins" / PLUGIN_FOLDER_NAME / "main.py").is_file(), PLUGIN_FOLDER_NAME)
    report("免 Key 搜索 (ddgs)", bool(importlib.util.find_spec("ddgs")), "已就绪" if importlib.util.find_spec("ddgs") else "未安装（可选）")
    report("本地 OCR (rapidocr)", bool(importlib.util.find_spec("rapidocr_onnxruntime")), "已就绪" if importlib.util.find_spec("rapidocr_onnxruntime") else "未安装（可选）")
    report("AstrBot WebUI (6185)", is_port_listening("127.0.0.1", 6185), "监听中" if is_port_listening("127.0.0.1", 6185) else "未运行")

    if (inline_info or (key_path and key_path.is_file())) and project_id and agent_id:
        client = DialogflowCXClient(
            CXConfig(
                key_file=key_path,
                project_id=project_id,
                location=str(src_cfg.get("cx_location") or env.get("CX_LOCATION") or "global"),
                agent_id=agent_id,
                language_code=str(src_cfg.get("cx_language_code") or env.get("CX_LANGUAGE_CODE") or "zh-cn"),
                proxy=proxy or None,
                service_account_info=inline_info,
            )
        )
        t0 = time.monotonic()
        try:
            reply = await client.detect_intent_text("REPLY `PONG` ONLY")
            ms = int((time.monotonic() - t0) * 1000)
            report("Dialogflow CX 实时连通", bool(reply), f"{ms} ms，代理={client._active_proxy or '直连'}")
        except Exception as exc:
            report("Dialogflow CX 实时连通", False, f"{type(exc).__name__}")
        finally:
            client.close()

    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="astrbot-provider-dialogflow-cx 一键部署与环境体检工具")
    parser.add_argument(
        "--astrbot-dir",
        default=os.environ.get("ASTRBOT_ROOT", ""),
        required=not bool(os.environ.get("ASTRBOT_ROOT")),
        help="AstrBot 根目录（或设置环境变量 ASTRBOT_ROOT）",
    )
    parser.add_argument("--proxy", default="", help="可选代理地址（默认读取 WebUI/config.env 或系统代理）")
    parser.add_argument("--enable-cx-stt", action="store_true", help="启用可选 Dialogflow CX 语音转文字")
    parser.add_argument("--install-extras", action="store_true", help="安装可选 ddgs / rapidocr-onnxruntime 依赖")
    parser.add_argument("--dry-run", action="store_true", help="仅预览变更，不写入文件")
    parser.add_argument("--doctor", action="store_true", help="运行只读环境与连通性体检")
    args = parser.parse_args()

    astrbot_dir = Path(args.astrbot_dir).expanduser().resolve()
    if args.doctor:
        return asyncio.run(run_doctor(astrbot_dir, proxy_override=args.proxy))

    env = load_env_file(REPO_DIR / "config.env")
    proxy = args.proxy.strip() or env.get("CX_PROXY", "") or detect_windows_system_proxy() or ""
    ffmpeg_path = find_ffmpeg()

    print(ensure_plugin_link(astrbot_dir, REPO_DIR, dry_run=args.dry_run))
    if args.install_extras:
        print(install_optional_packages(find_astrbot_python(astrbot_dir), dry_run=args.dry_run))

    for msg in patch_astrbot_cmd_config(
        astrbot_dir / "data" / "cmd_config.json",
        env=env,
        proxy=proxy,
        ffmpeg_path=ffmpeg_path,
        enable_cx_stt=args.enable_cx_stt,
        dry_run=args.dry_run,
    ):
        print("-", msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
