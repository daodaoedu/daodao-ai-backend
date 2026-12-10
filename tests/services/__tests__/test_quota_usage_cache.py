"""Regressions for #127: quota usage caching must not weaken enforcement.

SQLite keeps quotas and query logs per test. The PostgreSQL-only DATE_TRUNC
aggregations are replaced with equivalent period-bounded SUMs over the same
table so the number of usage aggregations actually executed can be counted.
The wall clock and monotonic clock are injected so TTL expiry and day/month
rollover are deterministic.
"""

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.models.AIQueryLog import AIQueryLog
from src.models.UserTokenQuota import UserTokenQuota
from src.services import quota_service
from src.services.llm.logging_client import LoggingLLMClient
from src.services.quota_service import QuotaExceededError, check_user_quota

USER_ID = 42


@compiles(JSONB, "sqlite")
def _sqlite_jsonb(_type, _compiler, **_kwargs):
    return "JSON"


def _reset_cache():
    reset = getattr(quota_service, "reset_usage_cache", None)
    if reset is not None:
        reset()


@pytest.fixture
def env(monkeypatch):
    _reset_cache()
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    UserTokenQuota.__table__.create(engine)
    AIQueryLog.__table__.create(engine)

    usage_queries = []

    @event.listens_for(engine, "before_cursor_execute")
    def _count(_conn, _cursor, statement, _params, _context, _many):
        if "SUM(total_tokens)" in statement and "ai_query_logs" in statement:
            usage_queries.append(statement)

    clock = SimpleNamespace(
        wall=datetime.now(timezone.utc).replace(microsecond=0), mono=1000.0
    )
    monkeypatch.setattr(quota_service, "_wall_clock", lambda: clock.wall, raising=False)
    monkeypatch.setattr(quota_service, "_monotonic", lambda: clock.mono, raising=False)

    def _window(kind):
        now = clock.wall.replace(tzinfo=None)
        if kind == "monthly":
            start = now.replace(day=1, hour=0, minute=0, second=0)
            end = (start + timedelta(days=32)).replace(day=1)
        else:
            start = now.replace(hour=0, minute=0, second=0)
            end = start + timedelta(days=1)
        return str(start), str(end)

    def _usage(kind):
        def usage(session, user_id):
            start, end = _window(kind)
            return session.execute(
                text(
                    "SELECT COALESCE(SUM(total_tokens), 0) FROM ai_query_logs "
                    "WHERE user_id = :u AND created_at >= :s AND created_at < :e"
                ),
                {"u": user_id, "s": start, "e": end},
            ).scalar()

        return usage

    monkeypatch.setattr(quota_service, "get_monthly_usage", _usage("monthly"))
    monkeypatch.setattr(quota_service, "get_daily_usage", _usage("daily"))

    @contextmanager
    def sessions():
        with Session(engine) as session:
            yield session

    state = SimpleNamespace(
        engine=engine, sessions=sessions, clock=clock, usage_queries=usage_queries
    )
    yield state
    engine.dispose()
    _reset_cache()


def _set_quota(env, monthly, daily=None):
    # daily_token_limit 不可為 NULL；沒指定時用模型預設（100000）
    extra = {} if daily is None else {"daily_token_limit": daily}
    with env.sessions() as session:
        session.add(
            UserTokenQuota(user_id=USER_ID, monthly_token_limit=monthly, **extra)
        )
        session.commit()


def _log_elsewhere(env, tokens, at=None):
    """Usage committed by another worker: bypasses this process entirely."""
    at = (at or env.clock.wall).replace(tzinfo=None)
    with env.sessions() as session:
        session.add(
            AIQueryLog(
                request_id=uuid4(),
                backend="openai",
                context="other-worker",
                user_id=USER_ID,
                input_tokens=tokens,
                output_tokens=0,
                total_tokens=tokens,
                status="success",
                created_at=at,
            )
        )
        session.commit()


def _check(env):
    with env.sessions() as session:
        check_user_quota(session, USER_ID)


def _client(env, tokens):
    llm = SimpleNamespace(
        backend="openai",
        _backend=SimpleNamespace(config={"model": "test-model"}),
        generate=AsyncMock(
            return_value=(
                "ok",
                0.001,
                {"input_tokens": tokens, "output_tokens": 0},
                "openai",
            )
        ),
    )
    return LoggingLLMClient(
        llm_client=llm,
        db_session_factory=env.sessions,
        context="test",
        user_id=str(USER_ID),
    )


