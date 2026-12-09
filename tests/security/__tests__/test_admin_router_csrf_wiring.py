"""真正的 /api/v1/admin router 掛上 CSRF 檢查，且 get_admin_user 讀得到 admin session Cookie。

daodao-admin-ui#18：admin-ui 不再送 localStorage Bearer，ai-backend 必須認得
daodao-server 發的 __Host-daodao_admin_session Cookie；#20：enforce 時 Cookie 寫入沒有 proof
要在任何 DB 存取之前 403。
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import dependencies
from src.dependencies import get_cache_client, get_db_session
from src.middleware import admin_csrf
from src.middleware.admin_csrf import ADMIN_SESSION_COOKIE_NAME
from src.routers.admin import router as admin_router

ADMIN_ORIGIN = "https://admin-dev.daodao.so"


@pytest.fixture
def db_calls(monkeypatch):
    monkeypatch.setenv("ADMIN_FRONTEND_URL", f"{ADMIN_ORIGIN}/admin")
    monkeypatch.setenv("ADMIN_CSRF_MODE", "enforce")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("AUTH_COOKIE_NAME", raising=False)
    monkeypatch.setattr(admin_csrf, "_jwt_secret", lambda: "wiring-secret")
    calls: list[str] = []

    def fake_db():
        calls.append("db")
        yield MagicMock()

    app = FastAPI()
    app.include_router(admin_router, prefix="/api")
    app.dependency_overrides[get_db_session] = fake_db
    app.dependency_overrides[get_cache_client] = lambda: MagicMock()
    return TestClient(app), calls


def test_admin_mutation_with_cookie_and_no_token_rejected_before_db(db_calls):
    client, calls = db_calls
    client.cookies.update({"auth_token": "user-jwt"})
    resp = client.post(
        "/api/v1/admin/llm-models", headers={"Origin": ADMIN_ORIGIN}, json={}
    )
    assert resp.status_code == 403
    assert calls == []


def test_admin_mutation_from_cross_site_rejected_before_db(db_calls):
    client, calls = db_calls
    client.cookies.update({ADMIN_SESSION_COOKIE_NAME: "admin-jwt"})
    resp = client.put(
        "/api/v1/admin/system-prompts/1",
        headers={"Origin": "https://evil.example"},
        json={},
    )
    assert resp.status_code == 403
    assert calls == []


def _request(headers=None, cookies=None):
    req = MagicMock()
    req.headers = headers or {}
    req.cookies = cookies or {}
    return req


def test_get_admin_user_reads_admin_session_cookie_before_shared_cookie():
    seen: list[str] = []

    def fake_verify(token):
        seen.append(token)
        return None  # 停在驗證失敗即可，只看用哪個 token

    with patch.object(dependencies, "verify", side_effect=fake_verify):
        with pytest.raises(Exception):
            dependencies.get_admin_user(
                _request(
                    cookies={
                        ADMIN_SESSION_COOKIE_NAME: "admin-jwt",
                        "auth_token": "f2e-jwt",
                    }
                ),
                None,
                MagicMock(),
            )
    assert seen == ["admin-jwt"]


def test_get_admin_user_bearer_still_wins():
    seen: list[str] = []
    creds = MagicMock()
    creds.credentials = "bearer-jwt"
    with patch.object(dependencies, "verify", side_effect=lambda t: seen.append(t)):
        with pytest.raises(Exception):
            dependencies.get_admin_user(
                _request(cookies={ADMIN_SESSION_COOKIE_NAME: "admin-jwt"}),
                creds,
                MagicMock(),
            )
    assert seen == ["bearer-jwt"]


def test_get_admin_user_falls_back_to_shared_cookie():
    seen: list[str] = []
    with patch.object(dependencies, "verify", side_effect=lambda t: seen.append(t)):
        with pytest.raises(Exception):
            dependencies.get_admin_user(
                _request(cookies={"auth_token": "f2e-jwt"}), None, MagicMock()
            )
    assert seen == ["f2e-jwt"]
