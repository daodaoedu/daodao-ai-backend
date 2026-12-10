"""Shared pytest fixtures."""

import shutil
import subprocess
import tempfile
import time

import pytest
import redis

from src.config import RedisSettings
from src.services import quota_service
from src.services.cache.client import CacheClient


@pytest.fixture(autouse=True)
def _isolated_quota_usage_cache():
    """每個測試的 DB 都是新的；process 內的 quota 用量快取不可跨測試沿用（#127）。"""
    quota_service.reset_usage_cache()
    yield
    quota_service.reset_usage_cache()


@pytest.fixture
def redis_client():
    """起一個只走 unix socket 的拋棄式 redis-server，測試結束即關閉。"""
    server = shutil.which("redis-server")
    if not server:
        pytest.skip("redis-server is required for cache integration regressions")
    temp_dir = tempfile.TemporaryDirectory(prefix="cache-test-", dir="/tmp")
    socket = temp_dir.name + "/redis.sock"
    process = subprocess.Popen(
        [
            server,
            "--port",
            "0",
            "--unixsocket",
            socket,
            "--save",
            "",
            "--appendonly",
            "no",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    client = redis.Redis(unix_socket_path=socket)
    try:
        for _ in range(100):
            try:
                client.ping()
                break
            except redis.ConnectionError:
                time.sleep(0.01)
        else:
            pytest.fail("disposable Redis did not start")
        yield client
    finally:
        client.close()
        process.terminate()
        process.wait(timeout=5)
        temp_dir.cleanup()


@pytest.fixture
def cache(redis_client):
    return CacheClient(redis_client, RedisSettings(_env_file=None))
