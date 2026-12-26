"""Core Google Cloud Conversational Agents (Dialogflow CX Playbooks) client.

Proxy settings are scoped strictly to GCP HTTP/OAuth requests without mutating
process-wide environment variables. Transient TLS/proxy interruptions (such as
switching proxy nodes) automatically rebuild the auth session and retry cleanly.
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import httpx
import requests
from google.auth.exceptions import TransportError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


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
            # Handle per-protocol string like "http=127.0.0.1:7890;https=127.0.0.1:7890".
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


@dataclass(slots=True)
class CXConfig:
    """Configuration required to call Dialogflow CX v3 Sessions.detectIntent."""

    key_file: Path | None
    project_id: str
    agent_id: str
    location: str = "global"
    language_code: str = "zh-cn"
    proxy: str | None = None
    timeout: float = 45.0
    max_retries: int = 3
    proxy_auto_fallback: bool = True
    service_account_info: dict[str, Any] | None = None

    def validate(self) -> None:
        missing: list[str] = []
        if not self.project_id.strip():
            missing.append("cx_project_id")
        if not self.agent_id.strip():
            missing.append("cx_agent_id")
        if missing:
            raise RuntimeError(
                f"缺少必填配置 {', '.join(missing)}。请在 AstrBot 模型提供商页面填好 Google Cloud 项目 ID 与 Agent ID。"
            )
        if self.service_account_info is not None:
            if not self.service_account_info.get("private_key") or not self.service_account_info.get("client_email"):
                raise RuntimeError("内联 GCP 服务账号 JSON 缺少 private_key 或 client_email 字段。")
            return
        if self.key_file is None or not self.key_file.is_file():
            raise RuntimeError(
                f"未找到 GCP 服务账号密钥文件：{self.key_file}。请填写正确的 JSON 路径，或直接粘贴服务账号 JSON 内容。"
            )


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


def build_cx_endpoint(project_id: str, location: str, agent_id: str, session_id: str) -> str:
    loc = (location or "global").strip() or "global"
    host = "dialogflow.googleapis.com" if loc == "global" else f"{loc}-dialogflow.googleapis.com"
    return (
        f"https://{host}/v3/projects/{project_id.strip()}"
        f"/locations/{loc}/agents/{agent_id.strip()}"
        f"/sessions/{session_id}:detectIntent"
    )


def extract_response_text(data: dict[str, Any]) -> str:
    """Extract joined reply text from Dialogflow CX detectIntent JSON response."""
    msgs = (data.get("queryResult") or {}).get("responseMessages") or []
    parts: list[str] = []
    for item in msgs:
        if not isinstance(item, dict):
            continue
        text_obj = item.get("text")
        if isinstance(text_obj, dict):
            for text in text_obj.get("text") or []:
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
    return "\n".join(parts).strip()


def format_chat_prompt(
    *,
    system_prompt: str = "",
    history_lines: Sequence[str] = (),
    current_input: str = "",
    max_system_chars: int = 3000,
    max_history_chars: int = 6000,
    reply_hint: str = "",
) -> str:
    """Assemble structured text prompt for stateless Dialogflow CX Playbooks."""
    sections: list[str] = []
    clean_system = (system_prompt or "").strip()
    if clean_system:
        sys_limit = max(300, int(max_system_chars))
        if len(clean_system) > sys_limit:
            # Preserve both head (persona) and tail (plugin-injected instructions like meme/tool catalogs).
            tail_budget = min(sys_limit // 2, max(600, int(sys_limit * 0.45)))
            head_budget = max(200, sys_limit - tail_budget - 16)
            clean_system = (
                f"{clean_system[:head_budget].rstrip()}\n...[已省略中间部分]...\n"
                f"{clean_system[-tail_budget:].lstrip()}"
            )
        sections.append(f"【角色人设与系统规则】\n{clean_system}")

    clean_history = "\n".join(line for line in history_lines if line and line.strip())
    if clean_history:
        limit = max(200, int(max_history_chars))
        sections.append(f"【最近对话上下文】\n{clean_history[-limit:]}")

    clean_current = (current_input or "").strip()
    if clean_current:
        tail = f"\n\n{reply_hint.strip()}" if reply_hint.strip() else ""
        sections.append(f"【当前发言】\n{clean_current}{tail}")

    return "\n\n".join(sections).strip()


class DialogflowCXClient:
    """Async Dialogflow CX v3 REST client with isolated OAuth and resilient proxy retries."""

    def __init__(self, config: CXConfig) -> None:
        self.config = config
        self._credentials: service_account.Credentials | None = None
        self._auth_lock = threading.Lock()
        self._active_proxy: str | None = config.proxy
        self._auth_session = self._make_auth_session(self._active_proxy)

    @staticmethod
    def _make_auth_session(proxy: str | None) -> requests.Session:
        session = requests.Session()
        # Disable stale keep-alive reuse across proxy node switches to prevent SSLEOFError.
        session.headers["Connection"] = "close"
        if proxy:
            session.proxies = {"http": proxy, "https": proxy}
            session.trust_env = False
        else:
            session.trust_env = True
        return session

    def _reset_auth_session(self, proxy: str | None) -> None:
        old = self._auth_session
        self._active_proxy = proxy
        self._auth_session = self._make_auth_session(proxy)
        try:
            old.close()
        except Exception:
            pass

    def _candidate_proxies(self) -> list[str | None]:
        candidates: list[str | None] = [self._active_proxy]
        if self.config.proxy not in candidates:
            candidates.append(self.config.proxy)
        if self.config.proxy_auto_fallback:
            sys_proxy = detect_windows_system_proxy()
            if sys_proxy and sys_proxy not in candidates:
                candidates.append(sys_proxy)
            if None not in candidates:
                candidates.append(None)
        return candidates

    def close(self) -> None:
        self._auth_session.close()

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        with self._auth_lock:
            if self._credentials is None:
                if self.config.service_account_info is not None:
                    self._credentials = service_account.Credentials.from_service_account_info(
                        self.config.service_account_info,
                        scopes=SCOPES,
                    )
                else:
                    assert self.config.key_file is not None
                    self._credentials = service_account.Credentials.from_service_account_file(
                        str(self.config.key_file),
                        scopes=SCOPES,
                    )
            if not force_refresh and self._credentials.valid and self._credentials.token:
                return str(self._credentials.token)

            attempts = max(1, int(self.config.max_retries))
            proxies = self._candidate_proxies()
            last_exc: Exception | None = None

            for attempt in range(attempts):
                target_proxy = proxies[min(attempt, len(proxies) - 1)]
                if attempt > 0 or target_proxy != self._active_proxy:
                    self._reset_auth_session(target_proxy)
                try:
                    self._credentials.refresh(GoogleAuthRequest(session=self._auth_session))
                    return str(self._credentials.token)
                except (TransportError, requests.RequestException, OSError) as exc:
                    last_exc = exc
                    if attempt + 1 < attempts:
                        time.sleep(0.35 * (attempt + 1))

            assert last_exc is not None
            raise last_exc

    async def _post_detect_intent(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.config.validate()
        attempts = max(1, int(self.config.max_retries))
        last_exc: Exception | None = None
        force_refresh = False

        for attempt in range(attempts):
            token = await asyncio.to_thread(self.get_access_token, force_refresh=force_refresh)
            force_refresh = False
            # Fresh UUID per turn keeps Dialogflow sessions stateless and prevents cross-group leakage.
            endpoint = build_cx_endpoint(
                self.config.project_id,
                self.config.location,
                self.config.agent_id,
                uuid.uuid4().hex,
            )
            proxies = self._candidate_proxies()
            use_proxy = proxies[min(attempt, len(proxies) - 1)]
            client_kwargs: dict[str, Any] = {"timeout": float(self.config.timeout)}
            if use_proxy:
                client_kwargs["proxy"] = use_proxy

            try:
                async with httpx.AsyncClient(**client_kwargs) as client:
                    resp = await client.post(
                        endpoint,
                        headers={
                            "Authorization": f"Bearer {token}",
                            "x-goog-user-project": self.config.project_id.strip(),
                            "Content-Type": "application/json; charset=utf-8",
                        },
                        json=payload,
                    )
                if resp.status_code == 401 and attempt + 1 < attempts:
                    force_refresh = True
                    continue
                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt + 1 < attempts:
                    await asyncio.sleep(0.4 * (attempt + 1))
                    continue
                resp.raise_for_status()
                self._active_proxy = use_proxy
                return resp.json()
            except (httpx.TransportError, OSError) as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.4 * (attempt + 1))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    async def detect_intent_text(self, text: str) -> str:
        payload = {
            "queryInput": {
                "text": {"text": text},
                "languageCode": self.config.language_code,
            }
        }
        data = await self._post_detect_intent(payload)
        return extract_response_text(data)

    async def detect_intent_audio(
        self,
        audio_bytes: bytes,
        *,
        sample_rate_hertz: int = 16000,
        audio_encoding: str = "AUDIO_ENCODING_LINEAR_16",
    ) -> str:
        """Transcribe audio via Dialogflow CX AudioInput and return queryResult.transcript."""
        payload = {
            "queryInput": {
                "audio": {
                    "config": {
                        "audioEncoding": audio_encoding,
                        "sampleRateHertz": int(sample_rate_hertz),
                    },
                    "audio": base64.b64encode(audio_bytes).decode("ascii"),
                },
                "languageCode": self.config.language_code,
            }
        }
        data = await self._post_detect_intent(payload)
        query_result = data.get("queryResult") or {}
        transcript = query_result.get("transcript")
        return transcript.strip() if isinstance(transcript, str) else ""
