from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import wave
from pathlib import Path
from typing import Any

import pytest

_ASTRBOT_ENV = os.environ.get("ASTRBOT_ROOT", "").strip()
if _ASTRBOT_ENV:
    _root = Path(_ASTRBOT_ENV).expanduser().resolve()
    if _root.is_dir() and str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

astrbot_core = pytest.importorskip("astrbot.core.provider.register")


def test_provider_registration_and_hot_reload_are_idempotent() -> None:
    import dialogflow_cx_provider

    assert dialogflow_cx_provider.CHAT_PROVIDER_TYPE in astrbot_core.provider_cls_map
    assert dialogflow_cx_provider.STT_PROVIDER_TYPE in astrbot_core.provider_cls_map

    reloaded = importlib.reload(dialogflow_cx_provider)
    assert reloaded.CHAT_PROVIDER_TYPE in astrbot_core.provider_cls_map
    assert reloaded.STT_PROVIDER_TYPE in astrbot_core.provider_cls_map

    chat_meta = astrbot_core.provider_cls_map[reloaded.CHAT_PROVIDER_TYPE]
    assert chat_meta.cls_type is reloaded.DialogflowCXChatProvider
    assert chat_meta.default_config_tmpl["provider_type"] == "chat_completion"
    assert chat_meta.default_config_tmpl["enable"] is False

    stt_meta = astrbot_core.provider_cls_map[reloaded.STT_PROVIDER_TYPE]
    assert stt_meta.cls_type is reloaded.DialogflowCXSTTProvider
    assert stt_meta.default_config_tmpl["enable"] is False


