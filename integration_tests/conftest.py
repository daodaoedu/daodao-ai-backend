"""Shared fixtures for integration regressions."""

import pytest

from src.services import quota_service


@pytest.fixture(autouse=True)
def _isolated_quota_usage_cache():
    """每個測試都建新 schema；process 內的 quota 用量快取不可跨測試沿用（#127）。"""
    quota_service.reset_usage_cache()
    yield
    quota_service.reset_usage_cache()
