"""daodao-admin-ui#20／daodao#501：ai-backend admin 寫入請求的 CSRF 防護。

admin-ui 經同源代理（admin-dev.daodao.so/api/*）呼叫 ai-backend 的 /api/v1/admin/*，
認證靠瀏覽器自動帶的 Cookie。enforce 模式下，Cookie 認證的寫入請求沒有合法 proof
必須在 handler（DB 副作用）之前回 403；report 模式只記 log 不擋；off 不檢查。
CSRF token 與 daodao-server 相同：HMAC-SHA256(HMAC(JWT secret, "daodao-admin-csrf-v1"), session) 的 base64url。
"""

import base64
import hashlib
import hmac
import logging

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from src.middleware import admin_csrf
from src.middleware.admin_csrf import (
    ADMIN_CSRF_COOKIE_NAME,
    ADMIN_CSRF_HEADER,
    ADMIN_SESSION_COOKIE_NAME,
    derive_admin_csrf_token,
    require_admin_csrf,
)

SECRET = "ai-backend-admin-csrf-test-secret"
ADMIN_ORIGIN = "https://admin-dev.daodao.so"
SESSION = "admin-session-jwt"
USER_COOKIE = "auth_token"


def _node_compatible_token(session: str) -> str:
    """與 daodao-server deriveAdminCsrfToken 相同的算法（獨立實作，用來驗證跨語言一致）。"""
    key = hmac.new(SECRET.encode(), b"daodao-admin-csrf-v1", hashlib.sha256).digest()
    digest = hmac.new(key, session.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


side_effects: list[str] = []


def _build_app() -> FastAPI:
    app = FastAPI()
    router = APIRouter(prefix="/v1/admin", dependencies=[Depends(require_admin_csrf)])

    @router.get("/llm-models")
    def list_models():
        return {"ok": True}

    @router.post("/llm-models")
    def create_model():
        side_effects.append("create")
        return {"ok": True}

    @router.delete("/llm-models/{model_id}")
    def delete_model(model_id: int):
        side_effects.append(f"delete {model_id}")
        return {"ok": True}

    app.include_router(router, prefix="/api")

    @app.post("/api/v1/feedback")
    def user_route():
        side_effects.append("feedback")
        return {"ok": True}

    return app


@pytest.fixture
def env(monkeypatch):
    side_effects.clear()
    monkeypatch.setenv("JWT_SECURITY", SECRET)
    monkeypatch.setenv("ADMIN_FRONTEND_URL", f"{ADMIN_ORIGIN}/admin")
    monkeypatch.setenv("ADMIN_CSRF_MODE", "enforce")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("ADMIN_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("AUTH_COOKIE_NAME", raising=False)
    monkeypatch.setattr(admin_csrf, "_jwt_secret", lambda: SECRET)
    # AppLogger 關掉 propagate；測試期間打開讓 caplog 收得到
    monkeypatch.setattr(admin_csrf.logger, "propagate", True)
    return monkeypatch


@pytest.fixture
def client(env):
    return TestClient(_build_app())


def _admin_cookies(token: str | None = None) -> dict[str, str]:
    cookies = {ADMIN_SESSION_COOKIE_NAME: SESSION}
    if token is not None:
        cookies[ADMIN_CSRF_COOKIE_NAME] = token
    return cookies


def test_token_matches_server_algorithm(env):
    assert derive_admin_csrf_token(SESSION) == _node_compatible_token(SESSION)


class TestEnforce:
    def test_missing_header_rejected_before_handler(self, client):
        token = _node_compatible_token(SESSION)
        client.cookies.update(_admin_cookies(token))
        resp = client.post(
            "/api/v1/admin/llm-models", headers={"Origin": ADMIN_ORIGIN}, json={}
        )
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "CSRF_TOKEN_INVALID"
        assert side_effects == []

    def test_forged_pair_rejected(self, client):
        forged = "a" * 43
        client.cookies.update(_admin_cookies(forged))
        resp = client.delete(
            "/api/v1/admin/llm-models/3",
            headers={"Origin": ADMIN_ORIGIN, ADMIN_CSRF_HEADER: forged},
        )
        assert resp.status_code == 403
        assert side_effects == []

    def test_valid_token_passes(self, client):
        token = _node_compatible_token(SESSION)
        client.cookies.update(_admin_cookies(token))
        resp = client.post(
            "/api/v1/admin/llm-models",
            headers={"Origin": ADMIN_ORIGIN, ADMIN_CSRF_HEADER: token},
            json={},
        )
        assert resp.status_code == 200
        assert side_effects == ["create"]

    @pytest.mark.parametrize(
        "headers",
        [
            {"Origin": "https://evil.example"},
            {"Origin": "https://evil.daodao.so"},
            {"Origin": "null"},
            {"Origin": ADMIN_ORIGIN, "Sec-Fetch-Site": "cross-site"},
        ],
    )
    def test_cross_site_rejected_even_with_valid_token(self, client, headers):
        token = _node_compatible_token(SESSION)
        client.cookies.update(_admin_cookies(token))
        resp = client.post(
            "/api/v1/admin/llm-models",
            headers={**headers, ADMIN_CSRF_HEADER: token},
            json={},
        )
        assert resp.status_code == 403
        assert side_effects == []

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"data": {"name": "x"}},  # form-urlencoded
            {"files": {"f": ("a.txt", b"1")}},  # multipart
            {},  # bodyless
        ],
    )
    def test_shared_f2e_cookie_without_token_rejected(self, client, kwargs):
        client.cookies.update({USER_COOKIE: "user-jwt"})
        resp = client.post(
            "/api/v1/admin/llm-models", headers={"Origin": ADMIN_ORIGIN}, **kwargs
        )
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "CSRF_LEGACY_COOKIE_REJECTED"
        assert side_effects == []

    def test_bearer_only_exempt(self, client):
        resp = client.post(
            "/api/v1/admin/llm-models", headers={"Authorization": "Bearer t"}, json={}
        )
        assert resp.status_code == 200
        assert side_effects == ["create"]

    def test_bearer_with_cookie_exempt_because_bearer_is_the_credential(self, client):
        # ai-backend 的 get_admin_user 以 Bearer 優先：帶 Bearer 時 Cookie 不參與認證，
        # 且跨站請求無法自帶 Authorization header（需要 CORS preflight）
        client.cookies.update({USER_COOKIE: "user-jwt"})
        resp = client.post(
            "/api/v1/admin/llm-models", headers={"Authorization": "Bearer t"}, json={}
        )
        assert resp.status_code == 200

    def test_get_not_affected(self, client):
        client.cookies.update({USER_COOKIE: "user-jwt"})
        resp = client.get(
            "/api/v1/admin/llm-models", headers={"Origin": "https://evil.example"}
        )
        assert resp.status_code == 200

    def test_user_routes_not_affected(self, client):
        client.cookies.update({USER_COOKIE: "user-jwt"})
        resp = client.post(
            "/api/v1/feedback", headers={"Origin": "https://app-dev.daodao.so"}
        )
        assert resp.status_code == 200
        assert side_effects == ["feedback"]

    def test_unconfigured_allowlist_fails_closed(self, env):
        env.delenv("ADMIN_FRONTEND_URL")
        client = TestClient(_build_app())
        token = _node_compatible_token(SESSION)
        client.cookies.update(_admin_cookies(token))
        resp = client.post(
            "/api/v1/admin/llm-models",
            headers={"Origin": ADMIN_ORIGIN, ADMIN_CSRF_HEADER: token},
            json={},
        )
        assert resp.status_code == 403

    def test_localhost_allowed_only_in_development(self, env):
        token = _node_compatible_token(SESSION)
        for environment, expected in (("production", 403), ("development", 200)):
            env.setenv("ENVIRONMENT", environment)
            client = TestClient(_build_app())
            client.cookies.update(_admin_cookies(token))
            resp = client.post(
                "/api/v1/admin/llm-models",
                headers={"Origin": "http://localhost:5173", ADMIN_CSRF_HEADER: token},
                json={},
            )
            assert resp.status_code == expected, environment


