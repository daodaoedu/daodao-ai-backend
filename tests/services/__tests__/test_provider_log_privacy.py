"""
Regression tests for daodao-ai-backend#346：LLM backend 失敗時，log 只能有例外類型與狀態碼，
不能有 SDK 錯誤訊息（可能帶 API key 片段）。
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.llm.anthropic_backend import AnthropicBackend
from src.services.llm.gemini_backend import GeminiBackend
from src.services.llm.groq_backend import GroqBackend
from src.services.llm.openai_backend import OpenAIBackend
from src.services.llm.openai_chat_backend import OpenAIChatBackend

SECRET = "Incorrect API key provided: sk-LEAK-346-abcdef"


class FakeAuthError(Exception):
    status_code = 401


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _backend(kind: str):
    cfg = {"api_key": "k", "model": "m", "url": "https://example.invalid/v1"}
    if kind == "anthropic":
        with patch("src.services.llm.anthropic_backend.AsyncAnthropic"):
            b = AnthropicBackend(cfg)
        b._client.messages.create = AsyncMock(side_effect=FakeAuthError(SECRET))
        return b, "src.services.llm.anthropic_backend"
    if kind == "openai":
        with patch("src.services.llm.openai_backend.AsyncOpenAI"):
            b = OpenAIBackend(cfg)
        b._client.responses.create = AsyncMock(side_effect=FakeAuthError(SECRET))
        return b, "src.services.llm.openai_backend"
    if kind == "gemini":
        with patch("src.services.llm.gemini_backend.genai"):
            b = GeminiBackend(cfg)
        b._client = MagicMock()
        b._client.aio.models.generate_content = AsyncMock(
            side_effect=FakeAuthError(SECRET)
        )
        return b, "src.services.llm.gemini_backend"
    if kind == "groq":
        with patch("src.services.llm.groq_backend.AsyncOpenAI"):
            b = GroqBackend(cfg)
        b._client.chat.completions.create = AsyncMock(side_effect=FakeAuthError(SECRET))
        return b, "src.services.llm.groq_backend"
    with patch("src.services.llm.openai_chat_backend.AsyncOpenAI"):
        b = OpenAIChatBackend({**cfg, "backend_name": "cloudflare"})
    b._client.chat.completions.create = AsyncMock(side_effect=FakeAuthError(SECRET))
    return b, "src.services.llm.openai_chat_backend"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["anthropic", "openai", "gemini", "groq", "openai_chat"]
)
async def test_generate_failure_log_has_no_sdk_message(kind):
    backend, module_name = _backend(kind)
    module = __import__(module_name, fromlist=["logger"])
    capture = _Capture()
    module.logger.addHandler(capture)
    try:
        with pytest.raises(FakeAuthError):
            await backend.generate("hello")
    finally:
        module.logger.removeHandler(capture)
    joined = "\n".join(capture.messages)
    assert "sk-LEAK-346" not in joined
    assert "FakeAuthError" in joined
    assert "401" in joined


@pytest.mark.asyncio
async def test_insight_scheduler_failure_log_has_no_sdk_message():
    """backend 重新拋出的例外到排程層也不能把 SDK 訊息寫進 log"""
    from src.services.insight import insight_scheduler

    settings = MagicMock()
    settings.insight.schedule_cron = "0 1 * * *"
    settings.insight.llm_backend = "anthropic"
    settings.llm_backend = {"anthropic": MagicMock(url="", model="m", api_key="k")}
    # cache 為 MagicMock：try_acquire_lock 回傳 truthy，視為取得執行鎖
    scheduler = insight_scheduler.InsightScheduler(settings, MagicMock(), MagicMock())
    session = MagicMock()
    scheduler._database.get_session.return_value.__enter__ = MagicMock(
        return_value=session
    )
    scheduler._database.get_session.return_value.__exit__ = MagicMock(
        return_value=False
    )
    practice = MagicMock(id=1)

    async def _fail(*args, **kwargs):
        raise FakeAuthError(SECRET)

    capture = _Capture()
    insight_scheduler.logger.addHandler(capture)
    try:
        with (
            patch.object(
                insight_scheduler.insight_service,
                "get_pending_practices",
                return_value=[practice],
            ),
            patch.object(
                insight_scheduler.insight_service,
                "generate_for_practice",
                side_effect=_fail,
            ),
            patch.object(insight_scheduler, "LLMClient"),
            patch.object(insight_scheduler, "LoggingLLMClient"),
        ):
            await scheduler._run_job()
    finally:
        insight_scheduler.logger.removeHandler(capture)
    joined = "\n".join(capture.messages)
    assert "sk-LEAK-346" not in joined
    assert "FakeAuthError" in joined