def test_serialize_astrbot_request_strips_multimodal_blobs() -> None:
    import dialogflow_cx_provider

    prompt = dialogflow_cx_provider.serialize_astrbot_request(
        system_prompt="你是群聊助手",
        contexts=[
            {"role": "system", "content": "保持简短"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看看这个"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            },
            {"role": "assistant", "content": "好的"},
        ],
        prompt="刚刚发了语音",
        image_urls=["file:///tmp/a.png"],
        audio_urls=["file:///tmp/b.wav"],
    )
    assert "你是群聊助手" in prompt
    assert "保持简短" in prompt
    assert "data:image/png;base64" not in prompt
    assert "[图片]" in prompt
    assert "附带 1 张图片" in prompt
    assert "附带 1 段音频" in prompt


def test_chat_provider_text_chat_stream_and_inline_json_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dialogflow_cx_provider

    inline_json = json.dumps(
        {
            "type": "service_account",
            "project_id": "proj-inline",
            "client_email": "bot@proj-inline.iam.gserviceaccount.com",
            "private_key": "-----BEGIN PRIVATE KEY-----\nDUMMY\n-----END PRIVATE KEY-----\n",
        }
    )

    provider = dialogflow_cx_provider.DialogflowCXChatProvider(
        provider_config={
            "id": "cx-test",
            "type": dialogflow_cx_provider.CHAT_PROVIDER_TYPE,
            "cx_key_file": inline_json,
            "cx_project_id": "",
            "cx_agent_id": "agent-1",
            "cx_location": "global",
            "cx_language_code": "zh-cn",
            "proxy": "http://127.0.0.1:7890",
            "model": "dialogflow-cx-playbook",
        },
        provider_settings={},
    )
    # Must auto-fill project_id from inline JSON and never leak raw key via get_current_key().
    assert provider.cx_config.project_id == "proj-inline"
    assert provider.get_current_key() == "<inline-service-account-json>"

    captured: list[str] = []

    async def fake_detect(text: str) -> str:
        captured.append(text)
        return "PONG"

    monkeypatch.setattr(provider.cx_client, "detect_intent_text", fake_detect)

    async def _run() -> tuple[str, list[Any]]:
        resp = await provider.text_chat(prompt="REPLY `PONG` ONLY")
        chunks = [c async for c in provider.text_chat_stream(prompt="再来一句")]
        await provider.terminate()
        return resp.completion_text, chunks

    text, chunks = asyncio.run(_run())
    assert text == "PONG"
    assert len(chunks) == 1
    assert chunks[0].completion_text == "PONG"
    assert chunks[0].is_chunk is False
    assert len(captured) == 2


def test_read_pcm16_wav_direct_mono(tmp_path: Path) -> None:
    import dialogflow_cx_provider

    wav_file = tmp_path / "sample.wav"
    with wave.open(str(wav_file), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 160)

    pcm, rate = dialogflow_cx_provider._read_pcm16_wav(wav_file)
    assert rate == 16000
    assert len(pcm) == 320


def test_local_ocr_extracts_text_from_image_and_injects_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("rapidocr_onnxruntime")
    from PIL import Image, ImageDraw, ImageFont

    import dialogflow_cx_provider

    img_path = tmp_path / "hello_ocr.png"
    img = Image.new("RGB", (420, 120), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = None
    for candidate in (
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\arial.ttf"),
    ):
        if candidate.is_file():
            font = ImageFont.truetype(str(candidate), 42)
            break
    draw.text((24, 32), "HELLO 2026", fill=(0, 0, 0), font=font)
    img.save(img_path)

    key_file = tmp_path / "gcp-cx-key.json"
    key_file.write_text("{}", encoding="utf-8")

    provider = dialogflow_cx_provider.DialogflowCXChatProvider(
        provider_config={
            "id": "cx-ocr-test",
            "type": dialogflow_cx_provider.CHAT_PROVIDER_TYPE,
            "cx_key_file": str(key_file),
            "cx_project_id": "proj-1",
            "cx_agent_id": "agent-1",
            "enable_local_ocr": True,
        },
        provider_settings={},
    )

    captured: list[str] = []

    async def fake_detect(text: str) -> str:
        captured.append(text)
        return "看到了"

    monkeypatch.setattr(provider.cx_client, "detect_intent_text", fake_detect)

    async def _run() -> str:
        resp = await provider.text_chat(prompt="图里写了啥", image_urls=[str(img_path)])
        await provider.terminate()
        return resp.completion_text

    reply = asyncio.run(_run())
    assert reply == "看到了"
    assert len(captured) == 1
    assert "OCR识别" in captured[0]
    assert "2026" in captured[0]


def test_chat_provider_retries_compactly_on_empty_end_session_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dialogflow_cx_provider

    key_file = tmp_path / "gcp-cx-key.json"
    key_file.write_text("{}", encoding="utf-8")

    provider = dialogflow_cx_provider.DialogflowCXChatProvider(
        provider_config={
            "id": "cx-retry-test",
            "type": dialogflow_cx_provider.CHAT_PROVIDER_TYPE,
            "cx_key_file": str(key_file),
            "cx_project_id": "proj-1",
            "cx_agent_id": "agent-1",
            "max_system_chars": 3000,
        },
        provider_settings={},
    )

    prompts_seen: list[str] = []

    async def fake_detect(text: str) -> str:
        prompts_seen.append(text)
        if len(prompts_seen) == 1:
            return ""
        return "我在呢"

    monkeypatch.setattr(provider.cx_client, "detect_intent_text", fake_detect)

    async def _run() -> str:
        resp = await provider.text_chat(
            contexts=[
                {"role": "system", "content": "人设" * 2000},
                {"role": "user", "content": "你好在吗"},
            ]
        )
        await provider.terminate()
        return resp.completion_text

    reply = asyncio.run(_run())
    assert reply == "我在呢"
    assert len(prompts_seen) == 2
    assert len(prompts_seen[1]) < len(prompts_seen[0])


def test_chat_provider_aux_llm_search_distillation_and_builtin_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dialogflow_cx_provider

    key_file = tmp_path / "gcp-cx-key.json"
    key_file.write_text("{}", encoding="utf-8")

    dialogflow_cx_provider.set_plugin_config(
        {
            "web_search_mode": "aux_llm",
            "aux_api_base": "https://api.example.com/v1",
            "aux_api_key": "free-key",
            "aux_model": "free-small-model",
            "search_read_full_article": True,
        }
    )

    provider = dialogflow_cx_provider.DialogflowCXChatProvider(
        provider_config={
            "id": "cx-search-test",
            "type": dialogflow_cx_provider.CHAT_PROVIDER_TYPE,
            "cx_key_file": str(key_file),
            "cx_project_id": "proj-1",
            "cx_agent_id": "agent-1",
        },
        provider_settings={},
    )

    prompts_seen: list[str] = []
    fetched_urls: list[str] = []

    async def fake_detect(text: str) -> str:
        prompts_seen.append(text)
        if len(prompts_seen) == 1:
            return "[SEARCH: AstrBot 是什么]"
        return "我查了一下，AstrBot 是一个多平台开源聊天机器人框架！"

    async def fake_search(query: str, **kwargs: Any) -> list[dict[str, str]]:
        assert query == "AstrBot 是什么"
        return [
            {
                "title": "AstrBot 官方文档",
                "body": "开源多平台 LLM 聊天机器人框架",
                "href": "https://astrbot.app/docs/intro",
            },
            {
                "title": "AstrBot 插件生态",
                "body": "支持语音、表情包、多平台适配器",
                "href": "https://example.com/second",
            },
            {
                "title": "AstrBot 部署教程",
                "body": "一键启动 WebUI 面板",
                "href": "https://example.com/third",
            },
            {
                "title": "第四篇备用",
                "body": "超出 3 篇上限不应被写入摘要",
                "href": "https://example.com/fourth",
            },
        ]

    async def fake_fetch_article(url: str, **kwargs: Any) -> str:
        fetched_urls.append(url)
        return f"正文内容来自 {url}：AstrBot 是一个支持 QQ、微信、Telegram 等多平台的开源 LLM 机器人框架。"

    async def fake_aux_summary(**kwargs: Any) -> str:
        assert kwargs["model"] == "free-small-model"
        assert "正文精读 3" in kwargs["raw_material"]
        assert "第四篇备用" not in kwargs["raw_material"] or "example.com/fourth" not in kwargs["raw_material"]
        return "精炼摘要：AstrBot 是开源多平台聊天机器人框架，支持插件生态。"

    monkeypatch.setattr(provider.cx_client, "detect_intent_text", fake_detect)
    monkeypatch.setattr(dialogflow_cx_provider, "run_web_search", fake_search)
    monkeypatch.setattr(dialogflow_cx_provider, "fetch_article_text", fake_fetch_article)
    monkeypatch.setattr(dialogflow_cx_provider, "summarize_with_aux_llm", fake_aux_summary)

    try:
        async def _run() -> str:
            resp = await provider.text_chat(prompt="AstrBot 是干嘛的？")
            await provider.terminate()
            return resp.completion_text

        reply = asyncio.run(_run())
    finally:
        dialogflow_cx_provider.set_plugin_config(None)

    assert "聊天机器人框架" in reply
    assert "[SEARCH:" not in reply
    assert len(prompts_seen) == 2
    assert "https://astrbot.app/docs/intro" in fetched_urls
    assert "https://example.com/second" in fetched_urls
    assert "https://example.com/third" in fetched_urls
    assert "辅助模型整理的联网摘要" in prompts_seen[1]
    assert "精炼摘要：AstrBot" in prompts_seen[1]


def test_public_url_guard_and_ad_filtering_html_extractor() -> None:
    import dialogflow_cx_provider

    assert dialogflow_cx_provider._is_safe_public_url("https://example.com/post/1") is True
    assert dialogflow_cx_provider._is_safe_public_url("http://127.0.0.1:6185/") is False
    assert dialogflow_cx_provider._is_safe_public_url("http://192.168.1.10/admin") is False
    assert dialogflow_cx_provider._is_safe_public_url("http://localhost:7890/") is False
    assert dialogflow_cx_provider._is_safe_public_url("file:///C:/Windows/win.ini") is False
    assert dialogflow_cx_provider._is_safe_public_url("https://www.bilibili.com/video/BV1xx") is False

    html = (
        "<html><head><style>.a{color:red}</style><script>alert(1)</script></head>"
        "<body><nav>顶部导航</nav><div class='ad-banner'>限时促销广告</div>"
        "<article><h1>核心标题</h1>"
        "<p>这里是足够长的核心正文段落内容，用来验证提取器优先保留主文章主体而不是页边推广信息。"
        "继续补充第二句正文确保长度超过一百二十字阈值，方便测试主内容优先逻辑。</p>"
        "<div class='recommend-list'>猜你喜欢推广</div></article>"
        "<div id='comments'>网友热评区</div><footer>版权声明</footer></body></html>"
    )
    cleaned = dialogflow_cx_provider._extract_html_text(html)
    assert "核心标题" in cleaned
    assert "核心正文段落内容" in cleaned
    assert "alert(1)" not in cleaned
    assert "顶部导航" not in cleaned
    assert "限时促销广告" not in cleaned
    assert "猜你喜欢推广" not in cleaned
    assert "网友热评区" not in cleaned
    assert "版权声明" not in cleaned


def test_read_empty_guard_retries_and_never_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dialogflow_cx_provider

    key_file = tmp_path / "gcp-cx-key.json"
    key_file.write_text("{}", encoding="utf-8")
    provider = dialogflow_cx_provider.DialogflowCXChatProvider(
        provider_config={
            "id": "cx-read-guard",
            "type": dialogflow_cx_provider.CHAT_PROVIDER_TYPE,
            "cx_key_file": str(key_file),
            "cx_project_id": "proj-1",
            "cx_agent_id": "agent-1",
            "web_search_mode": "builtin",
        },
        provider_settings={},
    )

    calls = 0

    async def fake_detect(text: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "[READ: https://example.com/news]"
        if calls == 2:
            return "[READ: https://example.com/news]"
        return "网页暂时打不开，你可以发截图给我看看。"

    async def fake_fetch(url: str, **kwargs: Any) -> str:
        return ""

    monkeypatch.setattr(provider.cx_client, "detect_intent_text", fake_detect)
    monkeypatch.setattr(dialogflow_cx_provider, "fetch_article_text", fake_fetch)

    async def _run() -> str:
        resp = await provider.text_chat(prompt="帮我看 https://example.com/news")
        await provider.terminate()
        return resp.completion_text

    reply = asyncio.run(_run())
    assert reply == "网页暂时打不开，你可以发截图给我看看。"
    assert calls == 3


def test_structured_json_task_skips_search_and_strips_conflicting_persona_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dialogflow_cx_provider

    key_file = tmp_path / "gcp-cx-key.json"
    key_file.write_text("{}", encoding="utf-8")
    provider = dialogflow_cx_provider.DialogflowCXChatProvider(
        provider_config={
            "id": "cx-json-retry",
            "type": dialogflow_cx_provider.CHAT_PROVIDER_TYPE,
            "cx_key_file": str(key_file),
            "cx_project_id": "proj-1",
            "cx_agent_id": "agent-1",
            "web_search_mode": "builtin",
        },
        provider_settings={},
    )

    prompts_seen: list[str] = []

    async def fake_detect(text: str) -> str:
        prompts_seen.append(text)
        if len(prompts_seen) == 1:
            return ""
        return '{"score": 8.0, "review": "不错"}'

    monkeypatch.setattr(provider.cx_client, "detect_intent_text", fake_detect)

    async def _run() -> str:
        resp = await provider.text_chat(
            prompt="看完视频了。只输出一个完整JSON对象，不要解释。",
            system_prompt="你是一个爱卖萌的聊天角色，说话要口语化。",
        )
        await provider.terminate()
        return resp.completion_text

    reply = asyncio.run(_run())
    assert reply == '{"score": 8.0, "review": "不错"}'
    assert len(prompts_seen) == 2
    assert "[SEARCH:" not in prompts_seen[0]
    assert "结构化数据任务" in prompts_seen[0]
    assert "爱卖萌的聊天角色" in prompts_seen[0]
    assert "爱卖萌的聊天角色" not in prompts_seen[1]
    assert "结构化数据任务" in prompts_seen[1]


def test_tool_bridge_emits_standard_astrbot_tool_call_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from astrbot.core.agent.tool import FunctionTool, ToolSet

    import dialogflow_cx_provider

    key_file = tmp_path / "gcp-cx-key.json"
    key_file.write_text("{}", encoding="utf-8")
    provider = dialogflow_cx_provider.DialogflowCXChatProvider(
        provider_config={
            "id": "cx-tool-bridge",
            "type": dialogflow_cx_provider.CHAT_PROVIDER_TYPE,
            "cx_key_file": str(key_file),
            "cx_project_id": "proj-1",
            "cx_agent_id": "agent-1",
            "enable_tool_bridge": True,
            "tool_bridge_allowlist": "send_meme,search_memes",
        },
        provider_settings={},
    )

    tools = ToolSet(
        tools=[
            FunctionTool(
                name="send_meme",
                description="向当前聊天发送一张表情包",
                parameters={
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                    "required": ["target"],
                },
            ),
            FunctionTool(
                name="blocked_tool",
                description="不应被白名单暴露",
                parameters={"type": "object", "properties": {}},
            ),
        ]
    )

    captured_prompts: list[str] = []

    async def fake_detect(text: str) -> str:
        captured_prompts.append(text)
        return '好呀！[TOOL_CALL: {"name":"send_meme","args":{"target":"开心"}}]'

    monkeypatch.setattr(provider.cx_client, "detect_intent_text", fake_detect)

    async def _run() -> Any:
        resp = await provider.text_chat(prompt="发个开心表情包", func_tool=tools)
        await provider.terminate()
        return resp

    resp = asyncio.run(_run())
    assert "send_meme" in captured_prompts[0]
    assert "blocked_tool" not in captured_prompts[0]
    assert resp.role == "tool"
    assert resp.tools_call_name == ["send_meme"]
    assert resp.tools_call_args == [{"target": "开心"}]
    assert len(resp.tools_call_ids) == 1
    assert resp.completion_text == "好呀！"
    assert resp.finish_reason == "tool_calls"


def test_vlm_vision_mode_handles_animated_gif_and_reuses_aux_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image

    import dialogflow_cx_provider

    gif_path = tmp_path / "cat_wave.gif"
    f1 = Image.new("RGB", (64, 64), (255, 0, 0))
    f2 = Image.new("RGB", (64, 64), (0, 255, 0))
    f3 = Image.new("RGB", (64, 64), (0, 0, 255))
    f1.save(gif_path, save_all=True, append_images=[f2, f3], duration=100, loop=0)

    data_url, is_animated = dialogflow_cx_provider._prepare_image_for_vlm(gif_path.read_bytes())
    assert is_animated is True
    assert data_url.startswith("data:image/jpeg;base64,")

    key_file = tmp_path / "gcp-cx-key.json"
    key_file.write_text("{}", encoding="utf-8")
    dialogflow_cx_provider.set_plugin_config(
        {
            "vision_mode": "vlm",
            "vision_reuse_aux_llm": True,
            "aux_api_base": "http://127.0.0.1:11434/v1",
            "aux_api_key": "",
            "aux_model": "qwen2.5vl:3b",
        }
    )

    provider = dialogflow_cx_provider.DialogflowCXChatProvider(
        provider_config={
            "id": "cx-vlm-test",
            "type": dialogflow_cx_provider.CHAT_PROVIDER_TYPE,
            "cx_key_file": str(key_file),
            "cx_project_id": "proj-1",
            "cx_agent_id": "agent-1",
        },
        provider_settings={},
    )

    captured: list[str] = []

    async def fake_vlm(raw_bytes: bytes, **kwargs: Any) -> str:
        assert kwargs["model"] == "qwen2.5vl:3b"
        assert kwargs["api_base"] == "http://127.0.0.1:11434/v1"
        return "[动图] 一只小猫开心地挥爪子打招呼"

    async def fake_detect(text: str) -> str:
        captured.append(text)
        return "哇这只挥爪小猫好可爱！"

    monkeypatch.setattr(dialogflow_cx_provider, "describe_image_with_vlm", fake_vlm)
    monkeypatch.setattr(provider.cx_client, "detect_intent_text", fake_detect)

    try:
        async def _run() -> str:
            resp = await provider.text_chat(prompt="你看这个动图", image_urls=[str(gif_path)])
            await provider.terminate()
            return resp.completion_text

        reply = asyncio.run(_run())
    finally:
        dialogflow_cx_provider.set_plugin_config(None)

    assert "挥爪小猫" in reply
    assert "视觉理解" in captured[0]
    assert "挥爪子打招呼" in captured[0]