def test_consecutive_checks_aggregate_usage_once_within_ttl(env):
    _set_quota(env, monthly=1000, daily=500)
    _log_elsewhere(env, 10)

    for _ in range(10):
        _check(env)

    # one monthly + one daily aggregation, not 2 per check (20)
    assert len(env.usage_queries) == 2


@pytest.mark.parametrize("kind", ["monthly", "daily"])
def test_over_quota_user_stays_blocked_on_every_cached_check(env, kind):
    if kind == "monthly":
        _set_quota(env, monthly=100)
    else:
        _set_quota(env, monthly=1000, daily=100)
    _log_elsewhere(env, 100)

    for _ in range(5):
        with pytest.raises(QuotaExceededError) as exc:
            _check(env)
        assert (exc.value.kind, exc.value.used, exc.value.limit) == (kind, 100, 100)


@pytest.mark.parametrize("kind", ["monthly", "daily"])
def test_usage_recorded_by_this_process_blocks_next_call_without_waiting_ttl(env, kind):
    if kind == "monthly":
        _set_quota(env, monthly=100)
    else:
        _set_quota(env, monthly=1000, daily=100)
    _log_elsewhere(env, 60)
    _check(env)  # warms the cache at 60/100

    client = _client(env, tokens=40)
    asyncio.run(client.generate("prompt"))
    client._client.generate.assert_awaited_once()

    # same monotonic instant: no TTL expiry can explain the refusal
    with pytest.raises(QuotaExceededError) as exc:
        _check(env)
    assert (exc.value.kind, exc.value.used) == (kind, 100)
    with pytest.raises(QuotaExceededError):
        asyncio.run(_client(env, tokens=1).generate("prompt"))


def test_failed_usage_log_does_not_leave_phantom_usage(env, monkeypatch):
    _set_quota(env, monthly=100)
    _check(env)  # warms the cache at 0/100

    def failing_commit(self):
        raise RuntimeError("log commit failed")

    with monkeypatch.context() as patched:
        patched.setattr(Session, "commit", failing_commit)
        asyncio.run(_client(env, tokens=100).generate("prompt"))

    # nothing was persisted, so the user is still under quota
    _check(env)


def test_usage_from_other_workers_is_seen_once_ttl_expires(env):
    _set_quota(env, monthly=100)
    _check(env)  # warms the cache at 0/100
    _log_elsewhere(env, 100)

    ttl = getattr(quota_service, "QUOTA_USAGE_CACHE_TTL_SECONDS", 0)
    env.clock.mono += ttl + 0.01
    with pytest.raises(QuotaExceededError) as exc:
        _check(env)
    assert (exc.value.kind, exc.value.used) == ("monthly", 100)


def test_cache_ttl_is_short(env):
    assert 0 < getattr(quota_service, "QUOTA_USAGE_CACHE_TTL_SECONDS", 0) <= 10


def test_day_rollover_uses_new_day_usage_not_cached_previous_day(env):
    env.clock.wall = datetime(2026, 12, 10, 23, 59, 59, tzinfo=timezone.utc)
    _set_quota(env, monthly=1000, daily=100)
    _log_elsewhere(env, 100)
    with pytest.raises(QuotaExceededError):
        _check(env)

    # one second later, well within the TTL, but a new UTC day
    env.clock.wall += timedelta(seconds=1)
    env.clock.mono += 1
    _check(env)


def test_month_rollover_uses_new_month_usage_not_cached_previous_month(env):
    env.clock.wall = datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc)
    _set_quota(env, monthly=100)
    _log_elsewhere(env, 100)
    with pytest.raises(QuotaExceededError):
        _check(env)

    env.clock.wall += timedelta(seconds=1)
    env.clock.mono += 1
    _check(env)


def test_new_period_usage_is_still_enforced_after_rollover(env):
    env.clock.wall = datetime(2026, 12, 10, 23, 59, 59, tzinfo=timezone.utc)
    _set_quota(env, monthly=1000, daily=100)
    _check(env)  # caches day 10 at 0/100

    env.clock.wall += timedelta(seconds=1)
    env.clock.mono += 1
    _log_elsewhere(env, 100)
    with pytest.raises(QuotaExceededError) as exc:
        _check(env)
    assert (exc.value.kind, exc.value.used) == ("daily", 100)
