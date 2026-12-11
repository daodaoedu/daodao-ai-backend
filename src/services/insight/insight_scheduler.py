import redis
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from redis.exceptions import LockError

from src.config import DECOMMISSIONED_MODELS, Settings
from src.db.interface_db import BaseDatabase
from src.logger import AppLogger
from src.models.AIServiceConfig import AIServiceConfig
from src.models.LLMModel import LLMModel
from src.services.cache.client import CacheClient
from src.services.insight import insight_service
from src.services.llm.base import describe_provider_error
from src.services.llm.client import LLMClient
from src.services.llm.logging_client import LoggingLLMClient

logger = AppLogger(__name__).get_logger()

RUN_LOCK_KEY = "insight:scheduler:run-lock"
# 鎖的存活上限：要比一次完整執行長，又要在持有的 process crash 後於下次排程（預設每日）前過期
RUN_LOCK_TTL_SECONDS = 6 * 60 * 60

# 供應商回這些錯誤碼代表模型已不存在／已下架，重試同一模型不會成功
_MODEL_UNAVAILABLE_CODES = frozenset({"model_not_found", "model_decommissioned"})


def _is_model_unavailable(exc: BaseException) -> bool:
    """404 或 model_not_found／model_decommissioned：模型本身不能用，不是暫時性錯誤（429、逾時）"""
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 404:
        return True
    return getattr(exc, "code", None) in _MODEL_UNAVAILABLE_CODES


def _generate_kwargs(config: AIServiceConfig) -> dict:
    """ai_service_configs 的生成參數；None 表示用 backend 預設值"""
    kwargs: dict = {}
    if config.max_tokens is not None:
        kwargs["max_tokens"] = int(config.max_tokens)
    if config.temperature is not None:
        kwargs["temperature"] = float(config.temperature)
    if config.top_p is not None:
        kwargs["top_p"] = float(config.top_p)
    if config.top_k is not None:
        kwargs["top_k"] = int(config.top_k)
    return kwargs


