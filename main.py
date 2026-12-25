"""AstrBot plugin entry point for Dialogflow CX (Conversational Agents) providers."""

from __future__ import annotations

from astrbot.api import AstrBotConfig, logger
from astrbot.api.star import Context, Star, register

# Importing registers dialogflow_cx_chat_completion and dialogflow_cx_stt adapters.
from . import dialogflow_cx_provider as _dcp


@register(
    "astrbot_plugin_dialogflow_cx",
    "xiaowiwk",
    "轻量化 Google Cloud Conversational Agents（Dialogflow CX Playbooks）AstrBot 原生模型提供商插件",
    "0.3.0",
)
class DialogflowCXProviderPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config
        _dcp.set_plugin_config(config)
        logger.info(
            "[dialogflow_cx] 提供商适配器已加载（chat: %s, stt: %s）。",
            _dcp.CHAT_PROVIDER_TYPE,
            _dcp.STT_PROVIDER_TYPE,
        )

    async def terminate(self) -> None:
        _dcp.set_plugin_config(None)
