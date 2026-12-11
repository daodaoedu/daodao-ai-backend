from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class PromptParts:
    """
    分開保存「系統指示」與「使用者內容」（#121）。

    system：程式或 DB 管理的指示，不得放任何使用者輸入。
    user：使用者內容（已過 guardrail、已包進資料區塊），以獨立的 user 訊息送出。
    """

    system: str
    user: str


def build_messages(prompt: str, system: Optional[str] = None) -> List[Dict[str, str]]:
    """組 Chat Completions 形式的 messages：system 指示與 user 內容分屬不同 role。"""
    messages: List[Dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return messages


def merge_system_into_prompt(prompt: str, system: Optional[str] = None) -> str:
    """
    給不支援 system 指示的模型用的 fallback：把指示放在前面、使用者內容放在分隔線之後，
    合成單一 user 訊息。這種模型沒有 role 邊界可用，防線只剩呼叫端的 guardrail sanitize
    與 <user_data> 資料區塊聲明，所以呼叫端不可因為改走 system 參數就拿掉那兩層。
    """
    if not system:
        return prompt
    return f"{system}\n\n---\n{prompt}"


def describe_provider_error(exc: BaseException) -> str:
    """
    供 log 使用的供應商錯誤摘要：只留例外類型與 HTTP 狀態碼。
    SDK 的錯誤訊息可能帶 API key 片段或請求內容，不寫進 log（#346）。
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return f"{type(exc).__name__} status={status}"
    return type(exc).__name__


class BaseLLMBackend(ABC):
    """所有 LLM backend 的抽象基底類別"""

    def __init__(self, config: dict):
        self.config = config  # {"url": ..., "model": ..., "api_key": ...}

    @abstractmethod
    async def generate(
        self, prompt: str, system: Optional[str] = None, **kwargs
    ) -> Tuple[str, float, Dict[str, Any], str]:
        """
        呼叫 LLM 生成回應。
        prompt：送進 user 訊息的內容。
        system：系統指示；有給時各 backend 要用供應商的 system 欄位／role 送出，
        不可和 prompt 拼成同一段文字（#121）。不給時維持舊行為（只送 user 訊息）。
        回傳 (output, cost, usage, backend_name)
        """
        raise NotImplementedError

    @abstractmethod
    async def check_health(self) -> bool:
        """
        檢查 LLM backend 是否可用（API Key, URL, 模型權限）。
        """
        raise NotImplementedError

    def _estimate_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def _estimate_token_cost(self, token_count: int, rate_per_1k: float) -> float:
        return round(token_count / 1000 * rate_per_1k, 6)
