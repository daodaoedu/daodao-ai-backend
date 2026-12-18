from fastapi import HTTPException
from sqlalchemy.orm import Session

from src.config import RETIRED_PLATFORM_PROVIDERS
from src.models.LLMModel import LLMModel


def require_platform_model(db: Session, model_id: int) -> LLMModel:
    """Keep retired rows for history, but reject stale IDs in admin actions."""
    model = db.query(LLMModel).filter(LLMModel.id == model_id).first()
    if model is None or model.provider.strip().lower() in RETIRED_PLATFORM_PROVIDERS:
        raise HTTPException(status_code=404, detail=f"LLMModel {model_id} not found")
    return model
