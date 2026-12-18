"""Retired platform models stay in storage for history only."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.models.AIServiceConfig import AIServiceConfig
from src.models.LLMModel import LLMModel
from src.routers.admin import ai_service_configs as configs
from src.routers.admin import llm_models, playground
from src.services.admin.llm_model_service import seed_llm_models
from src.services.admin.model_sync_service import sync_provider_models

RETIRED = ["groq", "ollama", "ollama_cloud", "cerebras"]


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    LLMModel.__table__.create(engine)
    AIServiceConfig.__table__.create(engine)
    with Session(engine) as session:
        for i, provider in enumerate([*RETIRED, "openai"], 1):
            session.add(LLMModel(id=i, provider=provider, model_name="m"))
        session.add(AIServiceConfig(id=1, name="old", service="insight", model_id=1))
        session.commit()
        yield session


@pytest.mark.parametrize("provider", [*RETIRED, " GroQ "])
def test_reject_new_model(provider):
    with pytest.raises(ValidationError):
        llm_models.LLMModelCreate(provider=provider, model_name="test")


@pytest.mark.asyncio
async def test_no_sync_or_reseed(db):
    settings = SimpleNamespace(
        llm_backend={p: SimpleNamespace(model="new") for p in RETIRED}
    )
    for provider in RETIRED:
        with pytest.raises(ValueError, match="不支援"):
            await sync_provider_models(provider, db, None)
    await seed_llm_models(db, settings)
    assert db.query(LLMModel).count() == 5


def test_hide_in_list_and_legacy_cache(db):
    cache = Mock()
    cache.client.get.return_value = None
    for provider in (None, "groq"):
        rows = llm_models.list_llm_models.__wrapped__(None, db, cache, provider, None)[
            "data"
        ]
        assert [r["provider"] for r in rows] == ([] if provider else ["openai"])
    cache.client.get.return_value = json.dumps(
        [{"provider": p} for p in [*RETIRED, "openai"]]
    )
    assert llm_models.list_llm_models.__wrapped__(None, db, cache, None, None)[
        "data"
    ] == [{"provider": "openai"}]


def test_old_ids_cannot_be_used(db):
    body = playground.PlaygroundChatRequest(model_id=1, message="hi")
    for handler, args in [
        (
            llm_models.update_llm_model.__wrapped__,
            (1, llm_models.LLMModelUpdate(is_active=True), None, db, Mock()),
        ),
        (llm_models.delete_llm_model.__wrapped__, (1, None, db, Mock())),
        (playground._prepare_chat, (body, SimpleNamespace(id=1), db)),
        (
            playground._prepare_insight,
            (playground.PlaygroundInsightRequest(model_id=1, practice_id=12), None, db),
        ),
    ]:
        with pytest.raises(HTTPException) as error:
            handler(*args)
        assert error.value.status_code == 404 and "model" in error.value.detail.lower()
    assert db.get(LLMModel, 1) is not None


def test_old_config_must_switch_before_activation(db):
    update = configs.update_ai_service_config.__wrapped__
    for handler, args in [
        (
            configs.create_ai_service_config.__wrapped__,
            (
                configs.AIServiceConfigCreate(
                    service="insight", name="old", model_id=1
                ),
                None,
                db,
            ),
        ),
        (configs.activate_ai_service_config.__wrapped__, (1, None, db)),
        (update, (1, configs.AIServiceConfigUpdate(is_active=True), None, db)),
        (update, (1, configs.AIServiceConfigUpdate(model_id=2), None, db)),
    ]:
        with pytest.raises(HTTPException) as error:
            handler(*args)
        assert error.value.status_code == 404
    result = update(
        1, configs.AIServiceConfigUpdate(model_id=5, is_active=True), None, db
    )
    assert result["data"]["is_active"] and result["data"]["model_id"] == 5
