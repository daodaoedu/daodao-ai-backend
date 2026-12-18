"""
Regression：dev 的 ai_service_configs（service='insight'）指向 groq/llama-3.3-70b-versatile，
groq 已於 2026-08-16 下架此模型，每次呼叫回 404 model_not_found；
排程對每個 practice 都用同一個壞掉的模型重試，每天 57～76 筆全數失敗，從未改用可用的 backend。

期望：DB 設定的模型「已知下架」或「呼叫回 404 / model_not_found」時，
本次排程改用 settings.insight.llm_backend（fallback），待處理的 practice 仍能產生洞察；
限流（429）等暫時性錯誤不切換，避免把 DB 設定的模型永久繞過。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.config import _LLM_BACKEND_DEFAULTS
from src.services.insight.insight_scheduler import InsightScheduler

_MODULE = "src.services.insight.insight_scheduler"


class _ProviderError(Exception):
    """模擬 openai SDK 的 APIStatusError：帶 status_code 與 code"""

    def __init__(self, status_code: int, code: str | None = None):
        super().__init__(f"Error code: {status_code}")
        self.status_code = status_code
        self.code = code


def _make_scheduler(provider: str, model_name: str):
    settings = MagicMock()
    settings.insight.schedule_cron = "0 1 * * *"
    settings.insight.llm_backend = "cloudflare"
    settings.llm_backend = {
        "cloudflare": MagicMock(model="@cf/meta/llama-4-scout-17b-16e-instruct"),
        provider: MagicMock(model="default-model"),
    }
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = MagicMock(
        id=1,
        model_id=45,
        system_prompt_id=7,
        max_tokens=2000,
        temperature=None,
        top_p=None,
        top_k=None,
    )
    db.get.return_value = MagicMock(provider=provider, model_name=model_name)
    database = MagicMock()
    database.get_session.return_value.__enter__ = MagicMock(return_value=db)
    database.get_session.return_value.__exit__ = MagicMock(return_value=False)
    return InsightScheduler(settings, database, MagicMock())


def _fake_llm_client(_settings, backend, *args, **kwargs):
    client = MagicMock()
    client.backend = backend
    client._backend.config = {}
    return client


def _fake_logging_client(llm_client, **kwargs):
    return SimpleNamespace(llm=llm_client, **kwargs)


class _Store:
    """記錄每個 practice 實際用哪個 backend 產生洞察；primary backend 依 error 拋錯"""

    def __init__(self, ids, primary_backend: str, primary_error: Exception | None):
        self.ids = ids
        self.primary_backend = primary_backend
        self.primary_error = primary_error
        self.insight_backend: dict[int, str] = {}
        self.calls: list[tuple[int, str]] = []

    def pending(self, _db):
        return [SimpleNamespace(id=i) for i in self.ids]

    async def generate(self, _db, logging_client, practice, **kwargs):
        backend = logging_client.llm.backend
        self.calls.append((practice.id, backend))
        if backend == self.primary_backend and self.primary_error is not None:
            raise self.primary_error
        self.insight_backend[practice.id] = backend
        return practice


async def _run(scheduler, store):
    with (
        patch(f"{_MODULE}.LLMClient", side_effect=_fake_llm_client),
        patch(f"{_MODULE}.LoggingLLMClient", side_effect=_fake_logging_client),
        patch(
            f"{_MODULE}.insight_service.get_pending_practices",
            side_effect=store.pending,
        ),
        patch(
            f"{_MODULE}.insight_service.generate_for_practice",
            side_effect=store.generate,
        ),
    ):
        await scheduler._generate_pending_insights()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _ProviderError(404, "model_not_found"),
        _ProviderError(400, "model_decommissioned"),
    ],
)
async def test_model_unavailable_falls_back_and_every_practice_gets_insight(error):
    scheduler = _make_scheduler("openrouter", "some-retired-model")
    store = _Store([1, 2, 3], primary_backend="openrouter", primary_error=error)

    await _run(scheduler, store)

    assert store.insight_backend == {1: "cloudflare", 2: "cloudflare", 3: "cloudflare"}
    # 壞掉的模型只試一次，之後的 practice 直接用 fallback，不再浪費一次呼叫
    assert [c for c in store.calls if c[1] == "openrouter"] == [(1, "openrouter")]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["groq", "ollama", "ollama_cloud", "cerebras"])
async def test_retired_provider_skips_primary_entirely(provider):
    scheduler = _make_scheduler(provider, "any-model")
    store = _Store([1, 2], primary_backend=provider, primary_error=_ProviderError(404))

    await _run(scheduler, store)

    assert store.insight_backend == {1: "cloudflare", 2: "cloudflare"}
    assert all(backend == "cloudflare" for _, backend in store.calls)


@pytest.mark.asyncio
async def test_fallback_keeps_db_prompt_and_generation_params():
    scheduler = _make_scheduler("groq", "llama-3.3-70b-versatile")
    store = _Store([1], primary_backend="groq", primary_error=None)
    seen_kwargs: list[dict] = []
    original = store.generate

    async def _capture(db, llm, practice, **kwargs):
        seen_kwargs.append(kwargs)
        return await original(db, llm, practice, **kwargs)

    store.generate = _capture
    await _run(scheduler, store)

    assert seen_kwargs == [{"system_prompt_id": 7, "max_tokens": 2000}]


@pytest.mark.asyncio
async def test_rate_limit_does_not_switch_backend():
    scheduler = _make_scheduler("openrouter", "openai/gpt-oss-120b")
    store = _Store(
        [1, 2], primary_backend="openrouter", primary_error=_ProviderError(429)
    )

    await _run(scheduler, store)

    assert store.insight_backend == {}
    assert store.calls == [(1, "openrouter"), (2, "openrouter")]


@pytest.mark.asyncio
async def test_no_fallback_when_fallback_is_same_backend():
    """fallback 跟 DB 設定是同一個 backend 時不重試，避免同一個壞模型再打一次"""
    scheduler = _make_scheduler("cloudflare", "default-model")
    store = _Store([1], primary_backend="cloudflare", primary_error=_ProviderError(404))

    await _run(scheduler, store)

    assert store.calls == [(1, "cloudflare")]
    assert store.insight_backend == {}


def test_platform_defaults_exclude_retired_providers():
    assert set(_LLM_BACKEND_DEFAULTS).isdisjoint(
        {"groq", "cerebras", "ollama", "ollama_cloud"}
    )
