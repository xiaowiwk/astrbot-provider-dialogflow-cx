"""AstrBot native Provider adapters for Google Cloud Conversational Agents (Dialogflow CX).

Registers:
- ``dialogflow_cx_chat_completion``: Lightweight chat provider bridging Dialogflow CX Playbooks,
  with optional web search (built-in keyless search or user-supplied free/lightweight auxiliary LLM
  summarization) and optional local offline OCR.
- ``dialogflow_cx_stt``: Optional speech-to-text provider backed by Dialogflow CX AudioInput
  (disabled by default so users explicitly opt in).
"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import ipaddress
import json
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import uuid
import wave
from collections.abc import AsyncGenerator, Mapping, Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from astrbot.api import logger
from astrbot.api.provider import Provider
from astrbot.core.agent.message import ContentPart, Message
from astrbot.core.agent.tool import ToolSet
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.provider.entities import LLMResponse, ProviderType, ToolCallsResult
from astrbot.core.provider.provider import STTProvider
from astrbot.core.provider.register import (
    provider_cls_map,
    register_provider_adapter,
)
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.media_utils import (
    MediaResolver,
    resolve_image_ref_to_base64_data,
)

try:
    from .cx_client import (
        CXConfig,
        DialogflowCXClient,
        format_chat_prompt,
        load_env_file,
        parse_inline_service_account_json,
        resolve_key_path,
    )
except ImportError:  # pragma: no cover - fallback when imported as top-level module
    from cx_client import (  # type: ignore[no-redef]
        CXConfig,
        DialogflowCXClient,
        format_chat_prompt,
        load_env_file,
        parse_inline_service_account_json,
        resolve_key_path,
    )

PLUGIN_DIR = Path(__file__).resolve().parent

CHAT_PROVIDER_TYPE = "dialogflow_cx_chat_completion"
STT_PROVIDER_TYPE = "dialogflow_cx_stt"

# Keep the Provider form clean: only GCP credentials, connection, and context limits.
CHAT_DEFAULT_CONFIG_TMPL: dict[str, Any] = {
    "id": "dialogflow_cx",
    "provider": "dialogflow_cx",
    "type": CHAT_PROVIDER_TYPE,
    "provider_type": "chat_completion",
    "enable": False,
    "key": [],
    "model": "dialogflow-cx-playbook",
    "cx_key_file": "gcp-cx-key.json",
    "cx_project_id": "",
    "cx_location": "global",
    "cx_agent_id": "",
    "cx_language_code": "zh-cn",
    "proxy": "",
    "timeout": 45,
    "max_system_chars": 6000,
    "max_history_chars": 3500,
    "modalities": ["text", "image", "tool_use"],
}

STT_DEFAULT_CONFIG_TMPL: dict[str, Any] = {
    "id": "dialogflow_cx_stt",
    "provider": "dialogflow_cx",
    "type": STT_PROVIDER_TYPE,
    "provider_type": "speech_to_text",
    "enable": False,
    "cx_key_file": "gcp-cx-key.json",
    "cx_project_id": "",
    "cx_location": "global",
    "cx_agent_id": "",
    "cx_language_code": "zh-cn",
    "proxy": "",
    "timeout": 45,
    "ffmpeg_path": "",
}

# Shared reference to AstrBot plugin settings (_conf_schema.json) bound by main.py.
_PLUGIN_CONFIG: Mapping[str, Any] | None = None

_OCR_LOCK = threading.Lock()
_OCR_ENGINE: Any = None
_OCR_UNAVAILABLE = False

_SEARCH_TAG_RE = re.compile(r"\[SEARCH:\s*([^\]]+)\]", re.IGNORECASE)
_READ_TAG_RE = re.compile(r"\[READ:\s*(https?://[^\s\]]+)\]", re.IGNORECASE)
_TOOL_CALL_PREFIX_RE = re.compile(r"\[TOOL_CALL:\s*", re.IGNORECASE)
_AUTO_SEARCH_INSTRUCTION = (
    "【自主联网搜索与读全篇能力】当你遇到不懂的新词/热梗、不确定的事实，或用户问到实时信息（天气/新闻/价格/最新版本）时，"
    "不要瞎编，请只输出一行 `[SEARCH: 简短精准的搜索关键词]`，系统会自动搜索并按需深读最多 3 篇相关网页正文后让你回答；"
    "如果用户发了公开网页链接且你需要细读正文，也可只输出一行 `[READ: 完整链接]`。"
    "如果是日常闲聊或你已经确定答案的问题，直接自然口语回复，不要输出 [SEARCH: ...] 或 [READ: ...] 标签。"
)

_SKIP_ARTICLE_DOMAINS = (
    "bilibili.com",
    "b23.tv",
    "douyin.com",
    "v.douyin.com",
)
_SKIP_BINARY_EXTS = (
    ".pdf", ".zip", ".rar", ".7z", ".exe", ".dmg", ".apk",
    ".mp4", ".mkv", ".mov", ".mp3", ".wav", ".png", ".jpg", ".jpeg", ".gif", ".webp",
)


def set_plugin_config(config: Mapping[str, Any] | None) -> None:
    """Bind AstrBot plugin config so UI dropdown changes apply dynamically."""
    global _PLUGIN_CONFIG
    _PLUGIN_CONFIG = config


def _cfg_value(
    provider_config: Mapping[str, Any],
    key: str,
    default: Any,
) -> Any:
    """Read feature setting from plugin config first, falling back to provider_config."""
    if _PLUGIN_CONFIG is not None and key in _PLUGIN_CONFIG:
        return _PLUGIN_CONFIG[key]
    if key in provider_config:
        return provider_config[key]
    return default


class _ArticleHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-text extractor filtering boilerplate and ad containers."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "aside", "iframe", "template", "form"}
    _BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "article", "section", "br", "tr", "blockquote"}
    _NOISE_ATTR_RE = re.compile(
        r"(?:^|[\s_-])(ad|ads|advert|advertisement|sponsor|sponsored|promo|banner|sidebar|"
        r"comment|comments|recommend|related|share|social|copyright|cookie|modal|popup|login)(?:$|[\s_-])",
        re.IGNORECASE,
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[bool] = []
        self._main_depth = 0
        self._all_chunks: list[str] = []
        self._main_chunks: list[str] = []

    def _is_noise_element(self, attrs: list[tuple[str, str | None]]) -> bool:
        for k, v in attrs:
            if k.lower() in {"class", "id", "role"} and v:
                if v.lower() in {"banner", "navigation", "complementary", "contentinfo"}:
                    return True
                if self._NOISE_ATTR_RE.search(v):
                    return True
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        already_skipping = any(self._skip_stack)
        skip_here = already_skipping or low in self._SKIP_TAGS or self._is_noise_element(attrs)
        self._skip_stack.append(skip_here)
        if not skip_here:
            if low in {"article", "main"}:
                self._main_depth += 1
            if low in self._BLOCK_TAGS:
                self._all_chunks.append("\n")
                if self._main_depth > 0:
                    self._main_chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        was_skipping = self._skip_stack.pop() if self._skip_stack else False
        if not was_skipping:
            if low in self._BLOCK_TAGS:
                self._all_chunks.append("\n")
                if self._main_depth > 0:
                    self._main_chunks.append("\n")
            if low in {"article", "main"} and self._main_depth > 0:
                self._main_depth -= 1

    def handle_data(self, data: str) -> None:
        if not any(self._skip_stack) and data:
            self._all_chunks.append(data)
            if self._main_depth > 0:
                self._main_chunks.append(data)

    @staticmethod
    def _clean(chunks: list[str]) -> str:
        raw = "".join(chunks)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)

    def get_text(self) -> str:
        main_text = self._clean(self._main_chunks)
        if len(main_text) >= 120:
            return main_text
        return self._clean(self._all_chunks)


def _extract_html_text(html: str, max_chars: int = 3200) -> str:
    parser = _ArticleHTMLParser()
    parser.feed(html or "")
    parser.close()
    text = parser.get_text().strip()
    return text[: max(400, int(max_chars))]


def _is_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_multicast
    )


def _is_safe_public_url(url: str, *, resolve_dns: bool = False) -> bool:
    """Allow only public http(s) article URLs and reject localhost/private network targets."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "0.0.0.0"} or host.endswith((".local", ".internal", ".localhost")):
        return False
    if any(host == d or host.endswith("." + d) for d in _SKIP_ARTICLE_DOMAINS):
        return False
    path_low = (parsed.path or "").lower()
    if any(path_low.endswith(ext) for ext in _SKIP_BINARY_EXTS):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return _is_public_ip(str(ip))
    except ValueError:
        pass
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            ips = {info[4][0] for info in infos if info and info[4]}
            if not ips or not all(_is_public_ip(ip) for ip in ips):
                return False
        except OSError:
            return False
    return True


