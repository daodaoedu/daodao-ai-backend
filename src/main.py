from contextlib import asynccontextmanager
from fastapi import FastAPI
from sqlalchemy.orm import configure_mappers

# from starlette.concurrency import run_in_threadpool

from src.config import get_settings
from src.db.factory import make_database
from src.dependencies import get_auth_cookie_name
from src.logger import AppLogger
from src.middleware.middleware import setup_middlewares
from src.routers import (
    cohort_summary,
    encouragement,
    feed,
    insight,
    ping,
    recommendation,
    users,
)
from src.routers.admin import router as admin_router
from src.services.cache.factory import make_cache_client
from src.services.admin.llm_model_service import seed_llm_models
from src.services.admin.prompt_service import seed_default_prompts
from src.services.quota_service import seed_admin_quotas
from src.services.insight.insight_scheduler import InsightScheduler

configure_mappers()


# from src.services.clickhouse.factory import make_clickhouse_client
# from src.services.llm.factory import make_llm_client
# from src.services.qdrant.factory import make_qdrant_client

logger = AppLogger(__name__).get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan for the API.
    # 啟動前
    yield
    # 關閉前

    """
    logger.info("Starting daodao ai backend API...")
    # AUTH_COOKIE_NAME 設錯時在啟動就失敗，不要等到每個需登入請求才回 500（daodaoedu/daodao#526）
    get_auth_cookie_name()
    logger.info("API ready")

    settings = get_settings()
    app.state.settings = settings

    app.state.database = make_database()

    # qdrant_client = make_qdrant_client()
    # app.state.qdrant_client = qdrant_client

    # clickhouse_client = make_clickhouse_client()
    # app.state.clickhouse_client = clickhouse_client

    # llm_client = make_llm_client()
    # app.state.llm_client = llm_client

    cache_client = make_cache_client(settings)
    app.state.cache_client = cache_client

    # 啟動時檢查 Redis
    if not cache_client.check_redis_health():
        raise RuntimeError("Redis service is unavailable. App startup aborted!")

    # logger.info("🚀 startup_event triggered")
    # await run_in_threadpool(app.state.qdrant_client.create_collection)
    logger.info("✅ daodao_collection ready")

    # 啟動時 seed system prompts + llm models + admin quotas（冪等）
    with app.state.database.get_session() as db:
        seed_default_prompts(db)
        await seed_llm_models(db, settings, cache=app.state.cache_client)
        seed_admin_quotas(db)

    # 啟動精選洞察排程（LLM backend 未設定時跳過，不影響主服務）
    try:
        insight_scheduler = InsightScheduler(
            settings, app.state.database, app.state.cache_client
        )
        insight_scheduler.start()
        app.state.insight_scheduler = insight_scheduler
    except (ValueError, RuntimeError) as exc:
        logger.warning(f"InsightScheduler 啟動失敗，已跳過: {exc}")
        app.state.insight_scheduler = None

    yield

    # Cleanup
    if app.state.insight_scheduler:
        app.state.insight_scheduler.stop()
    # database.teardown()
    logger.info("API shutdown complete")


def _build_servers(environment: str) -> list:
    server_config = {
        "production": [{"url": "https://ai.daodao.so", "description": "Production"}],
        "development": [
            {"url": "http://127.0.0.1:8002", "description": "Local Development"},
            {"url": "https://ai-dev.daodao.so", "description": "Development"},
        ],
    }
    # 若找不到對應的環境設定，預設回傳 development 的設定
    return server_config.get(environment, server_config["development"])


_settings = get_settings()

_is_production = _settings.environment == "production"

app = FastAPI(
    title="DAODAO AI backend API",
    version="1.0.0",
    debug=_settings.debug,
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
    servers=_build_servers(_settings.environment),
    lifespan=lifespan,
)

setup_middlewares(app)


# app.include_router(feedback.router, prefix="/api", tags=["feedback"])
# app.include_router(resource.router, prefix="/api", tags=["resource"])
app.include_router(recommendation.router, prefix="/api", tags=["recommendation"])
app.include_router(users.router, prefix="/api", tags=["users"])
app.include_router(feed.router, prefix="/api", tags=["feed"])
app.include_router(insight.router, prefix="/api", tags=["insights"])
app.include_router(encouragement.router, prefix="/api", tags=["encouragement"])
app.include_router(cohort_summary.router, prefix="/api", tags=["cohort-summary"])

app.include_router(ping.router, prefix="/api", tags=["Health"])
app.include_router(admin_router, prefix="/api", tags=["admin"])


@app.get("/")
async def root():
    return {"message": "Welcome to daodao AI backend API application!"}
