from typing import Any, Dict, Optional, Tuple

from google import genai
from google.genai import types as genai_types

from src.logger import AppLogger
from src.services.llm.base import (
    BaseLLMBackend,
    describe_provider_error,
    merge_system_into_prompt,
)

logger = AppLogger(__name__).get_logger()


class GeminiBackend(BaseLLMBackend):
    """Google Gemini backend（google-genai SDK）"""

    def __init__(self, config: dict):
        super().__init__(config)
        self._client = genai.Client(
            api_key=config.get("api_key"),
            http_options={"timeout": 120000},
        )

    async def generate(
        self, prompt: str, system: Optional[str] = None, **kwargs
    ) -> Tuple[str, float, Dict[str, Any], str]:
        gen_config: dict = {}
        if system:
            if self._supports_system_instruction():
                # system 指示走 system_instruction，contents 只放使用者內容（#121）
                gen_config["system_instruction"] = system
            else:
                # Gemini API 上的 Gemma 模型會拒絕 system_instruction
                # （"Developer instruction is not enabled"），只能合成單一 user 訊息；
                # 這條路徑沒有 role 邊界，靠呼叫端的 guardrail 與 <user_data> 區塊兜底
                prompt = merge_system_into_prompt(prompt, system)
        if kwargs.get("max_tokens") is not None:
            gen_config["max_output_tokens"] = int(kwargs["max_tokens"])
        if kwargs.get("temperature") is not None:
            gen_config["temperature"] = float(kwargs["temperature"])
        if kwargs.get("top_p") is not None:
            gen_config["top_p"] = float(kwargs["top_p"])
        if kwargs.get("top_k") is not None:
            gen_config["top_k"] = int(kwargs["top_k"])
        try:
            # 修正：google-genai SDK 的異步調用方式
            response = await self._client.aio.models.generate_content(
                model=self.config["model"],
                contents=prompt,
                config=(
                    genai_types.GenerateContentConfig(**gen_config)
                    if gen_config
                    else None
                ),
            )
            output = response.text or "未提供回應"
            meta = response.usage_metadata
            try:
                input_tokens = int(meta.prompt_token_count or 0)
                output_tokens = int(meta.candidates_token_count or 0)
            except (TypeError, AttributeError, ValueError):
                input_tokens = 0
                output_tokens = 0
            estimated = self._estimate_tokens(
                prompt + (gen_config.get("system_instruction") or "")
            ) + (output_tokens or 1)
            finish_reason = None
            try:
                if response.candidates:
                    finish_reason = (
                        str(response.candidates[0].finish_reason).split(".")[-1].lower()
                    )
            except Exception:
                pass
            usage_dict = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "estimated_tokens": estimated,
                "finish_reason": finish_reason,
            }
            cost = self._estimate_token_cost(input_tokens + output_tokens, 0.01)
            return output, cost, usage_dict, "gemini"
        except Exception as e:
            logger.error(f"Gemini 呼叫失敗: {describe_provider_error(e)}")
            raise

    def _supports_system_instruction(self) -> bool:
        return not str(self.config.get("model", "")).lower().startswith("gemma")

    async def check_health(self) -> bool:
        try:
            await self._client.aio.models.generate_content(
                model=self.config["model"],
                contents="ping",
                config={"max_output_tokens": 1},
            )
            return True
        except Exception as e:
            logger.warning(f"Gemini 健康檢查失敗: {describe_provider_error(e)}")
            return False