async def fetch_article_text(
    url: str,
    *,
    max_chars: int = 3200,
    proxy: str | None = None,
    timeout: float = 6.0,
) -> str:
    """Fetch and clean one public webpage article body (bounded size & timeout)."""
    clean_url = (url or "").strip()
    if not _is_safe_public_url(clean_url, resolve_dns=(proxy is None)):
        return ""

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    async def _download(use_proxy: str | None) -> str:
        kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
        if use_proxy:
            kwargs["proxy"] = use_proxy
        async with httpx.AsyncClient(**kwargs) as client:
            async with client.stream("GET", clean_url, headers=headers) as resp:
                if resp.status_code >= 400:
                    return ""
                if not _is_safe_public_url(str(resp.url), resolve_dns=False):
                    return ""
                ctype = (resp.headers.get("content-type") or "").lower()
                if "html" not in ctype and "text/plain" not in ctype:
                    return ""
                chunks: list[bytes] = []
                total = 0
                max_bytes = 1_500_000
                async for chunk in resp.aiter_bytes():
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= max_bytes:
                        break
                raw_bytes = b"".join(chunks)
                encoding = resp.encoding or "utf-8"
                decoded = raw_bytes.decode(encoding, errors="replace")
                if "text/plain" in ctype:
                    return decoded.strip()[: max(400, int(max_chars))]
                return _extract_html_text(decoded, max_chars=max_chars)

    attempts = [proxy, None] if proxy else [None]
    for use_proxy in attempts:
        try:
            text = await _download(use_proxy)
            if len(text) >= 80:
                return text
        except Exception as exc:
            logger.debug("[dialogflow_cx] 抓取全文失败 (%s): %s", clean_url, exc)
    return ""


async def summarize_with_aux_llm(
    *,
    query_or_topic: str,
    raw_material: str,
    api_base: str,
    api_key: str,
    model: str,
    proxy: str | None = None,
    timeout: float = 15.0,
) -> str:
    """Distill search snippets/article text via an optional OpenAI-compatible small LLM."""
    base = (api_base or "").strip().rstrip("/")
    mdl = (model or "").strip()
    if not base or not mdl or not raw_material.strip():
        return ""
    endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if (api_key or "").strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    payload = {
        "model": mdl,
        "temperature": 0.2,
        "max_tokens": 500,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是一个客观精炼的资料整理助手。请根据提供的联网搜索与网页正文，"
                    "提取与用户问题直接相关的核心事实、关键数据与结论，控制在 350 字以内，不要编造未出现的信息。"
                ),
            },
            {
                "role": "user",
                "content": f"主题/问题：{query_or_topic}\n\n原始网页资料：\n{raw_material[:9000]}",
            },
        ],
    }
    client_kwargs: dict[str, Any] = {"timeout": timeout}
    if proxy:
        client_kwargs["proxy"] = proxy

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            content = ((choices[0].get("message") or {}).get("content") or "").strip()
            return content
    except Exception as exc:
        logger.warning("[dialogflow_cx] 辅助小模型摘要失败，回退为原始搜索摘要: %s", exc)
    return ""


def _is_structured_json_task(prompt_text: str) -> bool:
    """Detect background plugin tasks that strictly require machine-readable JSON output."""
    low = (prompt_text or "").lower()
    if "json" not in low:
        return False
    markers = (
        "只输出",
        "仅输出",
        "输出一个完整json",
        "输出完整json",
        "严格",
        "不要markdown",
        "不要解释",
        "合法json",
        "合法的json",
        "strict",
        "json object",
        "valid json",
        "format",
    )
    return any(marker in low for marker in markers)


def _should_offer_auto_search(prompt_text: str) -> bool:
    """Skip injecting search instructions for health checks or strict-JSON plugin tasks."""
    low = (prompt_text or "").lower()
    if "reply `pong` only" in low or _is_structured_json_task(low):
        return False
    return True


