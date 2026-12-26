"""Idempotent, backup-first AstrBot deployment & health-check helper.

Goal: keep manual work down to obtaining the GCP key (gcp-cx-key.json) and filling
project/agent IDs; an AI assistant or user can run this script with plain system
Python (zero third-party dependencies required at startup) to link the plugin,
install dependencies into AstrBot's Python environment, patch cmd_config.json
safely, and verify live connectivity.

Examples:
    # Preview changes without touching files
    python scripts/setup_astrbot.py --astrbot-dir /path/to/AstrBot \\
        --key-file /path/to/gcp-cx-key.json --project-id my-proj --agent-id my-agent --dry-run

    # Apply setup (installs core deps + optional extras, auto-backs up cmd_config.json)
    python scripts/setup_astrbot.py --astrbot-dir /path/to/AstrBot \\
        --key-file /path/to/gcp-cx-key.json --project-id my-proj --agent-id my-agent --install-extras

    # Read-only health check
    python scripts/setup_astrbot.py --astrbot-dir /path/to/AstrBot --doctor
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

PLUGIN_FOLDER_NAME = "astrbot_plugin_dialogflow_cx"
DEFAULT_CHAT_ID = "dialogflow_cx/dialogflow-cx-playbook"
CORE_PACKAGES = ["google-auth", "httpx", "requests"]
EXTRA_PACKAGES = ["ddgs", "rapidocr-onnxruntime"]
_DIRECT_PROXY_SENTINELS = {"无", "none", "null", "direct", "off", "false", "n/a", "-"}


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE env file without mutating os.environ."""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        result[k.strip()] = v.strip().strip('"').strip("'")
    return result


def detect_windows_system_proxy() -> str | None:
    """Read current Windows WinINET HTTP proxy if enabled (read-only)."""
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            text = str(server or "").strip()
            if not text:
                return None
            if "=" in text:
                parts = dict(
                    item.split("=", 1) for item in text.split(";") if "=" in item
                )
                text = (parts.get("https") or parts.get("http") or "").strip()
            if not text:
                return None
            if not text.startswith(("http://", "https://", "socks5://")):
                text = f"http://{text}"
            return text
    except OSError:
        return None


def parse_inline_service_account_json(raw: str) -> dict[str, Any] | None:
    """Return parsed JSON dict if raw looks like an inline GCP service account JSON."""
    text = (raw or "").strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"填入的 GCP 服务账号 JSON 格式无效：{exc.msg}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("填入的 GCP 服务账号 JSON 必须是 JSON 对象。")
    return data


def resolve_key_path(
    raw_path: str,
    search_dirs: Sequence[Path],
    default_name: str = "gcp-cx-key.json",
) -> Path:
    """Resolve a key file path across candidate directories without leaking secrets."""
    text = (raw_path or "").strip() or default_name
    candidate = Path(text).expanduser()
    if candidate.is_absolute():
        return candidate

    for base in search_dirs:
        resolved = (base / candidate).resolve()
        if resolved.is_file():
            return resolved

    fallback_base = search_dirs[0] if search_dirs else Path.cwd()
    return (fallback_base / candidate).resolve()


def parse_console_url(raw: str) -> dict[str, str]:
    """Extract project_id, location, and agent_id from a Dialogflow CX console URL or resource path."""
    text = (raw or "").strip()
    if not text:
        return {}
    match = re.search(
        r"projects/([^/?#\s]+)/locations/([^/?#\s]+)/agents/([^/?#\s]+)",
        text,
    )
    if not match:
        return {}
    return {
        "project_id": match.group(1),
        "location": match.group(2),
        "agent_id": match.group(3),
    }


def normalize_proxy_input(raw: str | None) -> str:
    """Normalize user-provided proxy string; treat '无'/'none'/'direct' as empty (direct)."""
    text = (raw or "").strip()
    if not text or text.lower() in _DIRECT_PROXY_SENTINELS:
        return ""
    return text


