"""Admin 寫入請求的 CSRF 防護（daodao-admin-ui#20、daodao#501 AC-01 admin 範圍）。

admin-ui 經同源代理（admin-dev／admin.daodao.so/api/*）呼叫 /api/v1/admin/*，憑證是瀏覽器
自動帶的 Cookie：daodao-server 發的 admin session Cookie（__Host-daodao_admin_session），
或過渡期的 f2e 共用 Cookie（AUTH_COOKIE_NAME）。規則與 daodao-server adminCsrfGuard 相同：

- 只管 unsafe method；帶 Authorization Bearer 的請求豁免（get_admin_user 以 Bearer 優先，
  Cookie 不參與認證，且跨站請求無法自帶此 header）；沒有任何 ambient Cookie 也豁免。
- Sec-Fetch-Site: cross-site、Origin 不在 admin allowlist（含 "null"）判定失敗。
- admin session Cookie：X-CSRF-Token = CSRF Cookie = HMAC(session)，constant-time 比較。
- 只有 f2e 共用 Cookie：沒有 token 可驗，判定失敗。
- ADMIN_CSRF_MODE=off|report|enforce（預設 report）：report 只記 log，enforce 回 403。
  作為 router dependency 執行，拒絕發生在 handler 之前。
"""

import base64
import hashlib
import hmac
import os
from typing import Literal, Optional
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from src.config import get_settings
from src.logger import AppLogger

logger = AppLogger(__name__).get_logger()

ADMIN_SESSION_COOKIE_NAME = "__Host-daodao_admin_session"
ADMIN_CSRF_COOKIE_NAME = "__Host-daodao_admin_csrf"
ADMIN_CSRF_HEADER = "X-CSRF-Token"

_CSRF_KEY_LABEL = b"daodao-admin-csrf-v1"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_LOCALHOST_ENVIRONMENTS = frozenset({"development", "dev", "local", "test"})
_LOCALHOST_HOSTS = frozenset({"localhost", "127.0.0.1"})

AdminCsrfMode = Literal["off", "report", "enforce"]

_REJECT_MESSAGES = {
    "CSRF_CROSS_SITE": "拒絕跨站請求",
    "CSRF_ORIGIN_REJECTED": "請求來源不允許",
    "CSRF_TOKEN_INVALID": "CSRF 驗證失敗，請重新整理頁面",
    "CSRF_LEGACY_COOKIE_REJECTED": "請重新登入管理後台",
}


def _jwt_secret() -> str:
    return get_settings().jwt_security


def _auth_cookie_name() -> str:
    # 延遲匯入避免與 src.dependencies 循環相依
    from src.dependencies import get_auth_cookie_name

    return get_auth_cookie_name()


def get_admin_csrf_mode() -> AdminCsrfMode:
    value = (os.getenv("ADMIN_CSRF_MODE") or "").strip().lower()
    if value in ("off", "enforce"):
        return value  # type: ignore[return-value]
    return "report"


def derive_admin_csrf_token(session_token: str) -> str:
    """與 daodao-server deriveAdminCsrfToken 相同：base64url（無 padding）。"""
    key = hmac.new(_jwt_secret().encode(), _CSRF_KEY_LABEL, hashlib.sha256).digest()
    digest = hmac.new(key, session_token.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def is_valid_admin_csrf_token(
    session_token: str, header_token: Optional[str], cookie_token: Optional[str]
) -> bool:
    if not header_token or not cookie_token:
        return False
    expected = derive_admin_csrf_token(session_token)
    header_ok = hmac.compare_digest(header_token.encode(), expected.encode())
    cookie_ok = hmac.compare_digest(cookie_token.encode(), expected.encode())
    return header_ok and cookie_ok


def _origin_of(value: str) -> Optional[str]:
    parts = urlsplit(value.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{parts.hostname}{port}"


def get_allowed_admin_origins() -> list[str]:
    configured = [os.getenv("ADMIN_FRONTEND_URL") or ""]
    configured += (os.getenv("ADMIN_ALLOWED_ORIGINS") or "").split(",")
    origins: list[str] = []
    for value in configured:
        if value.strip():
            origin = _origin_of(value)
            if origin and origin not in origins:
                origins.append(origin)
    return origins


def is_allowed_admin_origin(origin: str) -> bool:
    if not origin or origin == "null":
        return False
    if origin in get_allowed_admin_origins():
        return True
    environment = (os.getenv("ENVIRONMENT") or "").strip().lower()
    if environment in _LOCALHOST_ENVIRONMENTS:
        parts = urlsplit(origin)
        return parts.scheme in ("http", "https") and parts.hostname in _LOCALHOST_HOSTS
    return False


def _evaluate(request: Request) -> Optional[dict]:
    """回傳 None 表示豁免；否則回傳判定結果 dict。"""
    authorization = request.headers.get("authorization") or ""
    if authorization.startswith("Bearer "):
        return None

    cookies = request.cookies
    admin_session = cookies.get(ADMIN_SESSION_COOKIE_NAME)
    if not admin_session and not cookies.get(_auth_cookie_name()):
        return None

    origin = request.headers.get("origin")
    fetch_site = request.headers.get("sec-fetch-site")

    if fetch_site == "cross-site":
        return {"result": "fail", "code": "CSRF_CROSS_SITE"}
    if origin is not None and not is_allowed_admin_origin(origin):
        return {"result": "fail", "code": "CSRF_ORIGIN_REJECTED"}

    if admin_session:
        if is_valid_admin_csrf_token(
            admin_session,
            request.headers.get(ADMIN_CSRF_HEADER),
            cookies.get(ADMIN_CSRF_COOKIE_NAME),
        ):
            return {"result": "pass", "via": "token"}
        return {"result": "fail", "code": "CSRF_TOKEN_INVALID"}

    return {"result": "fail", "code": "CSRF_LEGACY_COOKIE_REJECTED"}


def require_admin_csrf(request: Request) -> None:
    """FastAPI router dependency：掛在 /v1/admin router 上，handler 之前執行。"""
    mode = get_admin_csrf_mode()
    if mode == "off" or request.method.upper() in _SAFE_METHODS:
        return

    verdict = _evaluate(request)
    if verdict is None:
        return

    # 只記判定與來源，不記 Cookie／token 值
    record = {
        "event": "admin_csrf_check",
        "mode": mode,
        "method": request.method,
        "path": request.url.path,
        "origin": request.headers.get("origin"),
        "sec_fetch_site": request.headers.get("sec-fetch-site"),
        **verdict,
    }

    if verdict["result"] == "pass":
        logger.info("Admin CSRF check passed", extra={"admin_csrf": record})
        return

    if mode == "report":
        logger.warning(
            "Admin CSRF check failed (report mode, not blocked) code=%s path=%s",
            verdict["code"],
            request.url.path,
            extra={"admin_csrf": record},
        )
        return

    logger.warning(
        "Admin CSRF check failed (blocked) code=%s path=%s",
        verdict["code"],
        request.url.path,
        extra={"admin_csrf": record},
    )
    raise HTTPException(
        status_code=403,
        detail={"code": verdict["code"], "message": _REJECT_MESSAGES[verdict["code"]]},
    )
