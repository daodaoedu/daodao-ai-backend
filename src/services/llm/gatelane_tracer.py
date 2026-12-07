"""
Gatelane tracing — 每次 LLM 呼叫送一筆 trace＋generation 到 gatelane（Langfuse 相容的 ingestion API）。

- 未設定 GATELANE_HOST／GATELANE_PUBLIC_KEY／GATELANE_SECRET_KEY 時不做任何事
- 背景送出，失敗只記 log，不影響 LLM 呼叫
- 預設不送 prompt／output 原文（與 AIQueryLog 只記字數一致）；
  GATELANE_CAPTURE_CONTENT=true 才送，且截斷到 MAX_CONTENT_CHARS
"""

import asyncio
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, Optional, Set

import httpx
from pydantic_settings import SettingsConfigDict

from src.config import _ENV, _ENV_FILE, ENV_FILE_PATH, BaseConfigSettings
from src.logger import AppLogger

logger = AppLogger(__name__).get_logger()

MAX_CONTENT_CHARS = 20_000
_TIMEOUT = httpx.Timeout(5.0)
_pending: Set[asyncio.Task] = set()


class GatelaneSettings(BaseConfigSettings):
    model_config = SettingsConfigDict(
        env_file=[_ENV_FILE, ".env", str(ENV_FILE_PATH)],
        env_prefix="GATELANE_",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    host: str = ""
    public_key: str = ""
    secret_key: str = ""
    capture_content: bool = False

    @property
    def enabled(self) -> bool:
        return bool(self.host and self.public_key and self.secret_key)


@lru_cache(maxsize=1)
def get_gatelane_settings() -> GatelaneSettings:
    return GatelaneSettings()


def _iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    )


def _clip(text: str) -> str:
    return text if len(text) <= MAX_CONTENT_CHARS else text[:MAX_CONTENT_CHARS] + "…"


def build_batch(  # pylint: disable=too-many-arguments,too-many-locals
    *,
    context: str,
    user_id: Optional[str],
    backend_name: str,
    model_name: Optional[str],
    usage: Dict[str, Any],
    cost: float,
    start_ts: float,
    end_ts: float,
    status: str,
    error_type: Optional[str],
    prompt: str,
    output: str,
    environment: str,
    capture_content: bool,
) -> Dict[str, Any]:
    """組出 ingestion batch（純函式，方便測試）。"""
    trace_id = str(uuid.uuid4())
    start, end = _iso(start_ts), _iso(end_ts)
    input_tokens = int(usage.get("input_tokens", 0) or 0)
    output_tokens = int(usage.get("output_tokens", 0) or 0)
    metadata = {
        "backend": backend_name,
        "prompt_chars": len(prompt),
        "output_chars": len(output),
        "finish_reason": usage.get("finish_reason"),
    }
    content_in = _clip(prompt) if capture_content else None
    content_out = _clip(output) if capture_content else None
    trace_body: Dict[str, Any] = {
        "id": trace_id,
        "name": context,
        "timestamp": start,
        "environment": environment,
        "metadata": metadata,
        "tags": [context, backend_name],
    }
    if user_id is not None:
        trace_body["userId"] = str(user_id)
    if capture_content:
        trace_body["input"] = content_in
        trace_body["output"] = content_out
    generation: Dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "traceId": trace_id,
        "name": f"{context}.generate",
        "startTime": start,
        "endTime": end,
        "model": model_name or backend_name,
        "usage": {"input": input_tokens, "output": output_tokens, "unit": "TOKENS"},
        "environment": environment,
        "metadata": metadata,
        "level": "ERROR" if status != "success" else "DEFAULT",
    }
    if cost and cost > 0:
        # backend 不知道價格時回 0：不送，讓 gatelane 依模型價格推算
        generation["costDetails"] = {"total": float(cost)}
    if error_type:
        # 只送例外型別，不送訊息（訊息可能含金鑰或使用者內容）
        generation["statusMessage"] = error_type
    if capture_content:
        generation["input"] = content_in
        generation["output"] = content_out
    return {
        "batch": [
            {
                "id": str(uuid.uuid4()),
                "type": "trace-create",
                "timestamp": start,
                "body": trace_body,
            },
            {
                "id": str(uuid.uuid4()),
                "type": "generation-create",
                "timestamp": start,
                "body": generation,
            },
        ]
    }


async def _post(settings: GatelaneSettings, payload: Dict[str, Any]) -> None:
    url = settings.host.rstrip("/") + "/api/public/ingestion"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            res = await client.post(
                url, json=payload, auth=(settings.public_key, settings.secret_key)
            )
        if res.status_code >= 300 and res.status_code != 207:
            logger.warning(f"[gatelane] ingestion 回應 {res.status_code}")
        elif res.status_code == 207 and res.json().get("errors"):
            logger.warning(
                f"[gatelane] ingestion 部分失敗: {len(res.json()['errors'])} 筆"
            )
    # tracing 失敗不可影響呼叫者
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        logger.warning(f"[gatelane] ingestion 失敗: {type(exc).__name__}")


def trace_generation(**kwargs: Any) -> None:
    """背景送出一次 LLM 呼叫；未設定或沒有 event loop 時直接略過。"""
    try:
        settings = get_gatelane_settings()
        if not settings.enabled:
            return
        loop = asyncio.get_running_loop()
        payload = build_batch(
            environment=_ENV,
            capture_content=settings.capture_content,
            **kwargs,
        )
        task = loop.create_task(_post(settings, payload))
        _pending.add(task)
        task.add_done_callback(_pending.discard)
    except RuntimeError:
        return  # 沒有執行中的 event loop
    # tracing 失敗不可影響呼叫者
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        logger.warning(f"[gatelane] 組 trace 失敗: {type(exc).__name__}")


async def flush(timeout: float = 5.0) -> None:
    """等背景送出完成（關機或測試用）。"""
    if _pending:
        await asyncio.wait(list(_pending), timeout=timeout)
