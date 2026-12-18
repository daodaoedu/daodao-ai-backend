from functools import lru_cache

from src.config import get_settings
from src.services.llm.client import LLMClient


@lru_cache(maxsize=1)
def make_llm_client():
    """
    Create and return a singleton LLM client instance.

    Returns:
        LLMClient: Configured LLM client
    """
    settings = get_settings()
    return LLMClient(settings, "gemini")
