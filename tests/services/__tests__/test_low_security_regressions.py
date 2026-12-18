"""
Regression tests for low-severity security items in daodao-ai-backend:
  - #180 rank_feed 查詢失敗時仍要關閉 psycopg2 連線
  - #112 process_feedback 要 await LLM，且不依賴只有 gemini 才有的 estimated_tokens
  - #349 .env.prod.sample 能通過 production 設定檢查（DEBUG 不可為 True）
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from dotenv import dotenv_values

from src.schemas.feedback import GenerateFeedbackRequest
from src.services import process_feedback as feedback_module
from src.services import rank_feed

REPO_ROOT = Path(__file__).resolve().parents[3]


# ── #180 ─────────────────────────────────────────────────────


class _FakeCursor:
    def __init__(self, conn, fail: bool):
        self._conn = conn
        self._fail = fail

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._conn.cursor_closed = True
        return False

    def execute(self, sql, params):
        if self._fail:
            raise RuntimeError("statement timeout")

    def fetchall(self):
        return []

    def close(self):
        self._conn.cursor_closed = True


class _FakeConnection:
    def __init__(self, fail: bool):
        self.fail = fail
        self.closed = False
        self.cursor_closed = False

    def cursor(self):
        return _FakeCursor(self, self.fail)

    def close(self):
        self.closed = True


@pytest.mark.parametrize("fail", [True, False])
def test_rank_feed_closes_connection_even_when_query_fails(fail):
    conn = _FakeConnection(fail)
    settings = SimpleNamespace(
        postgresql=SimpleNamespace(
            db_user="u", db_password="p", db_host="h", db_port=5432, db_name="d"
        )
    )
    with (
        patch.object(rank_feed.psycopg2, "connect", return_value=conn),
        patch.object(rank_feed, "get_settings", return_value=settings),
    ):
        if fail:
            with pytest.raises(RuntimeError):
                rank_feed.get_feed(after_id=None, page_size=5, types=["practice"])
        else:
            assert (
                rank_feed.get_feed(after_id=None, page_size=5, types=["practice"]) == []
            )
    assert conn.closed is True
    assert conn.cursor_closed is True


# ── #112 ─────────────────────────────────────────────────────


class _FakeLLM:
    def __init__(self, usage):
        self.usage = usage
        self.prompts: list[str] = []

    async def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return "很棒的回顧", 0.0, self.usage, "cloudflare"


class _FakeCache:
    def __init__(self):
        self.writes: dict[str, list[dict]] = {}

    def write_dict(self, key, value):
        self.writes.setdefault(key, []).append(value)


class _FakeDB:
    def __init__(self):
        self.added = []
        self.committed = False
        self.rolled_back = False

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _run(usage, context="今天回顧了一週的練習"):
    llm, cache, db = _FakeLLM(usage), _FakeCache(), _FakeDB()
    req = GenerateFeedbackRequest(reviewId=1, style="warm", thinkingMethod="5w1h")
    asyncio.run(feedback_module.process_feedback(req, llm, context, "t-1", cache, db))
    return llm, cache, db


def test_feedback_completes_with_backend_without_estimated_tokens():
    llm, cache, db = _run({"input_tokens": 40, "output_tokens": 60})
    final = cache.writes["feedback:t-1"][-1]
    assert final["status"] == "done"
    assert final["content"] == "很棒的回顧"
    assert final["tokenUsage"] == 100
    assert db.committed is True
    assert db.added[0].thinking_method == "5w1h"


def test_long_context_is_summarised_with_awaited_call():
    llm, cache, _ = _run({"estimated_tokens": 12}, context="練習" * 200)
    assert len(llm.prompts) == 2
    # 第二次呼叫的輸入是摘要結果（字串），不是 coroutine 物件
    assert llm.prompts[1] == "很棒的回顧"
    assert cache.writes["feedback:t-1"][-1]["status"] == "done"


def test_feedback_error_status_does_not_expose_exception_text():
    class _Boom(_FakeLLM):
        async def generate(self, prompt, **kwargs):
            raise RuntimeError("api_key=sk-LEAK-112")

    cache, db = _FakeCache(), _FakeDB()
    req = GenerateFeedbackRequest(reviewId=1)
    asyncio.run(
        feedback_module.process_feedback(req, _Boom({}), "內容", "t-2", cache, db)
    )
    final = cache.writes["feedback:t-2"][-1]
    assert final["status"] == "error"
    assert "sk-LEAK-112" not in str(final)
    assert db.rolled_back is True


def test_generate_endpoint_background_task_completes():
    """#112：從 router 觸發的背景任務要能跑完（原本少傳 cache，一跑就 TypeError）"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.dependencies import (
        get_cache_client,
        get_current_user,
        get_db_session,
        get_llm_client,
    )
    from src.routers import feedback as feedback_router

    app = FastAPI()
    app.include_router(feedback_router.router, prefix="/api")
    cache, db, llm = _FakeCache(), _FakeDB(), _FakeLLM({"input_tokens": 1})
    app.dependency_overrides[get_current_user] = lambda: "user-ext-1"
    app.dependency_overrides[get_db_session] = lambda: db
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_cache_client] = lambda: cache

    with patch.object(
        feedback_router, "prepare_feedback_context", return_value="本週回顧內容"
    ):
        res = TestClient(app).post("/api/v1/feedback/generate", json={"reviewId": 1})

    assert res.status_code == 200
    task_id = res.json()["feedbackId"]
    assert cache.writes[f"feedback:{task_id}"][-1]["status"] == "done"


# ── #349 ─────────────────────────────────────────────────────


def test_prod_env_sample_passes_production_debug_check():
    values = dotenv_values(REPO_ROOT / ".env.prod.sample")
    assert values["ENVIRONMENT"] == "production"
    assert values["DEBUG"].strip().lower() in {"false", "0", "no", "off"}
