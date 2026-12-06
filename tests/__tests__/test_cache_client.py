"""Dictionary cache preserves Redis behavior without executing cached objects."""

import json
import pickle
from unittest.mock import Mock

import pytest

# redis_client / cache fixtures 定義在 tests/conftest.py


@pytest.mark.parametrize("expire, expected_ttl", [(None, 600), (120, 120), (0, 600)])
def test_dictionary_roundtrip_and_ttl(cache, redis_client, expire, expected_ttl):
    value = {"status": "done", "content": "中文", "nested": {"tokens": 12}, "ok": True}
    cache.write_dict("feedback:test", value, expire=expire)
    assert cache.read_dict("feedback:test") == value
    assert json.loads(redis_client.get("feedback:test")) == value
    assert expected_ttl - 1 <= redis_client.ttl("feedback:test") <= expected_ttl


@pytest.mark.parametrize(
    "payload", [b"not-json", b"\xff", b"[]", b"null", b'"text"', b"12"]
)
def test_invalid_payload_is_cache_miss(cache, redis_client, payload):
    redis_client.set("legacy", payload)
    assert cache.read_dict("legacy") is None


def test_missing_key_is_cache_miss(cache):
    assert cache.read_dict("missing") is None


# A safe-to-test pickle that would call a spy if unpickled, without shell/file effects.
_PICKLE_EXECUTED = Mock()


def record_pickle_execution():
    _PICKLE_EXECUTED()
    return {"status": "unsafe"}


class ExecutablePickle:
    def __reduce__(self):
        return record_pickle_execution, ()


def test_legacy_pickle_never_executes(cache, redis_client):
    _PICKLE_EXECUTED.reset_mock()
    redis_client.set("legacy", pickle.dumps(ExecutablePickle()))
    assert cache.read_dict("legacy") is None
    _PICKLE_EXECUTED.assert_not_called()


def test_delete_and_expire_reuse_injected_client(cache, redis_client):
    redis_client.set("one", "1")
    redis_client.set("two", "2")
    cache.expire("one", 30)
    assert 29 <= redis_client.ttl("one") <= 30
    cache.delete("one", "two")
    assert redis_client.get("one") is None
    assert redis_client.get("two") is None


def test_default_expiration_remains_600_seconds(cache, redis_client):
    redis_client.set("one", "1")
    cache.expire("one")
    assert 599 <= redis_client.ttl("one") <= 600


def test_deeply_nested_json_is_cache_miss(cache, redis_client):
    redis_client.set("deeply-nested", b"[" * 10000 + b"0" + b"]" * 10000)
    assert cache.read_dict("deeply-nested") is None
