"""
User token quota enforcement.

Usage:
    try:
        check_user_quota(db, user_id)
    except QuotaExceededError as e:
        raise HTTPException(429, f"Token quota exceeded: {e}")
"""

import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from src.logger import AppLogger
from src.models.UserTokenQuota import UserTokenQuota

logger = AppLogger(__name__).get_logger()

DEFAULT_ADMIN_MONTHLY_TOKEN_LIMIT = 100_000

# 用量快取存活秒數（#127）。也是「其他 worker／程序寫入的用量」最多晚多久被本程序看到；
# 本程序自己記錄的用量會立即加進快取（record_usage），不受這個值影響。
QUOTA_USAGE_CACHE_TTL_SECONDS = 5.0
_USAGE_CACHE_PRUNE_SIZE = 4096


def _wall_clock() -> datetime:
    return datetime.now(timezone.utc)


def _monotonic() -> float:
    return time.monotonic()


def _period_keys(now: datetime) -> Dict[str, str]:
    """與 get_*_usage 的 UTC DATE_TRUNC 期間對應；換日／換月就是新 key，不沿用舊值。"""
    utc = now.astimezone(timezone.utc)
    return {"monthly": utc.strftime("%Y-%m"), "daily": utc.strftime("%Y-%m-%d")}


class _UsageCache:
    """
    Per-process 的 token 用量快取，key = (user_id, 'monthly'|'daily', 期間)。

    只快取用量，不快取 quota 限額，也不快取「是否超額」的判斷：限額每次照查，
    已超額的使用者在快取命中時一樣被擋。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[Tuple[int, str, str], Tuple[float, int]] = {}
        # 每次 record／invalidate 都遞增；讀 DB 期間若有變動，讀到的舊值不寫回
        self._generations: Dict[int, int] = {}

    def get(self, user_id: int, kind: str, period: str) -> Optional[int]:
        with self._lock:
            key = (user_id, kind, period)
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, used = entry
            if _monotonic() >= expires_at:
                del self._entries[key]
                return None
            return used

    def generation(self, user_id: int) -> int:
        with self._lock:
            return self._generations.get(user_id, 0)

    def store(
        self, user_id: int, kind: str, period: str, used: int, generation: int
    ) -> None:
        with self._lock:
            if self._generations.get(user_id, 0) != generation:
                return
            now = _monotonic()
            if len(self._entries) >= _USAGE_CACHE_PRUNE_SIZE:
                expired = [k for k, (exp, _) in self._entries.items() if now >= exp]
                for key in expired:
                    del self._entries[key]
            self._entries[(user_id, kind, period)] = (
                now + QUOTA_USAGE_CACHE_TTL_SECONDS,
                used,
            )

    def add(self, user_id: int, tokens: int) -> None:
        with self._lock:
            self._generations[user_id] = self._generations.get(user_id, 0) + 1
            for key, (expires_at, used) in list(self._entries.items()):
                if key[0] == user_id:
                    self._entries[key] = (expires_at, used + tokens)

    def invalidate(self, user_id: int) -> None:
        with self._lock:
            self._generations[user_id] = self._generations.get(user_id, 0) + 1
            for key in [k for k in self._entries if k[0] == user_id]:
                del self._entries[key]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._generations.clear()


_usage_cache = _UsageCache()


def reset_usage_cache() -> None:
    """清空用量快取（測試隔離用）。"""
    _usage_cache.clear()


def record_usage(user_id: Optional[int], tokens: Optional[int]) -> None:
    """
    本程序剛寫入（或即將 commit）的用量立即加進快取，下一次檢查不必等 TTL。
    只加到已存在的期間項目；沒有快取的期間下次會從 DB 讀，DB 已含這筆。
    """
    if user_id is None or not tokens or tokens <= 0:
        return
    _usage_cache.add(int(user_id), int(tokens))


def invalidate_usage(user_id: Optional[int]) -> None:
    """用量寫入失敗等狀態不明時丟掉快取，下一次檢查回 DB。"""
    if user_id is None:
        return
    _usage_cache.invalidate(int(user_id))


class QuotaExceededError(Exception):
    def __init__(self, kind: str, used: int, limit: int):
        self.kind = kind  # "monthly" | "daily"
        self.used = used
        self.limit = limit
        super().__init__(f"{kind} quota exceeded: {used}/{limit} tokens")


def get_monthly_usage(db: Session, user_id: int) -> int:
    """當月已使用 token 數（來自 ai_query_logs）。"""
    row = db.execute(
        text(
            """
            SELECT COALESCE(SUM(total_tokens), 0) AS used
            FROM ai_query_logs
            WHERE user_id = :user_id
              AND DATE_TRUNC('month', created_at AT TIME ZONE 'UTC')
                  = DATE_TRUNC('month', statement_timestamp() AT TIME ZONE 'UTC')
            """
        ),
        {"user_id": user_id},
    ).fetchone()
    return int(row.used) if row else 0


def get_daily_usage(db: Session, user_id: int) -> int:
    """今日已使用 token 數（來自 ai_query_logs）。"""
    row = db.execute(
        text(
            """
            SELECT COALESCE(SUM(total_tokens), 0) AS used
            FROM ai_query_logs
            WHERE user_id = :user_id
              AND DATE_TRUNC('day', created_at AT TIME ZONE 'UTC')
                  = DATE_TRUNC('day', statement_timestamp() AT TIME ZONE 'UTC')
            """
        ),
        {"user_id": user_id},
    ).fetchone()
    return int(row.used) if row else 0


def get_monthly_usage_for_users(db: Session, user_ids: List[int]) -> Dict[int, int]:
    """
    多位使用者的當月 token 用量，一次查詢（admin 列表用，避免 N+1，#125）。
    月份判斷與 get_monthly_usage 相同（statement_timestamp），避免兩處算法分歧（#240）。
    """
    if not user_ids:
        return {}
    rows = db.execute(
        text(
            """
            SELECT user_id, COALESCE(SUM(total_tokens), 0) AS used
            FROM ai_query_logs
            WHERE user_id IN :user_ids
              AND DATE_TRUNC('month', created_at AT TIME ZONE 'UTC')
                  = DATE_TRUNC('month', statement_timestamp() AT TIME ZONE 'UTC')
            GROUP BY user_id
            """
        ).bindparams(bindparam("user_ids", expanding=True)),
        {"user_ids": list(user_ids)},
    ).fetchall()
    usage = {uid: 0 for uid in user_ids}
    for row in rows:
        usage[row.user_id] = int(row.used)
    return usage


def get_user_quotas(db: Session, user_ids: List[int]) -> Dict[int, UserTokenQuota]:
    """多位使用者的永久預設 quota（quota_month IS NULL），一次查詢。"""
    if not user_ids:
        return {}
    rows = (
        db.query(UserTokenQuota)
        .filter(
            UserTokenQuota.user_id.in_(user_ids),
            UserTokenQuota.quota_month.is_(None),
        )
        .all()
    )
    return {q.user_id: q for q in rows}


def get_user_quota(db: Session, user_id: int) -> Optional[UserTokenQuota]:
    """取得使用者的永久預設 quota（quota_month IS NULL）。"""
    return (
        db.query(UserTokenQuota)
        .filter(
            UserTokenQuota.user_id == user_id,
            UserTokenQuota.quota_month.is_(None),
        )
        .first()
    )


def seed_admin_quotas(db: Session) -> None:
    """
    為所有 admin / superadmin 使用者補建預設 quota（冪等）。
    已有 quota_month IS NULL 記錄者跳過，不覆蓋既有設定。
    """
    from src.models.Role import Role  # noqa: PLC0415
    from src.models.User import User  # noqa: PLC0415

    admin_roles = db.query(Role).filter(Role.name.in_(["admin", "superadmin"])).all()
    role_ids = [r.id for r in admin_roles]
    if not role_ids:
        return

    admin_users = db.query(User).filter(User.role_id.in_(role_ids)).all()
    created = 0
    for user in admin_users:
        exists = (
            db.query(UserTokenQuota)
            .filter(
                UserTokenQuota.user_id == user.id,
                UserTokenQuota.quota_month.is_(None),
            )
            .first()
        )
        if exists:
            continue
        db.add(
            UserTokenQuota(
                user_id=user.id,
                monthly_token_limit=DEFAULT_ADMIN_MONTHLY_TOKEN_LIMIT,
            )
        )
        created += 1

    if created:
        db.commit()
        logger.info(
            f"[seed_admin_quotas] 建立 {created} 筆 admin quota (月限 {DEFAULT_ADMIN_MONTHLY_TOKEN_LIMIT:,} tokens)"
        )


def _cached_usage(
    db: Session,
    user_id: int,
    kind: str,
    period: str,
    load: Callable[[Session, int], int],
) -> int:
    cached = _usage_cache.get(user_id, kind, period)
    if cached is not None:
        return cached
    generation = _usage_cache.generation(user_id)
    used = load(db, user_id)
    _usage_cache.store(user_id, kind, period, used, generation)
    return used


def check_user_quota(db: Session, user_id: int) -> None:
    """
    檢查使用者是否超過 token quota。
    月／日用量走 per-process 短 TTL 快取（#127）：本程序記錄的用量立即反映，
    其他 worker 的用量最多晚 QUOTA_USAGE_CACHE_TTL_SECONDS 秒；限額每次照查。
    - 無設定 quota → 直接 return（不限制）
    - 月用量 >= monthly_token_limit → raise QuotaExceededError("monthly", ...)
    - daily_token_limit 不為 NULL 且 日用量 >= limit → raise QuotaExceededError("daily", ...)
    """
    quota = get_user_quota(db, user_id)
    if quota is None:
        return  # 未設定 quota = 不限制

    periods = _period_keys(_wall_clock())
    monthly_used = _cached_usage(
        db, user_id, "monthly", periods["monthly"], get_monthly_usage
    )
    if monthly_used >= quota.monthly_token_limit:
        raise QuotaExceededError("monthly", monthly_used, quota.monthly_token_limit)

    if quota.daily_token_limit is not None:
        daily_used = _cached_usage(
            db, user_id, "daily", periods["daily"], get_daily_usage
        )
        if daily_used >= quota.daily_token_limit:
            raise QuotaExceededError("daily", daily_used, quota.daily_token_limit)
