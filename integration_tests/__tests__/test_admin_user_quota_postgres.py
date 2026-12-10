"""Real PostgreSQL regressions for the admin user quota list and LIKE escaping.

- daodao-ai-backend#116 / #179：搜尋字串中的 % _ 只比對字面值，不能變成萬用字元
- daodao-ai-backend#125：列表的配額與當月用量用批次查詢取得，結果與逐筆一致
- daodao-ai-backend#240：列表與單筆用量同一套月份算法

Explicit integration entrypoint: TEST_DATABASE_URL must point to a disposable
loopback PostgreSQL database. Only a random schema is created and removed.
"""

import asyncio
import os
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import Enum as SAEnum
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable

import src.models  # noqa: F401  註冊所有 model，ORM flush 時才找得到 FK 對象
from src.models.AIQueryLog import AIQueryLog
from src.models.Role import Role
from src.models.User import User
from src.routers.admin.user_quotas import (
    get_user_quota,
    list_users_with_quota,
    upsert_user_quota,
)
from src.schemas.admin.user_quota import UserQuotaUpsert
from src.services.quota_service import (
    QuotaExceededError,
    check_user_quota,
    record_usage,
    reset_usage_cache,
    seed_admin_quotas,
)
from src.utils.sql_like import contains_pattern

# daodao-storage schema/733_create_table_user_token_quotas.sql（origin/dev）的欄位與約束；
# FK 到 users 保留，schema 變更時要同步這段。
USER_TOKEN_QUOTAS_STORAGE_DDL = """
CREATE TABLE user_token_quotas (
    id                     SERIAL      PRIMARY KEY,
    user_id                INTEGER     NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    monthly_token_limit    INTEGER     NOT NULL DEFAULT 3000000,
    daily_token_limit      INTEGER     NOT NULL DEFAULT 100000,
    quota_month            INTEGER,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    daily_ai_request_limit INTEGER     NOT NULL DEFAULT 3,
    updated_at             TIMESTAMPTZ,
    CONSTRAINT uq_user_token_quotas_user_month UNIQUE (user_id, quota_month)
);
CREATE UNIQUE INDEX uq_user_token_quotas_user_permanent
    ON user_token_quotas (user_id) WHERE quota_month IS NULL;
"""


@pytest.fixture
def db():
    raw_url = os.environ.get("TEST_DATABASE_URL")
    if not raw_url:
        pytest.fail("TEST_DATABASE_URL is required for admin quota regressions")
    url = make_url(raw_url)
    if url.get_backend_name() != "postgresql" or url.host not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        pytest.fail("Admin quota regressions require loopback PostgreSQL")
    schema = "admin_quota_test_" + uuid4().hex
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(
        url, connect_args={"options": f"-csearch_path={schema} -ctimezone=UTC"}
    )
    try:
        with engine.begin() as connection:
            for table in (Role.__table__, User.__table__):
                for column in table.columns:
                    if isinstance(column.type, SAEnum):
                        column.type.create(connection, checkfirst=True)
                connection.execute(
                    CreateTable(table, include_foreign_key_constraints=[])
                )
            # 真實 schema 以 daodao-storage 為準，不用 ORM 建表：ORM 曾把 daily_token_limit
            # 宣告成 nullable，用 ORM 建表的測試就看不到 NOT NULL 違規（daodao-storage#179）
            connection.execute(text(USER_TOKEN_QUOTAS_STORAGE_DDL))
        AIQueryLog.__table__.create(engine)
        with Session(engine) as session:
            yield _Seeder(session)
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


class _Seeder:
    def __init__(self, session: Session):
        self.session = session

    # 用 SQL 直接寫入：User model 的部分 FK 對象（user_activity_stats）沒有對應 model，ORM flush 會失敗
    def user(self, uid: int, nickname: str) -> None:
        self.session.execute(
            text(
                "INSERT INTO users (id, external_id, mongo_id, nickname, role_id) "
                "VALUES (:id, gen_random_uuid(), :mongo, :nick, 1)"
            ),
            {"id": uid, "mongo": f"m-{uid}", "nick": nickname},
        )

    def quota(self, uid: int, monthly: int) -> None:
        self.session.execute(
            text(
                "INSERT INTO user_token_quotas (user_id, monthly_token_limit) "
                "VALUES (:uid, :monthly)"
            ),
            {"uid": uid, "monthly": monthly},
        )

    def usage(self, uid: int, tokens: int, months_ago: int = 0) -> None:
        self.session.execute(
            text(
                "INSERT INTO ai_query_logs "
                "(request_id, backend, user_id, total_tokens, status, created_at) "
                "VALUES (:rid, 'test', :uid, :tokens, 'success', "
                "now() - make_interval(months => :m))"
            ),
            {"rid": str(uuid4()), "uid": uid, "tokens": tokens, "m": months_ago},
        )


def _list(session, search=None):
    return asyncio.run(
        list_users_with_quota(admin=None, db=session, limit=20, offset=0, search=search)
    )


def _nicknames(response) -> set[str]:
    return {row["nickname"] for row in response["data"]}


def test_percent_and_underscore_search_match_literally(db):
    db.user(1, "alice")
    db.user(2, "100%達標")
    db.user(3, "a_b")
    db.user(4, "axb")

    assert _nicknames(_list(db.session, "%")) == {"100%達標"}
    assert _nicknames(_list(db.session, "a_b")) == {"a_b"}
    assert _nicknames(_list(db.session, "ali")) == {"alice"}


