"""
Regression：prod 以多個 uvicorn worker 執行（WEB_CONCURRENCY=2），
每個 worker 都會啟動自己的 InsightScheduler，同一個排程時間點會並行執行多次 _run_job。
get_pending_practices 只看 insight IS NULL，兩個 run 會拿到同一批 practice，
造成同一 practice 重複呼叫 LLM、洞察被覆寫。

這裡用一個真實的拋棄式 redis-server（tests/conftest.py）當作 worker 之間共享的 Redis，
建立兩個 InsightScheduler 模擬兩個 worker，同時觸發排程，
斷言每個 practice 只被處理（呼叫 LLM）一次。
"""

import asyncio
from collections import Counter
from unittest.mock import MagicMock, patch

import pytest
import redis

from src.config import RedisSettings
from src.services.cache.client import CacheClient
from src.services.insight.insight_scheduler import InsightScheduler

_SERVICE = "src.services.insight.insight_scheduler.insight_service"


class _FakePracticeStore:
    """模擬 practices 表：insight 為 None 者為待處理；生成時模擬 LLM 延遲。"""

    def __init__(self, ids):
        self.insight = {pid: None for pid in ids}
        self.llm_calls: Counter = Counter()

    def add(self, pid):
        self.insight[pid] = None

    def get_pending_practices(self, _db):
        pending = []
        for pid, insight in self.insight.items():
            if insight is None:
                practice = MagicMock()
                practice.id = pid
                pending.append(practice)
        return pending

    async def generate_for_practice(self, _db, _llm, practice, **_kwargs):
        self.llm_calls[practice.id] += 1
        await asyncio.sleep(0.01)  # LLM 呼叫期間讓出 event loop，另一個 run 可以插進來
        self.insight[practice.id] = f"insight-{practice.id}"
        return practice


def _make_worker_scheduler(cache_client: CacheClient) -> InsightScheduler:
    """一個 worker process 內的 InsightScheduler（無 ai_service_configs → fallback client）"""
    settings = MagicMock()
    settings.insight.schedule_cron = "0 1 * * *"
    database = MagicMock()
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    database.get_session.return_value.__enter__ = MagicMock(return_value=db)
    database.get_session.return_value.__exit__ = MagicMock(return_value=False)
    scheduler = InsightScheduler(settings, database, cache_client)
    scheduler._build_fallback_client = MagicMock(return_value=MagicMock())
    return scheduler


def _patched_service(store: _FakePracticeStore):
    return (
        patch(
            f"{_SERVICE}.get_pending_practices",
            side_effect=store.get_pending_practices,
        ),
        patch(
            f"{_SERVICE}.generate_for_practice",
            side_effect=store.generate_for_practice,
        ),
    )


@pytest.mark.asyncio
async def test_concurrent_workers_process_each_practice_once(redis_client):
    """兩個 worker 同時觸發排程：每個 practice 只呼叫一次 LLM"""
    store = _FakePracticeStore(ids=[1, 2, 3])
    settings = RedisSettings(_env_file=None)
    worker_a = _make_worker_scheduler(CacheClient(redis_client, settings))
    worker_b = _make_worker_scheduler(CacheClient(redis_client, settings))

    pending_patch, generate_patch = _patched_service(store)
    with pending_patch, generate_patch:
        await asyncio.gather(worker_a._run_job(), worker_b._run_job())

    assert store.llm_calls == Counter({1: 1, 2: 1, 3: 1})
    assert all(store.insight.values())


@pytest.mark.asyncio
async def test_next_run_is_not_blocked_after_previous_run_finishes(redis_client):
    """上一次 run 結束後，下一次排程仍會處理新的待處理 practice（不會被殘留的鎖擋住）"""
    store = _FakePracticeStore(ids=[1])
    worker = _make_worker_scheduler(
        CacheClient(redis_client, RedisSettings(_env_file=None))
    )

    pending_patch, generate_patch = _patched_service(store)
    with pending_patch, generate_patch:
        await worker._run_job()
        store.add(2)
        await worker._run_job()

    assert store.llm_calls == Counter({1: 1, 2: 1})


@pytest.mark.asyncio
async def test_run_that_raises_does_not_block_next_run(redis_client):
    """run 中途拋例外時，下一次排程仍能執行"""
    store = _FakePracticeStore(ids=[1])
    worker = _make_worker_scheduler(
        CacheClient(redis_client, RedisSettings(_env_file=None))
    )

    with patch(f"{_SERVICE}.get_pending_practices", side_effect=RuntimeError("db")):
        with pytest.raises(RuntimeError):
            await worker._run_job()

    pending_patch, generate_patch = _patched_service(store)
    with pending_patch, generate_patch:
        await worker._run_job()

    assert store.llm_calls == Counter({1: 1})


@pytest.mark.asyncio
async def test_redis_unavailable_skips_run_without_raising(tmp_path):
    """Redis 連不上：本次排程跳過（不呼叫 LLM），也不讓例外冒出去"""
    store = _FakePracticeStore(ids=[1, 2])
    unreachable = redis.Redis(
        unix_socket_path=str(tmp_path / "missing.sock"), socket_connect_timeout=0.1
    )
    worker = _make_worker_scheduler(
        CacheClient(unreachable, RedisSettings(_env_file=None))
    )

    pending_patch, generate_patch = _patched_service(store)
    with pending_patch, generate_patch:
        await worker._run_job()

    assert not store.llm_calls
