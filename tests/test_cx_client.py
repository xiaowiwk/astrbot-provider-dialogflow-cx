from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any

import pytest

import cx_client
from cx_client import (
    CXConfig,
    DialogflowCXClient,
    build_cx_endpoint,
    extract_response_text,
    format_chat_prompt,
    parse_inline_service_account_json,
    resolve_key_path,
)


def test_build_cx_endpoint_global_and_regional() -> None:
    global_url = build_cx_endpoint("proj-1", "global", "agent-1", "sess-1")
    assert global_url == (
        "https://dialogflow.googleapis.com/v3/projects/proj-1"
        "/locations/global/agents/agent-1/sessions/sess-1:detectIntent"
    )
    regional_url = build_cx_endpoint("proj-1", "us-central1", "agent-1", "sess-2")
    assert regional_url.startswith("https://us-central1-dialogflow.googleapis.com/v3/")


def test_extract_response_text_skips_empty_and_non_text() -> None:
    payload = {
        "queryResult": {
            "responseMessages": [
                {"payload": {"ignored": True}},
                {"text": {"text": ["  第一句  ", "", "第二句"]}},
                {"text": {"text": ["第三句"]}},
            ]
        }
    }
    assert extract_response_text(payload) == "第一句\n第二句\n第三句"


def test_format_chat_prompt_truncates_history() -> None:
    prompt = format_chat_prompt(
        system_prompt="你是测试助手",
        history_lines=[f"用户：{'a' * 120}" for _ in range(5)],
        current_input="用户：你好",
        max_history_chars=220,
        reply_hint="直接回复：",
    )
    assert "【角色人设与系统规则】\n你是测试助手" in prompt
    assert "【最近对话上下文】" in prompt
    assert "【当前发言】\n用户：你好\n\n直接回复：" in prompt
    history_block = prompt.split("【最近对话上下文】\n", 1)[1].split("\n\n【当前发言】", 1)[0]
    assert len(history_block) <= 220


def test_resolve_key_path_and_inline_json() -> None:
    assert parse_inline_service_account_json("gcp-cx-key.json") is None
    parsed = parse_inline_service_account_json(
        json.dumps({"client_email": "bot@demo.iam.gserviceaccount.com", "private_key": "dummy"})
    )
    assert parsed is not None
    assert parsed["client_email"] == "bot@demo.iam.gserviceaccount.com"

    cfg = CXConfig(
        key_file=None,
        project_id="demo-proj",
        agent_id="demo-agent",
        service_account_info=parsed,
    )
    cfg.validate()


def test_resolve_key_path_searches_multiple_dirs(tmp_path: Path) -> None:
    dir_a = tmp_path / "plugin"
    dir_b = tmp_path / "astrbot_data"
    dir_a.mkdir()
    dir_b.mkdir()
    key_in_b = dir_b / "gcp-cx-key.json"
    key_in_b.write_text("{}", encoding="utf-8")

    found = resolve_key_path("gcp-cx-key.json", [dir_a, dir_b])
    assert found == key_in_b.resolve()


def test_proxy_is_scoped_without_mutating_process_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    key = tmp_path / "dummy.json"
    key.write_text("{}", encoding="utf-8")

    client = DialogflowCXClient(
        CXConfig(
            key_file=key,
            project_id="proj-1",
            agent_id="agent-1",
            proxy="http://127.0.0.1:7890",
        )
    )
    try:
        assert client._auth_session.proxies == {
            "http": "http://127.0.0.1:7890",
            "https": "http://127.0.0.1:7890",
        }
        assert "HTTP_PROXY" not in os.environ
        assert "HTTPS_PROXY" not in os.environ
    finally:
        client.close()


