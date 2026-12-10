from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from src.dependencies import AdminDep, SessionDep
from src.models.User import User
from src.models.UserTokenQuota import UserTokenQuota
from src.response_template import api_response_decorator
from src.schemas.admin.user_quota import (
    UserQuotaRead,
    UserQuotaUpsert,
    UserWithQuotaRead,
)
from src.services.quota_service import (
    get_monthly_usage,
    get_monthly_usage_for_users,
    get_user_quotas,
)
from src.utils.sql_like import LIKE_ESCAPE, contains_pattern

router = APIRouter()


@router.get("/users")
@api_response_decorator
def list_users_with_quota(
    admin: AdminDep,  # noqa: ARG001
    db: SessionDep,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None, description="搜尋 nickname 或 mongo_id"),
) -> dict:
    """列出所有用戶（含當月 token 使用量與配額）。"""
    query = db.query(User)
    if search:
        # 跳脫 % _，搜尋字串只比對字面值（#116）
        pattern = contains_pattern(search)
        query = query.filter(
            User.nickname.ilike(pattern, escape=LIKE_ESCAPE)
            | User.mongo_id.ilike(pattern, escape=LIKE_ESCAPE)
        )

    total = query.count()
    users = query.order_by(User.id.desc()).offset(offset).limit(limit).all()

    # 配額與用量各一次批次查詢，不逐筆查（#125）
    user_ids = [u.id for u in users]
    quotas = get_user_quotas(db, user_ids)
    usage = get_monthly_usage_for_users(db, user_ids)

    result = []
    for user in users:
        quota = quotas.get(user.id)
        used = usage.get(user.id, 0)
        result.append(
            UserWithQuotaRead(
                id=user.id,
                mongo_id=user.mongo_id,
                nickname=getattr(user, "nickname", None),
                external_id=str(user.external_id) if user.external_id else None,
                role_id=user.role_id,
                current_month_tokens_used=used,
                quota=UserQuotaRead.model_validate(quota) if quota else None,
            ).model_dump()
        )

    return {
        "data": result,
        "pagination": {
            "total_count": total,
            "limit": limit,
            "offset": offset,
            "has_next": (offset + limit) < total,
        },
        "cache_hit": False,
    }


@router.get("/users/{user_id}/quota")
@api_response_decorator
def get_user_quota(
    user_id: int,
    admin: AdminDep,  # noqa: ARG001
    db: SessionDep,
) -> dict:
    """取得用戶的配額設定與當月使用量。"""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail=f"User {user_id} not found")

    quota = (
        db.query(UserTokenQuota)
        .filter(UserTokenQuota.user_id == user_id, UserTokenQuota.quota_month.is_(None))
        .first()
    )
    used = get_monthly_usage(db, user_id)

    return {
        "data": {
            "user_id": user_id,
            "current_month_tokens_used": used,
            "quota": (
                UserQuotaRead.model_validate(quota).model_dump() if quota else None
            ),
        },
        "pagination": None,
        "cache_hit": False,
    }


@router.put("/users/{user_id}/quota")
@api_response_decorator
def upsert_user_quota(
    user_id: int,
    body: UserQuotaUpsert,
    admin: AdminDep,  # noqa: ARG001
    db: SessionDep,
) -> dict:
    """設定（upsert）用戶 token 配額。"""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail=f"User {user_id} not found")

    quota = (
        db.query(UserTokenQuota)
        .filter(
            UserTokenQuota.user_id == user_id,
            UserTokenQuota.quota_month == body.quota_month,
        )
        .first()
    )

    if quota:
        quota.monthly_token_limit = body.monthly_token_limit
    else:
        quota = UserTokenQuota(
            user_id=user_id,
            monthly_token_limit=body.monthly_token_limit,
            quota_month=body.quota_month,
        )
        db.add(quota)
    # daily_token_limit 在 DB 是 NOT NULL：沒給值時更新保留原值、新建用模型預設（100000）
    if body.daily_token_limit is not None:
        quota.daily_token_limit = body.daily_token_limit

    db.commit()
    db.refresh(quota)
    return {
        "data": UserQuotaRead.model_validate(quota).model_dump(),
        "pagination": None,
        "cache_hit": False,
    }