class TestModes:
    def test_default_is_report_and_logs_without_blocking(self, env, caplog):
        env.delenv("ADMIN_CSRF_MODE")
        client = TestClient(_build_app())
        client.cookies.update({USER_COOKIE: "user-jwt"})
        with caplog.at_level(logging.INFO):
            resp = client.post(
                "/api/v1/admin/llm-models", headers={"Origin": ADMIN_ORIGIN}, json={}
            )
        assert resp.status_code == 200
        assert side_effects == ["create"]
        failures = [
            r
            for r in caplog.records
            if getattr(r, "admin_csrf", None) and r.admin_csrf["result"] == "fail"
        ]
        assert len(failures) == 1
        assert failures[0].admin_csrf["mode"] == "report"
        assert failures[0].admin_csrf["code"] == "CSRF_LEGACY_COOKIE_REJECTED"
        assert "user-jwt" not in caplog.text

    def test_report_logs_pass_via_token(self, env, caplog):
        env.setenv("ADMIN_CSRF_MODE", "report")
        client = TestClient(_build_app())
        token = _node_compatible_token(SESSION)
        client.cookies.update(_admin_cookies(token))
        with caplog.at_level(logging.INFO):
            resp = client.post(
                "/api/v1/admin/llm-models",
                headers={"Origin": ADMIN_ORIGIN, ADMIN_CSRF_HEADER: token},
                json={},
            )
        assert resp.status_code == 200
        passes = [
            r
            for r in caplog.records
            if getattr(r, "admin_csrf", None) and r.admin_csrf["result"] == "pass"
        ]
        assert passes and passes[0].admin_csrf["via"] == "token"
        assert token not in caplog.text and SESSION not in caplog.text

    def test_off_skips_checks(self, env, caplog):
        env.setenv("ADMIN_CSRF_MODE", "off")
        client = TestClient(_build_app())
        client.cookies.update({USER_COOKIE: "user-jwt"})
        with caplog.at_level(logging.INFO):
            resp = client.post(
                "/api/v1/admin/llm-models",
                headers={"Origin": "https://evil.example"},
                json={},
            )
        assert resp.status_code == 200
        assert not [r for r in caplog.records if getattr(r, "admin_csrf", None)]
