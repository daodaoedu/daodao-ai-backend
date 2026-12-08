# middleware/limiter.py
"""
slowapi limiter：以「真實 client IP」作為 rate limit key。

部署拓撲：Cloudflare → nginx（realip 模組以 CF-Connecting-IP 還原真實 IP，
再以 X-Real-IP / X-Forwarded-For 轉給 app）→ uvicorn（docker network，未對外開 port）。
直接用 socket IP 時，所有人都會共用 nginx 那一個 bucket（#276）。

只有 socket 來源在 TRUSTED_PROXY_CIDRS 內才讀轉發 header，避免外部直接連線偽造 IP：
1. X-Real-IP：nginx 每次覆寫成 $remote_addr，client 無法偽造
2. X-Forwarded-For：從右往左跳過信任的 proxy，取第一個非信任 IP（左邊是 client 可自填的部分）
CF-Connecting-IP 不直接採用：nginx 會原樣轉發 client 送來的這個 header，
只有 Cloudflare 直連 app 時才可信，現行拓撲已由 nginx 還原到 X-Real-IP。
"""

import ipaddress
import os
from functools import lru_cache
from typing import Optional, Tuple, Union

from slowapi import Limiter
from starlette.requests import Request

IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

# 預設信任 loopback 與私有網段（nginx 與 app 同在 docker network）
DEFAULT_TRUSTED_PROXY_CIDRS = (
    "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"
)


@lru_cache(maxsize=8)
def _parse_networks(raw: str) -> Tuple[IPNetwork, ...]:
    networks = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            networks.append(ipaddress.ip_network(part, strict=False))
    return tuple(networks)


def _trusted_networks() -> Tuple[IPNetwork, ...]:
    return _parse_networks(
        os.getenv("TRUSTED_PROXY_CIDRS", DEFAULT_TRUSTED_PROXY_CIDRS)
    )


def _parse_ip(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def _is_trusted(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    return any(addr in net for net in _trusted_networks())


def get_client_ip(request: Request) -> str:
    """回傳用於 rate limit 的 client IP；見模組說明"""
    peer = _parse_ip(request.client.host if request.client else None)
    if peer is None:
        return "unknown"
    if not _is_trusted(peer):
        return peer

    real_ip = _parse_ip(request.headers.get("x-real-ip"))
    if real_ip:
        return real_ip

    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        for hop in reversed(forwarded.split(",")):
            ip = _parse_ip(hop)
            if ip is None:
                break
            if not _is_trusted(ip):
                return ip
    return peer


limiter = Limiter(key_func=get_client_ip)

# 瀏覽器直接呼叫的讀取端點（#141）。以單一 IP 計：同一個 NAT（學校、公司）共用額度，
# 數值刻意放寬到正常捲動／輸入用不完；可用環境變數調整，不必改碼。
FEED_RATE_LIMIT = os.getenv("RATE_LIMIT_FEED", "120/minute")
PRACTICES_RATE_LIMIT = os.getenv("RATE_LIMIT_PRACTICES", "120/minute")
PRACTICE_COMPLETIONS_RATE_LIMIT = os.getenv(
    "RATE_LIMIT_PRACTICE_COMPLETIONS", "120/minute"
)
PRACTICE_SUGGESTIONS_RATE_LIMIT = os.getenv(
    "RATE_LIMIT_PRACTICE_SUGGESTIONS", "60/minute"
)
INSIGHTS_RATE_LIMIT = os.getenv("RATE_LIMIT_INSIGHTS", "30/minute")
