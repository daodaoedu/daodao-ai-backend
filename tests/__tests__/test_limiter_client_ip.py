"""
Regression tests for daodao-ai-backend#276：rate limit 要以真實 client IP 計，
但只在 socket 來源是信任的 proxy 時才相信轉發 header。
"""

import pytest
from starlette.requests import Request

from src.middleware import limiter as limiter_module
from src.middleware.limiter import get_client_ip

NGINX = "172.18.0.5"  # docker network 內的 nginx
CLIENT = "203.0.113.9"
OTHER_CLIENT = "198.51.100.7"


def _request(peer: str, headers: dict[str, str] | None = None) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [
            (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
        ],
        "client": (peer, 12345),
    }
    return Request(scope)


@pytest.fixture(autouse=True)
def _default_trusted(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_CIDRS", raising=False)


def test_behind_nginx_uses_x_real_ip():
    assert get_client_ip(_request(NGINX, {"X-Real-IP": CLIENT})) == CLIENT


def test_two_users_behind_same_proxy_get_different_keys():
    a = get_client_ip(_request(NGINX, {"X-Real-IP": CLIENT}))
    b = get_client_ip(_request(NGINX, {"X-Real-IP": OTHER_CLIENT}))
    assert a != b


def test_untrusted_peer_cannot_spoof_headers():
    req = _request(
        CLIENT,
        {
            "X-Real-IP": "1.2.3.4",
            "X-Forwarded-For": "1.2.3.4",
            "CF-Connecting-IP": "1.2.3.4",
        },
    )
    assert get_client_ip(req) == CLIENT


def test_forwarded_for_takes_rightmost_untrusted_hop():
    # 左邊是 client 自填（可偽造），nginx 把真實 IP append 在最右
    req = _request(NGINX, {"X-Forwarded-For": f"6.6.6.6, {CLIENT}, 10.0.0.2"})
    assert get_client_ip(req) == CLIENT


def test_cf_connecting_ip_alone_is_not_trusted_through_nginx():
    # nginx 會原樣轉發 client 自帶的 CF-Connecting-IP，不能拿來當 key
    req = _request(NGINX, {"CF-Connecting-IP": "6.6.6.6"})
    assert get_client_ip(req) == NGINX


def test_invalid_header_falls_back_to_peer():
    req = _request(NGINX, {"X-Real-IP": "not-an-ip"})
    assert get_client_ip(req) == NGINX


def test_trusted_cidrs_configurable(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "192.0.2.0/24")
    assert get_client_ip(_request("192.0.2.10", {"X-Real-IP": CLIENT})) == CLIENT
    # 預設信任的私有網段，改設定後不再信任
    assert get_client_ip(_request(NGINX, {"X-Real-IP": CLIENT})) == NGINX


def test_limiter_uses_client_ip_key_func():
    assert limiter_module.limiter._key_func is get_client_ip
