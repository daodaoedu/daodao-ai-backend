import inspect
import time
from functools import wraps
from typing import Any, Callable, Coroutine, Dict

from fastapi import HTTPException
from starlette.responses import JSONResponse

from src.logger import AppLogger
from src.schemas.api_response import (
    APIResponse,
    build_error_response,
    build_success_response,
)

logger = AppLogger(__name__).get_logger()

INTERNAL_ERROR_MESSAGE = "發生未預期的錯誤，請稍後再試。"


def api_response_decorator(func: Callable[..., Coroutine[Any, Any, Any]]):
    """統一 API 回傳格式的裝飾器"""

    @wraps(func)
    async def wrapper(*args, **kwargs) -> Dict | JSONResponse:
        start_time = time.time()

        try:
            # 判斷函數是否為 coroutine
            if inspect.iscoroutinefunction(func):
                result = await func(*args, **kwargs)
            else:
                result = func(*args, **kwargs)
            processing_time = int((time.time() - start_time) * 1000)  # ms

            # case 1: 已經是 APIResponse
            if isinstance(result, APIResponse):
                return result.model_dump()

            # case 2: 已經是完整的 response 格式
            # if isinstance(result, dict) and "success" in result:
            #     return result

            # # case 3: 一般 dict（自動 merge 成完整結構）
            # if isinstance(result, dict):
            #     merged_data = {
            #         "success": True,
            #         "code": "SUCCESS",
            #         "message": "ok",
            #         "processing_time": processing_time,
            #         **result  # 直接展開原本 dict（例如 data、pagination、cache_hit）
            #     }
            #     return merged_data

            # case 4: 其他型別（list, str, obj...）
            return build_success_response(
                data=result["data"],
                pagination=result["pagination"],
                cache_hit=result["cache_hit"],
                processing_time=processing_time,
            )

        except HTTPException as e:
            return JSONResponse(
                status_code=e.status_code,
                headers=e.headers,
                content=build_error_response(
                    code="HTTP_ERROR",
                    message=e.detail,
                    details={"status_code": e.status_code},
                ),
            )
        except Exception:  # pylint: disable=broad-exception-caught
            # 例外內容（DB schema、LLM 供應商錯誤）只寫 server log，不回給呼叫端（#139）
            logger.exception(f"Unhandled exception in {func.__qualname__}")
            return build_error_response(
                code="INTERNAL_ERROR",
                message=INTERNAL_ERROR_MESSAGE,
            )

    return wrapper
