"""
Regression tests for daodao-ai-backend#141：insights / feed / practices 讀取端點要有 rate limit，
超過額度回 429，且額度依 client IP 分開計算（#276）。
"""

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from src.dependencies import get_cache_client, get_current_user, get_db_session
from src.middleware.limiter import limiter
from src.routers import feed, insight, users


def _parse_limit(value: str) -> int:
    return int(value.split("/")[0])


@pytest.fixture
def app():
    application = FastAPI()
    application.state.limiter = limiter
    application.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    for module in (insight, feed, users):
        application.include_router(module.router, prefix="/api")
    # 未登入 + 空 DB：讓 handler 快速結束，重點只在 limiter 是否計數
    application.dependency_overrides[get_current_user] = lambda: None
    application.dependency_overrides[get_db_session] = lambda: MagicMock()
    cache = MagicMock()
    cache.client.get.return_value = None
    application.dependency_overrides[get_cache_client] = lambda: cache
    limiter.reset()
    yield application
    limiter.reset()


def _client(app, ip: str) -> TestClient:
    # 直連（非信任 proxy）時，key 是 socket IP
    return TestClient(app, client=(ip, 50000))


@pytest.mark.parametrize(
    "path, limit",
    [
        ("/api/v1/users/insights", insight.INSIGHTS_RATE_LIMIT),
        ("/api/v1/feed", feed.FEED_RATE_LIMIT),
        ("/api/v1/users/practices", users.PRACTICES_RATE_LIMIT),
        (
            "/api/v1/users/practices/completions?q=ab",
            users.PRACTICE_COMPLETIONS_RATE_LIMIT,
        ),
        ("/api/v1/users/practices/suggestions", users.PRACTICE_SUGGESTIONS_RATE_LIMIT),
    ],
)
def test_endpoint_returns_429_after_limit_per_ip(app, path, limit):
    n = _parse_limit(limit)
    a = _client(app, "203.0.113.9")
    statuses = [a.get(path).status_code for _ in range(n)]
    assert 429 not in statuses
    assert a.get(path).status_code == 429
    # 另一個 IP 不受影響
    assert _client(app, "198.51.100.7").get(path).status_code != 429