def test_batched_quota_and_usage_match_per_user_values(db):
    for uid, name in ((1, "u1"), (2, "u2"), (3, "u3")):
        db.user(uid, name)
    db.quota(1, 500)
    db.quota(3, 900)
    db.usage(1, 120)
    db.usage(1, 30)
    db.usage(2, 7)
    db.usage(2, 999, months_ago=1)  # 上個月的不算

    rows = {row["id"]: row for row in _list(db.session)["data"]}
    assert rows[1]["current_month_tokens_used"] == 150
    assert rows[2]["current_month_tokens_used"] == 7
    assert rows[3]["current_month_tokens_used"] == 0
    assert rows[1]["quota"]["monthly_token_limit"] == 500
    assert rows[2]["quota"] is None
    assert rows[3]["quota"]["monthly_token_limit"] == 900

    # 單筆端點與列表同一套算法
    for uid in (1, 2, 3):
        single = asyncio.run(get_user_quota(user_id=uid, admin=None, db=db.session))
        assert (
            single["data"]["current_month_tokens_used"]
            == rows[uid]["current_month_tokens_used"]
        )


def test_list_uses_constant_number_of_queries(db):
    for uid in range(1, 21):
        db.user(uid, f"user{uid}")
        db.usage(uid, uid)
    statements: list[str] = []
    engine = db.session.get_bind()

    @event.listens_for(engine, "before_cursor_execute")
    def _count(conn, cursor, statement, *args):  # noqa: ARG001
        statements.append(statement)

    try:
        _list(db.session)
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    # count + users + quotas + usage；不隨筆數成長
    assert len(statements) <= 4


@pytest.mark.parametrize(
    "value, expected",
    [("100%", True), ("abc", False), ("a_c", True), ("abc_", False)],
)
def test_postgres_default_like_escape_matches_escape_helper(db, value, expected):
    """practice 搜尋的 ilike 未寫 ESCAPE 子句，依賴 PostgreSQL 預設以反斜線跳脫"""
    term = "%" if "%" in value else "a_c"
    matched = db.session.execute(
        text("SELECT :value ILIKE :pattern"),
        {"value": value, "pattern": contains_pattern(term)},
    ).scalar()
    assert matched is expected


# --- daodao-storage#179：daily_token_limit 在真實 schema 是 NOT NULL DEFAULT 100000 ---


def _upsert(session, user_id, **body):
    return asyncio.run(
        upsert_user_quota(
            user_id=user_id, body=UserQuotaUpsert(**body), admin=None, db=session
        )
    )


def _stored_limits(session, user_id):
    return session.execute(
        text(
            "SELECT monthly_token_limit, daily_token_limit FROM user_token_quotas "
            "WHERE user_id = :uid AND quota_month IS NULL"
        ),
        {"uid": user_id},
    ).one()


def test_admin_upsert_without_daily_limit_creates_quota_with_storage_default(db):
    db.user(1, "u1")
    db.session.commit()

    response = _upsert(db.session, 1, monthly_token_limit=500)

    assert response["data"]["daily_token_limit"] == 100000
    assert tuple(_stored_limits(db.session, 1)) == (500, 100000)


def test_admin_upsert_with_blank_daily_limit_keeps_existing_daily_limit(db):
    db.user(1, "u1")
    db.session.commit()
    _upsert(db.session, 1, monthly_token_limit=500, daily_token_limit=5000)

    response = _upsert(db.session, 1, monthly_token_limit=800, daily_token_limit=None)

    assert response["data"]["daily_token_limit"] == 5000
    assert tuple(_stored_limits(db.session, 1)) == (800, 5000)


def test_admin_upsert_saves_given_daily_limit(db):
    db.user(1, "u1")
    db.session.commit()

    _upsert(db.session, 1, monthly_token_limit=500, daily_token_limit=7000)

    assert tuple(_stored_limits(db.session, 1)) == (500, 7000)


def test_seed_admin_quotas_creates_rows_on_storage_schema(db):
    db.session.execute(text("INSERT INTO roles (id, name) VALUES (1, 'admin')"))
    db.user(1, "admin-user")
    db.session.commit()

    seed_admin_quotas(db.session)

    assert tuple(_stored_limits(db.session, 1)) == (100000, 100000)


def test_daily_limit_is_enforced_for_every_quota_row(db):
    db.user(1, "u1")
    db.session.execute(
        text(
            "INSERT INTO user_token_quotas (user_id, monthly_token_limit, daily_token_limit) "
            "VALUES (1, 1000, 100)"
        )
    )
    db.usage(1, 99)
    db.session.commit()
    reset_usage_cache()
    check_user_quota(db.session, 1)  # 未達日上限：放行

    db.usage(1, 1)
    db.session.commit()
    record_usage(1, 1)  # 本程序寫入的用量立即進快取（#127），不必等 TTL
    with pytest.raises(QuotaExceededError) as exc:
        check_user_quota(db.session, 1)
    assert (exc.value.kind, exc.value.used, exc.value.limit) == ("daily", 100, 100)


@pytest.mark.parametrize("daily", [0, -1])
def test_admin_upsert_rejects_non_positive_daily_limit(daily):
    with pytest.raises(ValidationError):
        UserQuotaUpsert(monthly_token_limit=500, daily_token_limit=daily)
