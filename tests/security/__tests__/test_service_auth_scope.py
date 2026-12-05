"""API_SECRET_KEY 只守服務間端點，瀏覽器端點靠 JWT／公開讀取（release review B2）。

prod 跑 ENVIRONMENT=production。f2e web 由瀏覽器直接打 ai-backend、mobile 只帶
Authorization: Bearer，兩者都不送 x-api-key。以前全域 ApiKeyMiddleware 只在
development 放行，所以 prod 的 feed／users/practices 會全部 403，dev 永遠測不到。

這裡用 production 設定掛上真的 middleware 與 router：
- 瀏覽器請求（只帶 Bearer JWT 或匿名）打 feed、users/practices 要進到 handler
- daodao-server 才會打的 cohort-summary、encouragement 在任何環境都要 X-Service-Token
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import dependencies, verify_jwt
from src.config import get_settings
from src.dependencies import (
    get_cache_client,
    get_database_postgres,
    get_db_session,
    get_llm_client,
)
from src.middleware import middleware as mw
from src.routers import cohort_summary, encouragement, feed, users
from src.services.feed.feed_service import FeedService

SERVICE_TOKEN = "synthetic-service-token-b2-regression"
JWT_SECRET = "synthetic-jwt-secret-b2-regression-0123456789"
USER_EXTERNAL_ID = "browser-user-ext-1"
ENVIRONMENTS = ("development", "staging", "production")


def _settings(environment: str) -> SimpleNamespace:
    return SimpleNamespace(
        environment=environment,
        api_secret_key=SERVICE_TOKEN,
        jwt_security=JWT_SECRET,
        metrics_secret="synthetic-metrics-b2",
    )


def _bearer() -> dict:
    token = jwt.encode({"_id": USER_EXTERNAL_ID}, JWT_SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


def _db():
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=42
    )
    return db


@pytest.fixture
def make_client(monkeypatch):
    clients = []

    def make(environment: str = "production") -> TestClient:
        settings = _settings(environment)
        for module in (mw, dependencies, verify_jwt):
            monkeypatch.setattr(module, "get_settings", lambda: settings)
        app = FastAPI()
        mw.setup_middlewares(app)
        for module in (feed, users, encouragement, cohort_summary):
            app.include_router(module.router, prefix="/api")
        app.dependency_overrides[get_settings] = lambda: settings
        app.dependency_overrides[get_db_session] = _db
        app.dependency_overrides[get_database_postgres] = lambda: MagicMock()
        app.dependency_overrides[get_llm_client] = lambda: MagicMock()
        cache = MagicMock()
        cache.client.get.return_value = None
        app.dependency_overrides[get_cache_client] = lambda: cache
        client = TestClient(
            app, base_url="http://localhost", raise_server_exceptions=False
        )
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.close()


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("auth", ["bearer", "anonymous"])
def test_browser_feed_without_api_key_reaches_handler(make_client, environment, auth):
    headers = _bearer() if auth == "bearer" else {}
    with (
        patch.object(FeedService, "has_organization_feed_access", return_value=False),
        patch.object(
            FeedService, "get_feed", return_value={"data": [], "next_cursor": None}
        ) as get_feed,
    ):
        res = make_client(environment).get("/api/v1/feed?limit=1", headers=headers)

    assert res.status_code == 200, res.text
    assert res.json()["data"] == []
    expected_user = USER_EXTERNAL_ID if auth == "bearer" else None
    assert get_feed.call_args.kwargs["current_user_external_id"] == expected_user


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_browser_practice_suggestions_with_bearer_only(make_client, environment):
    with patch.object(
        users.PracticeService,
        "get_search_suggestions",
        return_value={"popular_keywords": ["晨間書寫"], "interest_tags": []},
    ) as suggest:
        res = make_client(environment).get(
            "/api/v1/users/practices/suggestions", headers=_bearer()
        )

    assert res.status_code == 200, res.text
    assert res.json()["data"]["popular_keywords"] == ["晨間書寫"]
    suggest.assert_called_once()
    assert suggest.call_args.kwargs["user_id"] == 42


COHORT_SUMMARY_BODY = {
    "cohort": {
        "name": "夏季團",
        "programName": "自主學習",
        "startDate": "2026-07-01",
        "endDate": "2026-08-31",
        "phase": "in_progress",
        "participants": 12,
        "checkins": 40,
    },
    "entries": [
        {
            "participant": "參與者 1",
            "practice": "晨間書寫",
            "date": "2026-07-02",
            "kind": "checkin",
            "text": "今天寫了三行",
        }
    ],
}
SERVICE_ENDPOINTS = [
    ("/api/v1/cohort-summary/generate", COHORT_SUMMARY_BODY),
    ("/api/v1/encouragement/generate", {"practiceTitle": "晨間書寫"}),
]


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("path,body", SERVICE_ENDPOINTS)
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Service-Token": "wrong-token"},
        # 瀏覽器帶 JWT 不足以呼叫服務間端點；舊的 x-api-key 也不再當作服務身份
        {"x-api-key": SERVICE_TOKEN},
    ],
)
def test_service_endpoint_rejects_missing_or_wrong_token(
    make_client, environment, path, body, headers
):
    res = make_client(environment).post(path, json=body, headers=_bearer() | headers)
    assert res.status_code == 403, res.text


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("path,body", SERVICE_ENDPOINTS)
def test_service_endpoint_passes_service_gate_with_token(
    make_client, environment, path, body
):
    """正確 token 會通過服務閘門；沒有轉發使用者 JWT 時由 handler 回 401。"""
    res = make_client(environment).post(
        path, json=body, headers={"X-Service-Token": SERVICE_TOKEN}
    )
    assert res.status_code == 401, res.text