def _sync_ddgs_search(
    query: str,
    *,
    max_results: int = 4,
    backend: str = "auto",
    proxy: str | None = None,
) -> list[dict[str, str]]:
    from ddgs import DDGS

    def _run(use_proxy: str | None) -> list[dict[str, str]]:
        kwargs: dict[str, Any] = {"timeout": 8}
        if use_proxy:
            kwargs["proxy"] = use_proxy
        raw = list(DDGS(**kwargs).text(query, backend=backend, max_results=max_results))
        items: list[dict[str, str]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").strip()
            body = str(entry.get("body") or "").strip()
            href = str(entry.get("href") or entry.get("url") or "").strip()
            if title or body:
                items.append({"title": title[:100], "body": body[:240], "href": href})
        return items

    attempts = [proxy, None] if proxy else [None]
    for use_proxy in attempts:
        try:
            items = _run(use_proxy)
            if items:
                return items
        except Exception as exc:
            logger.debug("[dialogflow_cx] 联网搜索尝试失败 (proxy=%s): %s", bool(use_proxy), exc)
    return []


async def run_web_search(
    query: str,
    *,
    max_results: int = 4,
    backend: str = "auto",
    proxy: str | None = None,
) -> list[dict[str, str]]:
    """Run keyless web search via optional ddgs package without blocking the event loop."""
    clean_query = (query or "").strip()[:120]
    if not clean_query:
        return []
    try:
        return await asyncio.to_thread(
            _sync_ddgs_search,
            clean_query,
            max_results=max(1, min(int(max_results), 8)),
            backend=(backend or "auto").strip() or "auto",
            proxy=proxy,
        )
    except ImportError:
        logger.info("[dialogflow_cx] 未安装 ddgs，跳过联网搜索（可执行 pip install ddgs 启用）。")
        return []
    except Exception as exc:
        logger.warning("[dialogflow_cx] 联网搜索异常: %s", exc)
        return []


def _format_search_results(
    query: str,
    items: Sequence[dict[str, str]],
    *,
    article_title: str = "",
    article_text: str = "",
    articles: Sequence[tuple[str, str]] = (),
) -> str:
    merged_articles: list[tuple[str, str]] = [
        (t, txt) for t, txt in articles if txt and txt.strip()
    ]
    if article_text and article_text.strip() and not merged_articles:
        merged_articles.append((article_title, article_text.strip()))
    if not items and not merged_articles:
        return f"【联网搜索结果（关键词：{query}）】\n未查到有效网页摘要，请如实说明不太确定或凭常识简短回答。"
    lines = [f"【联网搜索结果（关键词：{query}）】"]
    for idx, item in enumerate(items, start=1):
        title = item.get("title", "")
        body = item.get("body", "")
        lines.append(f"{idx}. {title} — {body}".strip(" —"))
    for idx, (a_title, a_text) in enumerate(merged_articles, start=1):
        label = f"正文精读 {idx}" if len(merged_articles) > 1 else "正文全篇摘录"
        header = f"【{label}（{a_title}）】" if a_title else f"【{label}】"
        lines.append(f"\n{header}\n{a_text}")
    return "\n".join(lines)


def _get_ocr_engine() -> Any | None:
    """Lazy-load optional rapidocr_onnxruntime engine once per process."""
    global _OCR_ENGINE, _OCR_UNAVAILABLE
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    if _OCR_UNAVAILABLE:
        return None
    with _OCR_LOCK:
        if _OCR_ENGINE is not None:
            return _OCR_ENGINE
        if _OCR_UNAVAILABLE:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR

            _OCR_ENGINE = RapidOCR()
            logger.info("[dialogflow_cx] 已加载本地 RapidOCR 引擎，支持图片转文字。")
            return _OCR_ENGINE
        except Exception as exc:
            _OCR_UNAVAILABLE = True
            logger.info(
                "[dialogflow_cx] 未启用本地 RapidOCR（可安装 rapidocr-onnxruntime 开启图片转文字）: %s",
                exc,
            )
            return None


def _run_ocr_on_bytes(image_bytes: bytes, max_chars: int = 1500) -> str:
    engine = _get_ocr_engine()
    if engine is None:
        return ""
    result, _ = engine(image_bytes)
    if not result:
        return ""
    lines: list[str] = []
    for item in result:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            txt = str(item[1] or "").strip()
            if txt:
                lines.append(txt)
    joined = " ".join(lines).strip()
    return joined[: max(100, int(max_chars))]


async def _load_image_bytes(image_ref: str) -> bytes | None:
    ref = (image_ref or "").strip()
    if not ref:
        return None
    if ref.startswith("data:") and "," in ref:
        _, b64 = ref.split(",", 1)
        return base64.b64decode(b64)
    local_path = Path(ref)
    if local_path.is_file():
        return await asyncio.to_thread(local_path.read_bytes)
    resolved = await resolve_image_ref_to_base64_data(ref)
    if resolved is None:
        return None
    data_url = resolved.to_data_url()
    if "," in data_url:
        _, b64 = data_url.split(",", 1)
        return base64.b64decode(b64)
    return None


async def extract_ocr_notes(
    image_refs: Sequence[str],
    *,
    max_chars: int = 1500,
) -> list[str]:
    """Run local RapidOCR on incoming image references and return readable text notes."""
    if not image_refs:
        return []
    if _get_ocr_engine() is None:
        return [
            f"[附带 {len(image_refs)} 张图片；未安装 rapidocr-onnxruntime，暂无法识别图片文字]"
        ]

    notes: list[str] = []
    for idx, ref in enumerate(image_refs, start=1):
        try:
            raw_bytes = await _load_image_bytes(ref)
            if not raw_bytes:
                notes.append(f"[图片{idx}：无法读取图片内容]")
                continue
            text = await asyncio.to_thread(_run_ocr_on_bytes, raw_bytes, max_chars)
            if text:
                notes.append(f"[图片{idx} 文字内容（OCR识别）：{text}]")
            else:
                notes.append(f"[图片{idx}：图中未检测到明显文字]")
        except Exception as exc:
            logger.warning("[dialogflow_cx] 本地图片 OCR 识别失败: %s", exc)
            notes.append(f"[图片{idx}：图片识别失败]")
    return notes


def _prepare_image_for_vlm(raw_bytes: bytes) -> tuple[str, bool]:
    """Normalize static images or stitch key frames of animated GIF/WebP into a compact JPEG data URL."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as img:
            n_frames = int(getattr(img, "n_frames", 1) or 1)
            is_animated = bool(getattr(img, "is_animated", False)) and n_frames > 1
            if is_animated:
                indices = sorted({0, n_frames // 2, n_frames - 1})
                frames: list[Any] = []
                for frame_idx in indices[:3]:
                    img.seek(frame_idx)
                    frame = img.convert("RGB")
                    frame.thumbnail((320, 320))
                    frames.append(frame)
                total_w = sum(f.width for f in frames)
                max_h = max(f.height for f in frames)
                canvas = Image.new("RGB", (total_w, max_h), (255, 255, 255))
                x_off = 0
                for frame in frames:
                    canvas.paste(frame, (x_off, (max_h - frame.height) // 2))
                    x_off += frame.width
                out = io.BytesIO()
                canvas.save(out, format="JPEG", quality=82)
                b64 = base64.b64encode(out.getvalue()).decode("ascii")
                return f"data:image/jpeg;base64,{b64}", True

            rgb = img.convert("RGB")
            rgb.thumbnail((1024, 1024))
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=85)
            b64 = base64.b64encode(out.getvalue()).decode("ascii")
            return f"data:image/jpeg;base64,{b64}", False
    except Exception:
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return f"data:image/jpeg;base64,{b64}", False


async def describe_image_with_vlm(
    raw_bytes: bytes,
    *,
    api_base: str,
    api_key: str,
    model: str,
    proxy: str | None = None,
    timeout: float = 25.0,
) -> str:
    """Use an OpenAI-compatible small vision model to describe an image, sticker, or GIF key-frame strip."""
    base = (api_base or "").strip().rstrip("/")
    mdl = (model or "").strip()
    if not base or not mdl or not raw_bytes:
        return ""
    data_url, is_animated = await asyncio.to_thread(_prepare_image_for_vlm, raw_bytes)
    endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if (api_key or "").strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    instruction = (
        "这是一张聊天动图（GIF）按时间顺序抽取的关键帧拼图。请用简短中文（100字以内）概括画面主角、动作变化、表达的情绪或梗，以及图上可见文字。"
        if is_animated
        else "请用简短中文（100字以内）客观描述这张图片或表情包的主角、表情情绪/含义、核心画面以及可见文字，不要编造。"
    )
    payload = {
        "model": mdl,
        "temperature": 0.2,
        "max_tokens": 220,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": instruction},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
    }
    client_kwargs: dict[str, Any] = {"timeout": timeout}
    if proxy:
        client_kwargs["proxy"] = proxy

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            desc = ((choices[0].get("message") or {}).get("content") or "").strip()
            if desc:
                return f"{'[动图]' if is_animated else '[图片]'} {desc}"
    except Exception as exc:
        logger.warning("[dialogflow_cx] 视觉小模型看图失败，将尝试回退本地 OCR: %s", exc)
    return ""


async def extract_visual_notes(
    image_refs: Sequence[str],
    *,
    mode: str = "ocr",
    max_chars: int = 1500,
    api_base: str = "",
    api_key: str = "",
    model: str = "",
    proxy: str | None = None,
) -> list[str]:
    """Extract text/visual descriptions from incoming images according to configured vision_mode."""
    if not image_refs or mode == "off":
        return []
    if mode != "vlm" or not (api_base.strip() and model.strip()):
        return await extract_ocr_notes(image_refs, max_chars=max_chars)

    notes: list[str] = []
    for idx, ref in enumerate(image_refs, start=1):
        try:
            raw_bytes = await _load_image_bytes(ref)
            if not raw_bytes:
                notes.append(f"[图片{idx}：无法读取图片内容]")
                continue
            desc = await describe_image_with_vlm(
                raw_bytes,
                api_base=api_base,
                api_key=api_key,
                model=model,
                proxy=proxy,
            )
            if desc:
                notes.append(f"[图片{idx} 视觉理解：{desc}]")
                continue
            ocr_text = await asyncio.to_thread(_run_ocr_on_bytes, raw_bytes, max_chars)
            if ocr_text:
                notes.append(f"[图片{idx} 文字内容（OCR识别）：{ocr_text}]")
            else:
                notes.append(f"[图片{idx}：暂无法识别图片画面或文字]")
        except Exception as exc:
            logger.warning("[dialogflow_cx] 图片视觉解析失败: %s", exc)
            notes.append(f"[图片{idx}：图片识别失败]")
    return notes


def _active_bridge_tools(func_tool: ToolSet | None, allowlist_raw: str = "") -> list[Any]:
    """Collect active AstrBot FunctionTools eligible for text-based tool-call bridging."""
    if func_tool is None or not getattr(func_tool, "tools", None):
        return []
    allowset = {
        name.strip()
        for name in re.split(r"[,，\s]+", (allowlist_raw or "").strip())
        if name.strip()
    }
    active: list[Any] = []
    for tool in func_tool.tools:
        if not getattr(tool, "active", True):
            continue
        name = str(getattr(tool, "name", "") or "").strip()
        if not name:
            continue
        if allowset and name not in allowset:
            continue
        active.append(tool)
    return active


def _format_tool_bridge_instruction(tools: Sequence[Any], max_chars: int = 1200) -> str:
    """Build a compact prompt header exposing AstrBot plugin tools to Dialogflow CX."""
    if not tools:
        return ""
    lines = [
        "【可用插件工具】当且仅当确实需要执行动作（如发送表情包、查询插件信息）时，"
        '输出 `[TOOL_CALL: {"name":"工具名","args":{"参数":"值"}}]`（单行合法 JSON，参数须匹配下表）；'
        "普通纯文字闲聊不要输出该标签："
    ]
    used = len(lines[0])
    for tool in tools:
        name = str(getattr(tool, "name", "") or "").strip()
        desc = re.sub(r"\s+", " ", str(getattr(tool, "description", "") or "")).strip()[:64]
        params = getattr(tool, "parameters", None) or {}
        props = params.get("properties") if isinstance(params, dict) else {}
        required = set(params.get("required") or []) if isinstance(params, dict) else set()
        arg_specs: list[str] = []
        if isinstance(props, dict):
            for p_name, p_meta in list(props.items())[:4]:
                p_type = str((p_meta or {}).get("type") or "string") if isinstance(p_meta, dict) else "string"
                mark = "*" if p_name in required else ""
                arg_specs.append(f"{p_name}{mark}:{p_type}")
        sig = f"- {name}({', '.join(arg_specs)}): {desc}"
        if used + len(sig) + 1 > max_chars:
            break
        lines.append(sig)
        used += len(sig) + 1
    return "\n".join(lines)


def _extract_tool_calls(
    reply_text: str,
    tools: Sequence[Any],
) -> tuple[list[tuple[str, dict[str, Any], str]], str]:
    """Parse validated [TOOL_CALL: {...}] directives from model text and return remaining text."""
    if not reply_text or not tools:
        return [], reply_text
    valid_names = {str(getattr(t, "name", "") or "").strip() for t in tools}
    decoder = json.JSONDecoder()
    calls: list[tuple[str, dict[str, Any], str]] = []
    spans: list[tuple[int, int]] = []

    pos = 0
    while True:
        match = _TOOL_CALL_PREFIX_RE.search(reply_text, pos)
        if not match:
            break
        json_start = match.end()
        try:
            obj, json_end = decoder.raw_decode(reply_text, json_start)
        except json.JSONDecodeError:
            pos = match.end()
            continue
        close_idx = reply_text.find("]", json_end)
        if close_idx == -1:
            pos = json_end
            continue
        spans.append((match.start(), close_idx + 1))
        pos = close_idx + 1
        if isinstance(obj, dict):
            tool_name = str(obj.get("name") or "").strip()
            tool_args = obj.get("args") if "args" in obj else obj.get("arguments", {})
            if tool_name in valid_names and isinstance(tool_args, dict):
                calls.append((tool_name, tool_args, f"cx_call_{uuid.uuid4().hex[:10]}"))

    if not spans:
        return [], reply_text

    out_parts: list[str] = []
    last = 0
    for start, end in spans:
        out_parts.append(reply_text[last:start])
        last = end
    out_parts.append(reply_text[last:])
    cleaned = re.sub(r"\n{3,}", "\n\n", "".join(out_parts)).strip()
    return calls, cleaned


def _extract_latest_context_images(contexts: Sequence[dict[str, Any]]) -> list[str]:
    """Collect image URLs from the latest user context turn when image_urls arg is empty."""
    if not contexts:
        return []
    last = contexts[-1]
    if not isinstance(last, dict) or str(last.get("role") or "").lower() != "user":
        return []
    content = last.get("content")
    if not isinstance(content, list):
        return []
    refs: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if str(item.get("type") or "").lower() == "image_url":
            img = item.get("image_url")
            url = img.get("url") if isinstance(img, dict) else img
            if isinstance(url, str) and url.strip():
                refs.append(url.strip())
    return refs


def _register_or_update_provider_adapter(
    provider_type_name: str,
    desc: str,
    *,
    provider_type: ProviderType,
    default_config_tmpl: dict[str, Any],
    provider_display_name: str,
):
    """Register a provider adapter safely across AstrBot hot-reloads."""

    def decorator(cls):
        tmpl = copy.deepcopy(default_config_tmpl)
        tmpl.setdefault("type", provider_type_name)
        tmpl.setdefault("enable", False)
        tmpl.setdefault("id", provider_type_name)

        if provider_type_name in provider_cls_map:
            meta = provider_cls_map[provider_type_name]
            meta.desc = desc
            meta.provider_type = provider_type
            meta.cls_type = cls
            meta.default_config_tmpl = tmpl
            meta.provider_display_name = provider_display_name
            logger.debug("Updated reloaded provider adapter: %s", provider_type_name)
            return cls

        return register_provider_adapter(
            provider_type_name,
            desc,
            provider_type=provider_type,
            default_config_tmpl=tmpl,
            provider_display_name=provider_display_name,
        )(cls)

    return decorator


def _candidate_key_dirs() -> list[Path]:
    dirs: list[Path] = [PLUGIN_DIR]
    try:
        data_dir = Path(get_astrbot_data_path()).resolve()
        if data_dir not in dirs:
            dirs.append(data_dir)
    except Exception:
        pass
    cwd = Path.cwd().resolve()
    if cwd not in dirs:
        dirs.append(cwd)
    return dirs


def _build_cx_config(provider_config: dict[str, Any]) -> CXConfig:
    env_defaults = load_env_file(PLUGIN_DIR / "config.env")
    raw_key_input = (
        str(provider_config.get("cx_key_file") or "").strip()
        or env_defaults.get("CX_KEY_FILE", "")
        or "gcp-cx-key.json"
    )
    inline_info = parse_inline_service_account_json(raw_key_input)
    key_path = None if inline_info is not None else resolve_key_path(raw_key_input, _candidate_key_dirs())

    project_id = (
        str(provider_config.get("cx_project_id") or "").strip()
        or (str(inline_info.get("project_id") or "").strip() if inline_info else "")
        or env_defaults.get("CX_PROJECT_ID", "")
    )
    location = (
        str(provider_config.get("cx_location") or "").strip()
        or env_defaults.get("CX_LOCATION", "")
        or "global"
    )
    agent_id = (
        str(provider_config.get("cx_agent_id") or "").strip()
        or env_defaults.get("CX_AGENT_ID", "")
    )
    language_code = (
        str(provider_config.get("cx_language_code") or "").strip()
        or env_defaults.get("CX_LANGUAGE_CODE", "")
        or "zh-cn"
    )
    proxy = (
        str(provider_config.get("proxy") or "").strip()
        or env_defaults.get("CX_PROXY", "")
        or None
    )
    timeout = float(provider_config.get("timeout") or 45)
    return CXConfig(
        key_file=key_path,
        project_id=project_id,
        location=location,
        agent_id=agent_id,
        language_code=language_code,
        proxy=proxy,
        timeout=timeout,
        service_account_info=inline_info,
    )


def _flatten_content(content: Any) -> str:
    """Convert AstrBot/OpenAI message content into compact text without raw base64 blobs."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
                continue
            if not isinstance(item, dict):
                dumped = getattr(item, "model_dump", None)
                if callable(dumped):
                    item = dumped()
                else:
                    continue
            item_type = str(item.get("type") or "").lower()
            if item_type == "text":
                txt = str(item.get("text") or "").strip()
                if txt:
                    parts.append(txt)
            elif item_type in {"image_url", "image"}:
                parts.append("[图片]")
            elif item_type in {"audio_url", "input_audio", "audio"}:
                parts.append("[音频]")
            elif item_type in {"video_url", "video"}:
                parts.append("[视频]")
        return " ".join(parts).strip()
    return str(content).strip()


def serialize_astrbot_request(
    *,
    prompt: str | None = None,
    contexts: Sequence[dict[str, Any]] | None = None,
    system_prompt: str | None = None,
    extra_user_content_parts: Sequence[Any] | None = None,
    tool_calls_result: ToolCallsResult | Sequence[ToolCallsResult] | None = None,
    image_urls: Sequence[str] | None = None,
    audio_urls: Sequence[str] | None = None,
    image_notes: Sequence[str] | None = None,
    max_system_chars: int = 6000,
    max_history_chars: int = 3500,
    structured_json: bool = False,
) -> str:
    """Serialize AstrBot chat inputs into a single Dialogflow CX Playbook prompt."""
    system_parts: list[str] = []
    if system_prompt and system_prompt.strip():
        system_parts.append(system_prompt.strip())

    history_lines: list[str] = []
    for msg in contexts or ():
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        text = _flatten_content(msg.get("content"))
        if role == "system":
            if text:
                system_parts.append(text)
        elif role == "user":
            if text:
                history_lines.append(f"用户：{text}")
        elif role == "assistant":
            if text:
                history_lines.append(f"助手：{text}")
        elif role == "tool":
            if text:
                history_lines.append(f"[工具结果] {text}")

    if tool_calls_result:
        results = (
            [tool_calls_result]
            if isinstance(tool_calls_result, ToolCallsResult)
            else list(tool_calls_result)
        )
        for item in results:
            for msg in item.to_openai_messages():
                if msg.get("role") == "tool":
                    t = _flatten_content(msg.get("content"))
                    if t:
                        history_lines.append(f"[工具结果] {t}")

    current_parts: list[str] = []
    if prompt and prompt.strip():
        current_parts.append(prompt.strip())

    if extra_user_content_parts:
        extra_text = _flatten_content(list(extra_user_content_parts))
        if extra_text:
            current_parts.append(extra_text)

    if image_notes:
        current_parts.extend(note for note in image_notes if note and note.strip())
    elif image_urls:
        current_parts.append(
            f"[附带 {len(image_urls)} 张图片；当前 Dialogflow CX 文本通道不直接解析原始画面]"
        )
    if audio_urls:
        current_parts.append(
            f"[附带 {len(audio_urls)} 段音频；建议开启 AstrBot STT 语音转文字]"
        )

    current_input = "\n".join(current_parts).strip()
    if not current_input and history_lines and history_lines[-1].startswith("用户："):
        current_input = history_lines.pop()[3:].strip()
    elif (
        image_notes
        and not (prompt and prompt.strip())
        and history_lines
        and history_lines[-1].startswith("用户：")
    ):
        latest_user = history_lines.pop()[3:].strip()
        current_input = f"{latest_user}\n{current_input}".strip()

    reply_hint = (
        "重要：当前为结构化数据任务，请严格按上述格式只输出合法 JSON，不要附带任何解释或多余文字，严禁结束会话。"
        if structured_json
        else "请结合【最近对话上下文】自然延续上一句的话题直接回复（不要忘记刚说过的话，不要结束会话，不要输出多余前缀）："
    )
    return format_chat_prompt(
        system_prompt="\n\n".join(system_parts),
        history_lines=history_lines[-16:],
        current_input=current_input or "请继续回复。",
        max_system_chars=max_system_chars,
        max_history_chars=max_history_chars,
        reply_hint=reply_hint,
    )


def _read_pcm16_wav(wav_path: Path, ffmpeg_path: str = "") -> tuple[bytes, int]:
    """Read mono 16-bit PCM bytes + sample rate from WAV, transcoding via ffmpeg if needed."""
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        if channels == 1 and sampwidth == 2 and framerate in {8000, 16000, 24000, 32000, 44100, 48000}:
            return wf.readframes(wf.getnframes()), framerate

    ffmpeg_bin = ffmpeg_path.strip() or shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError(
            "语音文件不是单声道 16-bit PCM WAV，且未检测到 ffmpeg；请安装 ffmpeg 或在配置中填写 ffmpeg_path。"
        )

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        out_path = Path(tmp.name)
    try:
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(wav_path),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-sample_fmt",
                "s16",
                str(out_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        with wave.open(str(out_path), "rb") as wf:
            return wf.readframes(wf.getnframes()), wf.getframerate()
    finally:
        out_path.unlink(missing_ok=True)


@_register_or_update_provider_adapter(
    CHAT_PROVIDER_TYPE,
    "Google Cloud Conversational Agents（Dialogflow CX Playbooks）轻量化对话提供商",
    provider_type=ProviderType.CHAT_COMPLETION,
    default_config_tmpl=CHAT_DEFAULT_CONFIG_TMPL,
    provider_display_name="Dialogflow CX (Google Cloud)",
)
class DialogflowCXChatProvider(Provider):
    """AstrBot Chat Completion provider backed by Dialogflow CX Playbooks."""

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)
        self.cx_config = _build_cx_config(provider_config)
        self.cx_client = DialogflowCXClient(self.cx_config)
        self.max_system_chars = int(provider_config.get("max_system_chars") or 6000)
        self.max_history_chars = int(provider_config.get("max_history_chars") or 3500)
        self.set_model(str(provider_config.get("model") or "dialogflow-cx-playbook"))

    def _effective_search_mode(self) -> str:
        mode = str(_cfg_value(self.provider_config, "web_search_mode", "")).strip().lower()
        if mode in {"off", "builtin", "aux_llm"}:
            return mode
        # Backward compatibility for older enable_auto_search boolean configs.
        legacy = _cfg_value(self.provider_config, "enable_auto_search", True)
        return "builtin" if legacy else "off"

    def _effective_vision_mode(self) -> str:
        mode = str(_cfg_value(self.provider_config, "vision_mode", "")).strip().lower()
        if mode in {"off", "ocr", "vlm"}:
            return mode
        legacy = _cfg_value(self.provider_config, "enable_local_ocr", True)
        return "ocr" if legacy else "off"

    def _resolve_vision_llm_settings(self) -> tuple[str, str, str, str | None]:
        reuse_aux = bool(_cfg_value(self.provider_config, "vision_reuse_aux_llm", True))
        if reuse_aux:
            api_base = str(_cfg_value(self.provider_config, "aux_api_base", "")).strip()
            api_key = str(_cfg_value(self.provider_config, "aux_api_key", "")).strip()
            model = str(_cfg_value(self.provider_config, "aux_model", "")).strip()
            use_proxy = bool(_cfg_value(self.provider_config, "aux_use_proxy", False))
        else:
            api_base = str(_cfg_value(self.provider_config, "vision_api_base", "")).strip()
            api_key = str(_cfg_value(self.provider_config, "vision_api_key", "")).strip()
            model = str(_cfg_value(self.provider_config, "vision_model", "")).strip()
            use_proxy = bool(_cfg_value(self.provider_config, "vision_use_proxy", False))
        return api_base, api_key, model, (self.cx_client._active_proxy if use_proxy else None)

    def get_current_key(self) -> str:
        if self.cx_config.service_account_info is not None:
            return "<inline-service-account-json>"
        return str(self.cx_config.key_file or "")

    def set_key(self, key: str) -> None:
        clean = (key or "").strip()
        if not clean:
            return
        inline_info = parse_inline_service_account_json(clean)
        if inline_info is not None:
            self.cx_config.service_account_info = inline_info
            self.cx_config.key_file = None
        else:
            self.cx_config.service_account_info = None
            self.cx_config.key_file = resolve_key_path(clean, _candidate_key_dirs())

    async def get_models(self) -> list[str]:
        return [self.get_model() or "dialogflow-cx-playbook"]

    async def _maybe_distill_with_aux_llm(self, topic: str, raw_material: str) -> str:
        if self._effective_search_mode() != "aux_llm":
            return ""
        api_base = str(_cfg_value(self.provider_config, "aux_api_base", "")).strip()
        api_key = str(_cfg_value(self.provider_config, "aux_api_key", "")).strip()
        model = str(_cfg_value(self.provider_config, "aux_model", "")).strip()
        use_proxy = bool(_cfg_value(self.provider_config, "aux_use_proxy", False))
        if not api_base or not model:
            return ""
        return await summarize_with_aux_llm(
            query_or_topic=topic,
            raw_material=raw_material,
            api_base=api_base,
            api_key=api_key,
            model=model,
            proxy=self.cx_client._active_proxy if use_proxy else None,
        )

    async def text_chat(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: ToolSet | None = None,
        contexts: list[Message] | list[dict] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        extra_user_content_parts: list[ContentPart] | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> LLMResponse:
        del session_id, model, tool_choice, request_max_retries, kwargs

        vision_mode = self._effective_vision_mode()
        ocr_max_chars = int(_cfg_value(self.provider_config, "ocr_max_chars", 1500) or 1500)
        search_mode = self._effective_search_mode()
        search_max_results = int(_cfg_value(self.provider_config, "search_max_results", 4) or 4)
        search_backend = str(_cfg_value(self.provider_config, "search_backend", "auto") or "auto").strip()
        search_read_full_article = bool(_cfg_value(self.provider_config, "search_read_full_article", True))
        search_max_articles = max(1, min(int(_cfg_value(self.provider_config, "search_max_articles", 3) or 3), 3))
        search_article_max_chars = int(_cfg_value(self.provider_config, "search_article_max_chars", 2400) or 2400)
        enable_tool_bridge = bool(_cfg_value(self.provider_config, "enable_tool_bridge", True))
        tool_bridge_allowlist = str(_cfg_value(self.provider_config, "tool_bridge_allowlist", "") or "")

        dict_contexts = self._ensure_message_to_dicts(contexts)
        image_notes: list[str] = []
        if vision_mode != "off":
            target_images = list(image_urls or ()) or _extract_latest_context_images(dict_contexts)
            if target_images:
                v_base, v_key, v_model, v_proxy = self._resolve_vision_llm_settings()
                image_notes = await extract_visual_notes(
                    target_images,
                    mode=vision_mode,
                    max_chars=ocr_max_chars,
                    api_base=v_base,
                    api_key=v_key,
                    model=v_model,
                    proxy=v_proxy,
                )

        is_structured_json = _is_structured_json_task(prompt or "")
        full_prompt = serialize_astrbot_request(
            prompt=prompt,
            contexts=dict_contexts,
            system_prompt=system_prompt,
            extra_user_content_parts=extra_user_content_parts,
            tool_calls_result=tool_calls_result,
            image_urls=image_urls,
            audio_urls=audio_urls,
            image_notes=image_notes,
            max_system_chars=self.max_system_chars,
            max_history_chars=self.max_history_chars,
            structured_json=is_structured_json,
        )
        if not is_structured_json and _is_structured_json_task(full_prompt):
            is_structured_json = True
            full_prompt = serialize_astrbot_request(
                prompt=prompt,
                contexts=dict_contexts,
                system_prompt=system_prompt,
                extra_user_content_parts=extra_user_content_parts,
                tool_calls_result=tool_calls_result,
                image_urls=image_urls,
                audio_urls=audio_urls,
                image_notes=image_notes,
                max_system_chars=self.max_system_chars,
                max_history_chars=self.max_history_chars,
                structured_json=True,
            )
        offer_search = (search_mode != "off") and _should_offer_auto_search(full_prompt)
        bridge_tools = (
            _active_bridge_tools(func_tool, tool_bridge_allowlist)
            if enable_tool_bridge and not is_structured_json and "reply `pong` only" not in full_prompt.lower()
            else []
        )
        prefix_blocks: list[str] = []
        if offer_search:
            prefix_blocks.append(_AUTO_SEARCH_INSTRUCTION)
        if bridge_tools:
            tool_header = _format_tool_bridge_instruction(bridge_tools)
            if tool_header:
                prefix_blocks.append(tool_header)
        first_prompt = "\n\n".join([*prefix_blocks, full_prompt]) if prefix_blocks else full_prompt
        reply = await self.cx_client.detect_intent_text(first_prompt)
        if not reply:
            logger.warning(
                "[dialogflow_cx] 首次返回空文本（可能触发 END_SESSION），正在以精简上下文自动重试一次。"
            )
            sys_msgs = [
                m for m in dict_contexts
                if isinstance(m, dict) and str(m.get("role") or "").lower() == "system"
            ]
            non_sys = [
                m for m in dict_contexts
                if not (isinstance(m, dict) and str(m.get("role") or "").lower() == "system")
            ]
            if is_structured_json:
                # Chat personas often conflict with strict-JSON plugin tasks and trigger END_SESSION.
                compact_contexts = non_sys[-6:] if dict_contexts else None
                retry_system_prompt = None
            else:
                compact_contexts = [*sys_msgs[:1], *non_sys[-8:]] if dict_contexts else None
                retry_system_prompt = system_prompt
            compact_prompt = serialize_astrbot_request(
                prompt=prompt,
                contexts=compact_contexts,
                system_prompt=retry_system_prompt,
                extra_user_content_parts=extra_user_content_parts,
                tool_calls_result=tool_calls_result,
                image_urls=image_urls,
                audio_urls=audio_urls,
                image_notes=image_notes,
                max_system_chars=min(self.max_system_chars, 1600),
                max_history_chars=min(self.max_history_chars, 2000),
                structured_json=is_structured_json,
            )
            reply = await self.cx_client.detect_intent_text(compact_prompt)

        # Model-driven self-initiated web search / single-article full read (capped at 1 round).
        if offer_search and reply:
            search_match = _SEARCH_TAG_RE.search(reply)
            read_match = _READ_TAG_RE.search(reply) if not search_match else None
            if search_match:
                query = search_match.group(1).strip()
                logger.info("[dialogflow_cx] 模型触发自主联网搜索 (%s): %s", search_mode, query)
                items = await run_web_search(
                    query,
                    max_results=search_max_results,
                    backend=search_backend,
                    proxy=self.cx_client._active_proxy,
                )
                articles: list[tuple[str, str]] = []
                if search_read_full_article and items:
                    candidates = [c for c in items if (c.get("href") or "").strip()][
                        : max(search_max_articles + 1, 4)
                    ]
                    fetched_texts = await asyncio.gather(
                        *(
                            fetch_article_text(
                                str(c.get("href") or ""),
                                max_chars=search_article_max_chars,
                                proxy=self.cx_client._active_proxy,
                            )
                            for c in candidates
                        ),
                        return_exceptions=True,
                    )
                    for candidate, fetched in zip(candidates, fetched_texts):
                        if isinstance(fetched, str) and fetched.strip():
                            articles.append((candidate.get("title") or candidate.get("href") or "", fetched.strip()))
                            if len(articles) >= search_max_articles:
                                break
                raw_block = _format_search_results(
                    query,
                    items,
                    articles=articles,
                )
                distilled = await self._maybe_distill_with_aux_llm(query, raw_block)
                if distilled:
                    final_block = f"【辅助模型整理的联网摘要（关键词：{query}）】\n{distilled}"
                else:
                    # Without an auxiliary summarizer, cap per-article length so up to 3 articles fit cleanly.
                    if len(articles) > 1:
                        per_cap = max(850, 3600 // len(articles))
                        trimmed_articles = [(t, txt[:per_cap]) for t, txt in articles]
                        final_block = _format_search_results(query, items, articles=trimmed_articles)
                    else:
                        final_block = raw_block
                followup_prompt = (
                    f"{full_prompt}\n\n{final_block}\n\n"
                    "请根据以上刚查到的真实资料，严格按角色人设用自然口语直接回答用户（本轮严禁再输出 [SEARCH: ...] 或 [READ: ...] 标签，不要结束会话）："
                )
                second_reply = await self.cx_client.detect_intent_text(followup_prompt)
                cleaned_second = _READ_TAG_RE.sub("", _SEARCH_TAG_RE.sub("", second_reply or "")).strip()
                if not cleaned_second and articles:
                    compact_articles = [(t, txt[:600]) for t, txt in articles[:2]]
                    compact_block = _format_search_results(query, items[:3], articles=compact_articles)
                    compact_followup = (
                        f"用户问：{prompt or '请回答最新消息'}\n\n{compact_block}\n\n"
                        "请用自然简短口语直接回答用户（不要输出任何方括号标签，不要结束会话）："
                    )
                    retry_reply = await self.cx_client.detect_intent_text(compact_followup)
                    cleaned_second = _READ_TAG_RE.sub("", _SEARCH_TAG_RE.sub("", retry_reply or "")).strip()
                reply = (
                    cleaned_second
                    or _READ_TAG_RE.sub("", _SEARCH_TAG_RE.sub("", reply)).strip()
                    or "刚去帮你搜了一下，结果有点零散，你再说具体点我接着查~"
                )
            elif read_match and search_read_full_article:
                target_url = read_match.group(1).strip()
                logger.info("[dialogflow_cx] 模型触发单篇网页全文阅读: %s", target_url)
                article_text = await fetch_article_text(
                    target_url,
                    max_chars=search_article_max_chars,
                    proxy=self.cx_client._active_proxy,
                )
                if article_text:
                    distilled = await self._maybe_distill_with_aux_llm(target_url, article_text)
                    article_block = (
                        f"【辅助模型整理的网页要点（{target_url}）】\n{distilled}"
                        if distilled
                        else f"【网页正文全篇摘录（{target_url}）】\n{article_text}"
                    )
                else:
                    article_block = (
                        f"【网页读取结果】未能读取 {target_url} 的公开正文内容（可能需要浏览器动态加载或有访问限制），请自然告知用户。"
                    )
                followup_prompt = (
                    f"{full_prompt}\n\n{article_block}\n\n"
                    "请根据以上刚读到的网页结果，严格按角色人设用自然口语直接回答用户（本轮严禁再输出 [READ: ...] 或 [SEARCH: ...] 标签，不要结束会话）："
                )
                second_reply = await self.cx_client.detect_intent_text(followup_prompt)
                cleaned_second = _READ_TAG_RE.sub("", _SEARCH_TAG_RE.sub("", second_reply or "")).strip()
                if not cleaned_second:
                    compact_followup = (
                        f"网页读取结果：\n{article_block[:1600]}\n\n"
                        "请用自然简短中文口语告诉用户结果（不要输出任何方括号标签，不要结束会话）："
                    )
                    retry_reply = await self.cx_client.detect_intent_text(compact_followup)
                    cleaned_second = _READ_TAG_RE.sub("", _SEARCH_TAG_RE.sub("", retry_reply or "")).strip()
                reply = (
                    cleaned_second
                    or _READ_TAG_RE.sub("", _SEARCH_TAG_RE.sub("", reply)).strip()
                    or "这个网页刚才打不开正文，你把关键内容截个图发我看看？"
                )

        if bridge_tools and reply:
            parsed_calls, clean_reply = _extract_tool_calls(reply, bridge_tools)
            if parsed_calls:
                logger.info(
                    "[dialogflow_cx] 工具桥接触发 AstrBot 工具调用: %s",
                    [item[0] for item in parsed_calls],
                )
                return LLMResponse(
                    role="tool",
                    completion_text=clean_reply,
                    result_chain=MessageChain().message(clean_reply) if clean_reply else None,
                    tools_call_name=[item[0] for item in parsed_calls],
                    tools_call_args=[item[1] for item in parsed_calls],
                    tools_call_ids=[item[2] for item in parsed_calls],
                    finish_reason="tool_calls",
                )

        return LLMResponse(
            role="assistant",
            completion_text=reply,
            result_chain=MessageChain().message(reply),
            finish_reason="stop",
        )

    async def text_chat_stream(
        self,
        prompt: str | None = None,
        session_id: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        func_tool: ToolSet | None = None,
        contexts: list[Message] | list[dict] | None = None,
        system_prompt: str | None = None,
        tool_calls_result: ToolCallsResult | list[ToolCallsResult] | None = None,
        model: str | None = None,
        tool_choice: Literal["auto", "required"] = "auto",
        request_max_retries: int | None = None,
        **kwargs,
    ) -> AsyncGenerator[LLMResponse, None]:
        resp = await self.text_chat(
            prompt=prompt,
            session_id=session_id,
            image_urls=image_urls,
            audio_urls=audio_urls,
            func_tool=func_tool,
            contexts=contexts,
            system_prompt=system_prompt,
            tool_calls_result=tool_calls_result,
            model=model,
            tool_choice=tool_choice,
            request_max_retries=request_max_retries,
            **kwargs,
        )
        yield LLMResponse(
            role=resp.role,
            completion_text=resp.completion_text,
            result_chain=resp.result_chain,
            tools_call_name=resp.tools_call_name,
            tools_call_args=resp.tools_call_args,
            tools_call_ids=resp.tools_call_ids,
            is_chunk=False,
            finish_reason=resp.finish_reason,
        )

    async def terminate(self) -> None:
        self.cx_client.close()


@_register_or_update_provider_adapter(
    STT_PROVIDER_TYPE,
    "Google Cloud Dialogflow CX AudioInput 语音转文字（可选，默认关闭）",
    provider_type=ProviderType.SPEECH_TO_TEXT,
    default_config_tmpl=STT_DEFAULT_CONFIG_TMPL,
    provider_display_name="Dialogflow CX STT (Google Cloud)",
)
class DialogflowCXSTTProvider(STTProvider):
    """Optional STT provider using Dialogflow CX AudioInput transcription."""

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)
        self.cx_config = _build_cx_config(provider_config)
        self.cx_client = DialogflowCXClient(self.cx_config)
        self.ffmpeg_path = str(provider_config.get("ffmpeg_path") or "").strip()

    async def get_text(self, audio_url: str) -> str:
        async with MediaResolver(
            audio_url,
            media_type="audio",
            default_suffix=".wav",
        ).as_path(target_format="wav") as audio:
            pcm_bytes, sample_rate = await asyncio.to_thread(
                _read_pcm16_wav,
                Path(audio.path),
                self.ffmpeg_path,
            )
        return await self.cx_client.detect_intent_audio(
            pcm_bytes,
            sample_rate_hertz=sample_rate,
        )

    async def terminate(self) -> None:
        self.cx_client.close()
