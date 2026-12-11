"""
Regression tests for daodao-ai-backend#121：系統指示與使用者內容要分開送給 LLM。

斷言的是「真的交給供應商 SDK／HTTP 的 payload」：
  - system 指示只出現在供應商的 system 欄位／role，裡面沒有使用者輸入
  - 使用者輸入只出現在 user 訊息
  - 沒給 system 的舊呼叫（純字串）維持原本的 payload 形狀
  - 不支援 system 指示的模型（Gemini API 上的 Gemma）走合併 fallback
  - 帶使用者內容的呼叫端（playground chat、process_feedback）走新介面
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.routers.admin import playground
from src.schemas.admin.playground import PlaygroundChatRequest
from src.services import process_feedback as feedback_module
from src.services.llm.client import LLMClient
from src.services.llm.guardrail import GuardrailLayer
from src.services.llm.logging_client import LoggingLLMClient

SYSTEM = "你是學習教練。只根據資料回覆。"
USER_INPUT = "USER_SENTINEL_121 今天讀完第一章"
SUFFIX = GuardrailLayer.GUARDRAIL_SUFFIX


def _client(backend: str, model: str | None = None) -> LLMClient:
    client = LLMClient.with_credentials(
        SimpleNamespace(llm_backend={}), backend, "test-key"
    )
    if model is not None:
        client._backend.config["model"] = model
    return client


def _chat_completion_response():
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="好"), finish_reason="stop")
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2),
    )


def _fake_sdk(backend: str) -> MagicMock:
    sdk = MagicMock()
    if backend in ("groq", "cerebras", "openrouter", "nvidia"):
        sdk.chat.completions.create = AsyncMock(
            return_value=_chat_completion_response()
        )
    elif backend == "openai":
        sdk.responses.create = AsyncMock(
            return_value=SimpleNamespace(
                output_text="好",
                usage=SimpleNamespace(
                    input_tokens=10, output_tokens=2, input_tokens_details=None
                ),
                status="completed",
            )
        )
    elif backend == "anthropic":
        sdk.messages.create = AsyncMock(
            return_value=SimpleNamespace(
                content=[SimpleNamespace(text="好")],
                usage=SimpleNamespace(input_tokens=10, output_tokens=2),
                stop_reason="end_turn",
            )
        )
    elif backend == "gemini":
        sdk.aio.models.generate_content = AsyncMock(
            return_value=SimpleNamespace(
                text="好",
                usage_metadata=SimpleNamespace(
                    prompt_token_count=10, candidates_token_count=2
                ),
                candidates=[],
            )
        )
    return sdk


def _sent_payload(backend: str, sdk: MagicMock) -> tuple[str | None, str]:
    """從 SDK 呼叫取出 (system 指示, user 內容)；system 不存在時回 None"""
    if backend in ("groq", "cerebras", "openrouter", "nvidia"):
        messages = sdk.chat.completions.create.await_args.kwargs["messages"]
        systems = [m["content"] for m in messages if m["role"] == "system"]
        users = [m["content"] for m in messages if m["role"] == "user"]
        assert len(users) == 1
        assert len(systems) <= 1
        assert {m["role"] for m in messages} <= {"system", "user"}
        return (systems[0] if systems else None), users[0]
    if backend == "openai":
        kwargs = sdk.responses.create.await_args.kwargs
        return kwargs.get("instructions"), kwargs["input"]
    if backend == "anthropic":
        kwargs = sdk.messages.create.await_args.kwargs
        assert [m["role"] for m in kwargs["messages"]] == ["user"]
        return kwargs.get("system"), kwargs["messages"][0]["content"]
    if backend == "gemini":
        kwargs = sdk.aio.models.generate_content.await_args.kwargs
        config = kwargs["config"]
        system = getattr(config, "system_instruction", None) if config else None
        return system, kwargs["contents"]
    raise AssertionError(backend)


SDK_BACKENDS = ["openai", "anthropic", "gemini", "groq", "cerebras", "openrouter"]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", SDK_BACKENDS)
async def test_system_and_user_are_sent_in_separate_roles(backend):
    client = _client(backend)
    sdk = _fake_sdk(backend)
    client._backend._client = sdk

    output, _cost, _usage, _name = await client.generate(USER_INPUT, system=SYSTEM)

    assert output == "好"
    system, user = _sent_payload(backend, sdk)
    assert system == SYSTEM + SUFFIX
    assert "USER_SENTINEL_121" not in system
    assert user == USER_INPUT
    assert SYSTEM not in user
    assert SUFFIX not in user


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", SDK_BACKENDS)
async def test_plain_string_call_keeps_legacy_single_user_message(backend):
    """沒給 system 的舊呼叫：不送 system，guardrail 規則照舊接在 prompt 後"""
    client = _client(backend)
    sdk = _fake_sdk(backend)
    client._backend._client = sdk

    await client.generate(USER_INPUT)

    system, user = _sent_payload(backend, sdk)
    assert system is None
    assert user == USER_INPUT + SUFFIX


@pytest.mark.asyncio
async def test_ollama_sends_system_field_separately():
    client = _client("ollama")
    response = MagicMock()
    response.json.return_value = {"response": "好", "done_reason": "stop"}
    with patch.object(
        httpx.AsyncClient, "post", AsyncMock(return_value=response)
    ) as post:
        await client.generate(USER_INPUT, system=SYSTEM)

    payload = post.await_args.kwargs["json"]
    assert payload["system"] == SYSTEM + SUFFIX
    assert payload["prompt"] == USER_INPUT
    assert "USER_SENTINEL_121" not in json.dumps(payload["system"])


@pytest.mark.asyncio
async def test_gemma_on_gemini_falls_back_to_single_user_message():
    """Gemma 不接受 system_instruction：合成單一 user 訊息，指示在前、使用者內容在分隔線後"""
    client = _client("gemini", model="gemma-3-27b-it")
    sdk = _fake_sdk("gemini")
    client._backend._client = sdk

    await client.generate(USER_INPUT, system=SYSTEM)

    system, user = _sent_payload("gemini", sdk)
    assert system is None
    assert user.startswith(SYSTEM)
    assert user.endswith("---\n" + USER_INPUT)


@pytest.mark.asyncio
async def test_logging_client_forwards_system_and_counts_both_parts():
    client = _client("groq")
    sdk = _fake_sdk("groq")
    client._backend._client = sdk

    def _no_db():
        raise RuntimeError("no db in unit test")

    logging_client = LoggingLLMClient(client, db_session_factory=_no_db)
    with patch.object(logging_client, "_write_log") as write_log:
        await logging_client.generate(USER_INPUT, system=SYSTEM)

    system, user = _sent_payload("groq", sdk)
    assert system == SYSTEM + SUFFIX
    assert user == USER_INPUT
    assert write_log.call_args.kwargs["prompt_chars"] >= len(SYSTEM) + len(USER_INPUT)


# ── 呼叫端 ───────────────────────────────────────────────────


def test_playground_chat_keeps_db_system_prompt_and_message_apart():
    model = SimpleNamespace(provider="groq", model_name="m")
    system_prompt = SimpleNamespace(content="DB 管理的系統指示")
    db = MagicMock()
    db.query.return_value.filter.return_value.first.side_effect = [
        model,
        system_prompt,
    ]

    prompt, provider, _model, _uid = playground._prepare_chat(
        PlaygroundChatRequest(model_id=1, system_prompt_id=3, message=USER_INPUT),
        SimpleNamespace(id=1),
        db,
    )

    assert provider == "groq"
    assert prompt.system == "DB 管理的系統指示"
    assert prompt.user == USER_INPUT


@pytest.mark.asyncio
async def test_process_feedback_sends_review_content_only_as_user_message():
    llm = MagicMock()
    llm.generate = AsyncMock(return_value=("回饋", 0.0, {}, "fake"))
    long_context = USER_INPUT + "。" * 400

    await feedback_module.pre_process_feedback(llm, long_context, wordNum=300)
    summary_call = llm.generate.await_args
    assert "USER_SENTINEL_121" not in summary_call.kwargs["system"]
    assert "300" in summary_call.kwargs["system"]
    assert "USER_SENTINEL_121" in summary_call.args[0]

    req = SimpleNamespace(reviewId=1, style=None, thinkingMethod=None)
    await feedback_module.process_feedback(
        req, llm, USER_INPUT, "t-121", MagicMock(), MagicMock()
    )
    feedback_call = llm.generate.await_args
    assert "USER_SENTINEL_121" not in feedback_call.kwargs["system"]
    assert feedback_call.args[0] == USER_INPUT