def infer_project_id_from_key(raw_key: str, search_dirs: Sequence[Path]) -> str:
    """Best-effort extract project_id from inline JSON or local key file without logging secrets."""
    if not raw_key.strip():
        return ""
    try:
        inline_info = parse_inline_service_account_json(raw_key)
        if inline_info:
            return str(inline_info.get("project_id") or "").strip()
        key_path = resolve_key_path(raw_key, search_dirs)
        if key_path.is_file():
            data = json.loads(key_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return str(data.get("project_id") or "").strip()
    except (OSError, ValueError, RuntimeError):
        return ""
    return ""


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


def _module_exists(mod: str) -> bool:
    # find_spec("a.b") raises ModuleNotFoundError when parent package "a" is absent.
    try:
        return bool(importlib.util.find_spec(mod))
    except (ModuleNotFoundError, ValueError):
        return False


def probe_python_modules(python_exe: Path, modules: Sequence[str]) -> dict[str, bool]:
    """Check whether modules are importable in the target Python interpreter."""
    try:
        same_python = python_exe.resolve() == Path(sys.executable).resolve()
    except OSError:
        same_python = str(python_exe) == str(sys.executable)

    if same_python:
        return {mod: _module_exists(mod) for mod in modules}

    code = (
        "import importlib.util, json, sys\n"
        "def has(m):\n"
        "    try: return bool(importlib.util.find_spec(m))\n"
        "    except (ModuleNotFoundError, ValueError): return False\n"
        "print(json.dumps({m: has(m) for m in sys.argv[1:]}))"
    )
    try:
        proc = subprocess.run(
            [str(python_exe), "-c", code, *modules],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout.strip())
            if isinstance(parsed, dict):
                return {mod: bool(parsed.get(mod)) for mod in modules}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        pass
    return {mod: False for mod in modules}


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
    explicit_proxy: bool = False,
) -> list[str]:
    """Idempotently patch AstrBot data/cmd_config.json with automatic backup."""
    actions: list[str] = []
    if not cmd_cfg_path.is_file():
        raise FileNotFoundError(f"未找到 AstrBot 配置文件：{cmd_cfg_path}")

    cfg: dict[str, Any] = json.loads(cmd_cfg_path.read_text(encoding="utf-8-sig"))

    # 1. Upsert provider_sources entry for dialogflow_cx without clobbering existing secrets
    sources: list[dict[str, Any]] = cfg.setdefault("provider_sources", [])
    existing_src = next((s for s in sources if s.get("id") == "dialogflow_cx"), None)

    explicit_key = (env.get("CX_KEY_FILE") or "").strip()
    explicit_project = (env.get("CX_PROJECT_ID") or "").strip()
    explicit_agent = (env.get("CX_AGENT_ID") or "").strip()
    explicit_location = (env.get("CX_LOCATION") or "").strip()
    explicit_lang = (env.get("CX_LANGUAGE_CODE") or "").strip()

    effective_key = explicit_key or (existing_src.get("cx_key_file") if existing_src else "") or "gcp-cx-key.json"
    effective_project = (
        explicit_project
        or (existing_src.get("cx_project_id") if existing_src else "")
        or infer_project_id_from_key(effective_key, [REPO_DIR, cmd_cfg_path.parent])
    )
    effective_agent = explicit_agent or (existing_src.get("cx_agent_id") if existing_src else "") or ""
    effective_location = explicit_location or (existing_src.get("cx_location") if existing_src else "") or "global"
    effective_lang = explicit_lang or (existing_src.get("cx_language_code") if existing_src else "") or "zh-cn"
    if explicit_proxy:
        effective_proxy = proxy
    else:
        effective_proxy = proxy or (str(existing_src.get("proxy") or "") if existing_src else "")

    src_payload: dict[str, Any] = {
        "id": "dialogflow_cx",
        "provider": "dialogflow_cx",
        "type": "dialogflow_cx_chat_completion",
        "provider_type": "chat_completion",
        "enable": True,
        "key": [],
        "cx_key_file": effective_key,
        "cx_project_id": effective_project,
        "cx_location": effective_location,
        "cx_agent_id": effective_agent,
        "cx_language_code": effective_lang,
        "proxy": effective_proxy,
        "timeout": 45,
        "max_system_chars": 6000,
        "max_history_chars": 3500,
        "modalities": ["text", "image", "tool_use"],
    }
    if existing_src is None:
        sources.append(src_payload)
        actions.append("新增 provider_source: dialogflow_cx")
    else:
        existing_src.update(src_payload)
        actions.append("更新 provider_source: dialogflow_cx")

    # 2. Upsert chat provider entry
    providers: list[dict[str, Any]] = cfg.setdefault("provider", [])
    chat_entry = next((p for p in providers if p.get("id") == DEFAULT_CHAT_ID), None)
    chat_payload: dict[str, Any] = {
        "id": DEFAULT_CHAT_ID,
        "enable": True,
        "provider_source_id": "dialogflow_cx",
        "model": "dialogflow-cx-playbook",
        "modalities": ["text", "image", "tool_use"],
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
            "cx_key_file": effective_key,
            "cx_project_id": effective_project,
            "cx_location": effective_location,
            "cx_agent_id": effective_agent,
            "cx_language_code": effective_lang,
            "proxy": effective_proxy,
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


def install_packages(
    astrbot_python: Path,
    *,
    include_extras: bool = False,
    dry_run: bool = False,
) -> str:
    pkgs = [*CORE_PACKAGES, *EXTRA_PACKAGES] if include_extras else list(CORE_PACKAGES)
    uv_bin = shutil.which("uv")
    if uv_bin:
        cmd = [uv_bin, "pip", "install", "--python", str(astrbot_python), *pkgs]
    else:
        cmd = [str(astrbot_python), "-m", "pip", "install", *pkgs]
    if dry_run:
        return f"[dry-run] 将向 {astrbot_python} 安装依赖：{' '.join(pkgs)}"
    subprocess.run(cmd, check=True)
    return f"已安装依赖：{', '.join(pkgs)}"


def install_optional_packages(astrbot_python: Path, *, dry_run: bool = False) -> str:
    """Backward-compatible wrapper that installs core + optional packages."""
    return install_packages(astrbot_python, include_extras=True, dry_run=dry_run)


def _load_effective_cx_settings(
    astrbot_dir: Path,
    proxy_override: str | None = None,
) -> dict[str, Any]:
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
    if not project_id:
        project_id = infer_project_id_from_key(raw_key, [REPO_DIR, astrbot_dir / "data"])
    agent_id = str(src_cfg.get("cx_agent_id") or env.get("CX_AGENT_ID") or "").strip()
    location = str(src_cfg.get("cx_location") or env.get("CX_LOCATION") or "global").strip() or "global"
    language_code = str(src_cfg.get("cx_language_code") or env.get("CX_LANGUAGE_CODE") or "zh-cn").strip() or "zh-cn"

    if proxy_override is not None:
        proxy = normalize_proxy_input(proxy_override)
    else:
        proxy = normalize_proxy_input(
            str(src_cfg.get("proxy") or env.get("CX_PROXY") or detect_windows_system_proxy() or "")
        )

    return {
        "inline_info": inline_info,
        "key_path": key_path,
        "project_id": project_id,
        "agent_id": agent_id,
        "location": location,
        "language_code": language_code,
        "proxy": proxy,
    }


async def _probe_cx_connectivity_in_process(
    astrbot_dir: Path,
    proxy_override: str | None = None,
) -> tuple[bool, str]:
    from cx_client import CXConfig, DialogflowCXClient

    cfg = _load_effective_cx_settings(astrbot_dir, proxy_override=proxy_override)
    client = DialogflowCXClient(
        CXConfig(
            key_file=cfg["key_path"],
            project_id=cfg["project_id"],
            location=cfg["location"],
            agent_id=cfg["agent_id"],
            language_code=cfg["language_code"],
            proxy=cfg["proxy"] or None,
            service_account_info=cfg["inline_info"],
        )
    )
    t0 = time.monotonic()
    try:
        reply = await client.detect_intent_text("REPLY `PONG` ONLY")
        ms = int((time.monotonic() - t0) * 1000)
        return bool(reply), f"{ms} ms，代理={client._active_proxy or '直连'}"
    except Exception as exc:
        return False, f"{type(exc).__name__}"
    finally:
        client.close()


async def _probe_cx_connectivity(
    astrbot_dir: Path,
    astrbot_python: Path,
    proxy_override: str | None = None,
) -> tuple[bool, str]:
    local_core = probe_python_modules(Path(sys.executable), ["google.oauth2", "httpx", "requests"])
    if all(local_core.values()):
        return await _probe_cx_connectivity_in_process(astrbot_dir, proxy_override=proxy_override)

    # Delegate live connectivity probe to AstrBot's venv Python so bare system Python still works.
    cmd = [str(astrbot_python), str(Path(__file__).resolve()), "--astrbot-dir", str(astrbot_dir), "--_probe-cx"]
    if proxy_override is not None:
        cmd.extend(["--proxy", proxy_override])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        for line in reversed(proc.stdout.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                data = json.loads(line)
                return bool(data.get("ok")), str(data.get("detail") or "")
        return False, "子进程探活未返回结果"
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return False, f"{type(exc).__name__}"


async def run_doctor(
    astrbot_dir: Path,
    proxy_override: str | None = None,
    webui_port: int = 6185,
) -> int:
    print("=== astrbot-provider-dialogflow-cx 环境体检（脱敏） ===")
    astrbot_python = find_astrbot_python(astrbot_dir)
    modules = probe_python_modules(
        astrbot_python,
        ["google.oauth2", "httpx", "requests", "ddgs", "rapidocr_onnxruntime"],
    )
    missing_core = [
        pkg
        for mod, pkg in (("google.oauth2", "google-auth"), ("httpx", "httpx"), ("requests", "requests"))
        if not modules.get(mod)
    ]

    try:
        cfg = _load_effective_cx_settings(astrbot_dir, proxy_override=proxy_override)
        key_valid = bool(cfg["inline_info"]) or bool(cfg["key_path"] and cfg["key_path"].is_file())
        key_detail = (
            "内联 JSON"
            if cfg["inline_info"]
            else (cfg["key_path"].name if cfg["key_path"] and cfg["key_path"].is_file() else "缺失")
        )
    except RuntimeError as exc:
        cfg = {"inline_info": None, "key_path": None, "project_id": "", "agent_id": ""}
        key_valid = False
        key_detail = str(exc)

    ok = True

    def report(name: str, passed: bool, detail: str, *, required: bool = True) -> None:
        nonlocal ok
        if passed:
            tag = "PASS"
        elif required:
            ok = False
            tag = "FAIL"
        else:
            tag = "INFO"
        print(f"[{tag}] {name}: {detail}")

    report(
        "AstrBot 核心依赖",
        not missing_core,
        f"已就绪 ({astrbot_python.name})" if not missing_core else f"缺少 {', '.join(missing_core)}",
    )
    report("GCP 凭据", key_valid, key_detail)
    report("cx_project_id", bool(cfg["project_id"]), "已配置" if cfg["project_id"] else "缺失")
    report("cx_agent_id", bool(cfg["agent_id"]), "已配置" if cfg["agent_id"] else "缺失")
    report(
        "插件安装目录",
        (astrbot_dir / "data" / "plugins" / PLUGIN_FOLDER_NAME / "main.py").is_file(),
        PLUGIN_FOLDER_NAME,
    )
    report(
        "免 Key 搜索 (ddgs)",
        bool(modules.get("ddgs")),
        "已就绪" if modules.get("ddgs") else "未安装（可选）",
        required=False,
    )
    report(
        "本地 OCR (rapidocr)",
        bool(modules.get("rapidocr_onnxruntime")),
        "已就绪" if modules.get("rapidocr_onnxruntime") else "未安装（可选）",
        required=False,
    )
    webui_up = is_port_listening("127.0.0.1", webui_port)
    report(
        f"AstrBot WebUI ({webui_port})",
        webui_up,
        "监听中" if webui_up else "未运行（配置变更后请启动或重启 AstrBot）",
        required=False,
    )

    if key_valid and cfg["project_id"] and cfg["agent_id"]:
        if missing_core:
            report("Dialogflow CX 实时连通", False, "跳过（请先安装 AstrBot 核心依赖）")
        else:
            cx_ok, cx_detail = await _probe_cx_connectivity(
                astrbot_dir,
                astrbot_python,
                proxy_override=proxy_override,
            )
            report("Dialogflow CX 实时连通", cx_ok, cx_detail)

    return 0 if ok else 1


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="astrbot-provider-dialogflow-cx 一键部署与环境体检工具")
    parser.add_argument(
        "--astrbot-dir",
        default=os.environ.get("ASTRBOT_ROOT", ""),
        required=not bool(os.environ.get("ASTRBOT_ROOT")),
        help="AstrBot 根目录（或设置环境变量 ASTRBOT_ROOT）",
    )
    parser.add_argument("--key-file", default="", help="GCP 服务账号 JSON 本地路径或内联 JSON 文本")
    parser.add_argument("--console-url", default="", help="Conversational Agents 控制台完整 URL（自动提取 Project/区域/Agent ID）")
    parser.add_argument("--project-id", default="", help="Google Cloud Project ID")
    parser.add_argument("--agent-id", default="", help="Dialogflow CX Agent ID（也可直接传控制台完整 URL）")
    parser.add_argument("--location", default="", help="Dialogflow CX 区域（默认 global）")
    parser.add_argument("--language-code", default="", help="默认语言代码（默认 zh-cn）")
    parser.add_argument(
        "--proxy",
        default=None,
        help="可选代理地址（如 http://127.0.0.1:7897；传 '无'/'direct' 表示直连）",
    )
    parser.add_argument("--webui-port", type=int, default=6185, help="AstrBot WebUI 端口（默认 6185，用于 --doctor 提示）")
    parser.add_argument("--enable-cx-stt", action="store_true", help="启用可选 Dialogflow CX 语音转文字")
    parser.add_argument("--install-extras", action="store_true", help="同时安装可选 ddgs / rapidocr-onnxruntime 依赖")
    parser.add_argument("--skip-deps", action="store_true", help="跳过向 AstrBot 环境安装 Python 依赖")
    parser.add_argument("--dry-run", action="store_true", help="仅预览变更，不写入文件也不安装依赖")
    parser.add_argument("--doctor", action="store_true", help="运行只读环境与连通性体检")
    parser.add_argument("--_probe-cx", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    astrbot_dir = Path(args.astrbot_dir).expanduser().resolve()
    if args._probe_cx:
        cx_ok, cx_detail = asyncio.run(_probe_cx_connectivity_in_process(astrbot_dir, proxy_override=args.proxy))
        print(json.dumps({"ok": cx_ok, "detail": cx_detail}, ensure_ascii=False))
        return 0 if cx_ok else 1

    if args.doctor:
        return asyncio.run(run_doctor(astrbot_dir, proxy_override=args.proxy, webui_port=args.webui_port))

    env = load_env_file(REPO_DIR / "config.env")
    url_parsed = parse_console_url(args.console_url) or parse_console_url(args.agent_id)
    if url_parsed:
        env["CX_PROJECT_ID"] = url_parsed["project_id"]
        env["CX_LOCATION"] = url_parsed["location"]
        env["CX_AGENT_ID"] = url_parsed["agent_id"]
    if args.key_file.strip():
        env["CX_KEY_FILE"] = args.key_file.strip()
    if args.project_id.strip():
        env["CX_PROJECT_ID"] = args.project_id.strip()
    if args.agent_id.strip() and not parse_console_url(args.agent_id):
        env["CX_AGENT_ID"] = args.agent_id.strip()
    if args.location.strip():
        env["CX_LOCATION"] = args.location.strip()
    if args.language_code.strip():
        env["CX_LANGUAGE_CODE"] = args.language_code.strip()

    explicit_proxy = args.proxy is not None or ("CX_PROXY" in env)
    if args.proxy is not None:
        proxy = normalize_proxy_input(args.proxy)
    elif "CX_PROXY" in env:
        proxy = normalize_proxy_input(env.get("CX_PROXY"))
    else:
        proxy = normalize_proxy_input(detect_windows_system_proxy())

    ffmpeg_path = find_ffmpeg()

    print(ensure_plugin_link(astrbot_dir, REPO_DIR, dry_run=args.dry_run))
    if not args.skip_deps:
        print(
            install_packages(
                find_astrbot_python(astrbot_dir),
                include_extras=args.install_extras,
                dry_run=args.dry_run,
            )
        )

    for msg in patch_astrbot_cmd_config(
        astrbot_dir / "data" / "cmd_config.json",
        env=env,
        proxy=proxy,
        ffmpeg_path=ffmpeg_path,
        enable_cx_stt=args.enable_cx_stt,
        dry_run=args.dry_run,
        explicit_proxy=explicit_proxy,
    ):
        print("-", msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