def test_detect_intent_text_and_audio_use_stateless_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = tmp_path / "dummy.json"
    key.write_text("{}", encoding="utf-8")
    calls: list[dict[str, Any]] = []

    class FakeResp:
        status_code = 200

        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._data

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> FakeResp:
            calls.append({"url": url, "headers": headers, "json": json, "kwargs": self.kwargs})
            if "audio" in json["queryInput"]:
                return FakeResp({"queryResult": {"transcript": "你好世界"}})
            return FakeResp({"queryResult": {"responseMessages": [{"text": {"text": ["收到啦"]}}]}})

    monkeypatch.setattr(cx_client.httpx, "AsyncClient", FakeAsyncClient)

    client = DialogflowCXClient(
        CXConfig(
            key_file=key,
            project_id="proj-x",
            agent_id="agent-y",
            proxy="http://127.0.0.1:7890",
        )
    )
    monkeypatch.setattr(client, "get_access_token", lambda force_refresh=False: "fake-token")

    async def _run() -> tuple[str, str]:
        reply = await client.detect_intent_text("测试一下")
        transcript = await client.detect_intent_audio(b"\x00\x01\x02\x03", sample_rate_hertz=16000)
        return reply, transcript

    try:
        reply, transcript = asyncio.run(_run())
    finally:
        client.close()

    assert reply == "收到啦"
    assert transcript == "你好世界"
    assert len(calls) == 2
    assert calls[0]["url"] != calls[1]["url"]
    assert calls[0]["kwargs"]["proxy"] == "http://127.0.0.1:7890"
    assert calls[0]["headers"]["Authorization"] == "Bearer fake-token"
    assert calls[0]["headers"]["x-goog-user-project"] == "proj-x"
    assert calls[1]["json"]["queryInput"]["audio"]["audio"] == base64.b64encode(
        b"\x00\x01\x02\x03"
    ).decode("ascii")


def test_get_access_token_rebuilds_session_and_retries_after_ssl_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from google.auth.exceptions import TransportError

    key = tmp_path / "dummy.json"
    key.write_text("{}", encoding="utf-8")

    client = DialogflowCXClient(
        CXConfig(
            key_file=key,
            project_id="proj-1",
            agent_id="agent-1",
            proxy="http://127.0.0.1:7890",
            max_retries=3,
            proxy_auto_fallback=False,
        )
    )

    sessions_seen: list[int] = []

    class FakeCreds:
        def __init__(self) -> None:
            self.valid = False
            self.token = None

        def refresh(self, req: Any) -> None:
            sessions_seen.append(id(req.session))
            if len(sessions_seen) == 1:
                raise TransportError("SSLEOFError: UNEXPECTED_EOF_WHILE_READING")
            self.valid = True
            self.token = "fresh-token"

    client._credentials = FakeCreds()  # type: ignore[assignment]
    monkeypatch.setattr(cx_client.time, "sleep", lambda _: None)
    try:
        tok = client.get_access_token()
    finally:
        client.close()

    assert tok == "fresh-token"
    assert len(sessions_seen) == 2
    assert sessions_seen[0] != sessions_seen[1]


def test_detect_intent_retries_on_transient_transport_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = tmp_path / "dummy.json"
    key.write_text("{}", encoding="utf-8")
    attempts = 0

    class FakeResp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"queryResult": {"responseMessages": [{"text": {"text": ["重试成功"]}}]}}

    class FlakyClient:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        async def __aenter__(self) -> "FlakyClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, *args: Any, **kwargs: Any) -> FakeResp:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise cx_client.httpx.ConnectError("transient ssl reset")
            return FakeResp()

    monkeypatch.setattr(cx_client.httpx, "AsyncClient", FlakyClient)

    async def fast_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(cx_client.asyncio, "sleep", fast_sleep)

    client = DialogflowCXClient(
        CXConfig(key_file=key, project_id="p", agent_id="a", proxy_auto_fallback=False)
    )
    monkeypatch.setattr(client, "get_access_token", lambda force_refresh=False: "tok")
    try:
        reply = asyncio.run(client.detect_intent_text("hello"))
    finally:
        client.close()

    assert reply == "重试成功"
    assert attempts == 2


def test_format_chat_prompt_preserves_tail_plugin_instructions() -> None:
    persona = "人设开头：" + ("性格温柔爱撒娇。" * 200)
    tail_block = "<!-- meme_manager_prompt:start -->\n[可用分类]\nheart - 比心贴贴\n发送格式：&&heart&&\n<!-- meme_manager_prompt:end -->"
    prompt = format_chat_prompt(
        system_prompt=f"{persona}\n\n{tail_block}",
        current_input="发张比心的图",
        max_system_chars=1200,
    )
    assert "人设开头：" in prompt
    assert "<!-- meme_manager_prompt:start -->" in prompt
    assert "&&heart&&" in prompt
