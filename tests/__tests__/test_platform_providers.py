"""Retired providers cannot be restored via stale settings or organization keys."""

from unittest.mock import patch

import pytest
from pydantic_settings import BaseSettings

from src import config
from src.config import Settings


@pytest.fixture(autouse=True)
def isolate_implicit_dotenv(monkeypatch):
    """Nested settings otherwise read checkout dotenv despite the outer override."""
    for model in vars(config).values():
        if (
            isinstance(model, type)
            and issubclass(model, BaseSettings)
            and model.__module__ == config.__name__
        ):
            monkeypatch.setitem(model.model_config, "env_file", None)


@pytest.mark.parametrize("provider", ["groq", "cerebras", "ollama_cloud", "ollama"])
def test_stale_environment_cannot_restore_platform_provider(provider):
    env = {
        f"LLM_BACKEND__{provider.upper()}__API_KEY": "test-only",
        "INSIGHT__LLM_BACKEND": provider,
    }
    with patch.dict("os.environ", env, clear=True):
        settings = Settings(
            _env_file=None,
            jwt_security="synthetic-jwt-115-for-model-tests",
            api_secret_key="synthetic-api-115-for-model-tests",
        )
    assert set(settings.llm_backend) == {
        "openai",
        "anthropic",
        "gemini",
        "cloudflare",
        "nvidia",
        "openrouter",
    }
    assert settings.insight.llm_backend == "cloudflare"


@pytest.mark.parametrize("provider", ["groq", "cerebras", "ollama_cloud", "ollama"])
def test_retired_provider_rejected_for_organization_and_platform(provider):
    from src.services.llm.client import LLMClient

    with patch.dict("os.environ", {}, clear=True):
        settings = Settings(
            _env_file=None,
            jwt_security="synthetic-jwt-115-for-model-tests",
            api_secret_key="synthetic-api-115-for-model-tests",
        )
    with pytest.raises(ValueError):
        LLMClient(settings, provider)
    with pytest.raises(ValueError, match="不支援"):
        LLMClient.with_credentials(settings, provider, "own-key")