class InsightScheduler:
    """
    APScheduler 排程：每日 01:00（可設定）自動為
    status='completed' 且尚無洞察的 Practice 生成個人成長洞察。
    模型與生成參數優先從 ai_service_configs（service='insight', is_active=True）讀取，
    若無設定則 fallback 至 settings.insight.llm_backend。
    DB 設定的模型在 DECOMMISSIONED_MODELS 裡，或執行中回 404／model_not_found 時，
    本次排程也改用 settings.insight.llm_backend（限流等暫時性錯誤不切換）。
    """

    def __init__(
        self, settings: Settings, database: BaseDatabase, cache_client: CacheClient
    ):
        self._settings = settings
        self._database = database
        self._cache = cache_client
        self._scheduler = AsyncIOScheduler()

    def start(self) -> None:
        cron = self._settings.insight.schedule_cron
        trigger = CronTrigger.from_crontab(cron, timezone="UTC")
        self._scheduler.add_job(
            self._run_job,
            trigger=trigger,
            id="generate_practice_insights",
            replace_existing=True,
            misfire_grace_time=3600,  # 若錯過最多補跑 1 小時內
        )
        self._scheduler.start()
        logger.info(f"[InsightScheduler] 已啟動，排程: {cron}")

    def stop(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            logger.info("[InsightScheduler] 已停止")

    def _build_fallback_client(self) -> LLMClient:
        return LLMClient(self._settings, self._settings.insight.llm_backend)

    def _logging_client(
        self, llm_client: LLMClient, service_config_id: int | None
    ) -> LoggingLLMClient:
        return LoggingLLMClient(
            llm_client=llm_client,
            db_session_factory=self._database.get_session,
            context="insight",
            user_id=None,
            service_config_id=service_config_id,
        )

    def _is_fallback_backend(self, model: LLMModel) -> bool:
        """DB 設定的模型就是 fallback 會用的那一個時，改用 fallback 沒有意義"""
        backend = self._settings.insight.llm_backend
        fallback_cfg = self._settings.llm_backend.get(backend)
        return model.provider == backend and (
            fallback_cfg is None or fallback_cfg.model == model.model_name
        )

    async def _run_job(self) -> None:
        """
        每個 uvicorn worker 都有自己的 scheduler，同一時間點會各觸發一次。
        用 Redis 鎖讓同一時間只有一個 process 真正執行，其餘直接跳過。
        Redis 不可用時選擇跳過本次（寧可晚一天產生，也不要重複呼叫 LLM、覆寫洞察）；
        待處理條件是 insight IS NULL，下一次排程會補上。
        """
        try:
            lock = self._cache.try_acquire_lock(
                RUN_LOCK_KEY, timeout=RUN_LOCK_TTL_SECONDS
            )
        except redis.RedisError as exc:
            logger.error(
                f"[InsightScheduler] 無法連線 Redis 取得執行鎖，本次任務跳過: {type(exc).__name__}"
            )
            return
        if lock is None:
            logger.info("[InsightScheduler] 其他 worker 正在執行洞察生成任務，本次跳過")
            return

        try:
            await self._generate_pending_insights()
        finally:
            try:
                lock.release()
            except (LockError, redis.RedisError) as exc:
                # 鎖已過期或 Redis 暫時斷線：TTL 到期後會自動釋放
                logger.warning(
                    f"[InsightScheduler] 釋放執行鎖失敗（將由 TTL 自動過期）: {type(exc).__name__}"
                )

    async def _generate_pending_insights(self) -> None:
        logger.info("[InsightScheduler] 開始執行洞察生成任務")
        total = 0
        failed = 0

        # DB 設定的模型在執行中回報「模型不存在」時，可否改用 settings 的 fallback backend
        can_fallback = False

        with self._database.get_session() as db:
            # 1. 優先從 ai_service_configs 讀取 active 設定
            config = (
                db.query(AIServiceConfig)
                .filter(
                    AIServiceConfig.service == "insight",
                    AIServiceConfig.is_active.is_(True),
                )
                .first()
            )

            if config is not None:
                model = db.get(LLMModel, config.model_id)
                if model is None:
                    logger.error(
                        f"[InsightScheduler] ai_service_configs.model_id={config.model_id} 不存在，跳過"
                    )
                    return
                retired = (model.provider, model.model_name) in DECOMMISSIONED_MODELS
                try:
                    if retired:
                        # 已知下架的模型呼叫必定失敗（dev 曾每天 57～76 筆 404），直接走 fallback
                        raise RuntimeError(
                            f"{model.provider}/{model.model_name} 已被供應商下架，"
                            "請到 admin 把 ai_service_configs 改成可用模型"
                        )
                    llm_client = LLMClient(self._settings, model.provider)
                    llm_client._backend.config["model"] = model.model_name  # type: ignore[attr-defined]
                    can_fallback = not self._is_fallback_backend(model)
                except Exception as exc:
                    log = logger.error if retired else logger.warning
                    log(
                        f"[InsightScheduler] 從 ai_service_configs 建立 client 失敗: {exc}，使用 fallback"
                    )
                    try:
                        llm_client = self._build_fallback_client()
                    except Exception as fallback_exc:
                        logger.warning(
                            f"[InsightScheduler] fallback 初始化失敗，本次任務跳過: {fallback_exc}"
                        )
                        return

                generate_kwargs = _generate_kwargs(config)
                system_prompt_id = config.system_prompt_id
                logger.info(
                    f"[InsightScheduler] 使用 ai_service_configs id={config.id} "
                    f"model={model.provider}/{model.model_name} kwargs={generate_kwargs}"
                )
            else:
                # Fallback：使用 settings 中的 llm_backend
                try:
                    llm_client = self._build_fallback_client()
                except Exception as exc:
                    logger.warning(
                        f"[InsightScheduler] LLM client 初始化失敗，本次任務跳過: {exc}"
                    )
                    return
                generate_kwargs = {}
                system_prompt_id = None
                logger.info(
                    "[InsightScheduler] 無 ai_service_configs，使用 settings 預設"
                )

            practices = insight_service.get_pending_practices(db)
            logger.info(f"[InsightScheduler] 待處理 Practice 數量: {len(practices)}")

            logging_client = self._logging_client(
                llm_client, config.id if config is not None else None
            )

            for practice in practices:
                try:
                    try:
                        result = await insight_service.generate_for_practice(
                            db,
                            logging_client,
                            practice,
                            system_prompt_id=system_prompt_id,
                            **generate_kwargs,
                        )
                    except Exception as exc:
                        if not (can_fallback and _is_model_unavailable(exc)):
                            raise
                        # 模型已下架／不存在：本次排程其餘 practice 都改用 fallback，不再重打壞模型
                        can_fallback = False
                        logger.error(
                            f"[InsightScheduler] ai_service_configs id={config.id} 的模型無法使用"
                            f"（{describe_provider_error(exc)}），本次改用 "
                            f"{self._settings.insight.llm_backend}；請到 admin 更新設定"
                        )
                        logging_client = self._logging_client(
                            self._build_fallback_client(), None
                        )
                        result = await insight_service.generate_for_practice(
                            db,
                            logging_client,
                            practice,
                            system_prompt_id=system_prompt_id,
                            **generate_kwargs,
                        )
                    if result:
                        total += 1
                except Exception as exc:
                    failed += 1
                    logger.error(
                        f"[InsightScheduler] practice_id={practice.id} 失敗: "
                        f"{describe_provider_error(exc)}"
                    )

        logger.info(f"[InsightScheduler] 任務完成 — 成功: {total}, 失敗: {failed}")
