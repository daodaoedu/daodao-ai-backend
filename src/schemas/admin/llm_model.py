from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from src.config import RETIRED_PLATFORM_PROVIDERS


class LLMModelCreate(BaseModel):
    provider: str = Field(..., max_length=50)
    model_name: str = Field(..., max_length=200)
    display_name: Optional[str] = Field(None, max_length=200)
    is_active: bool = True
    input_cost_per_1m: Decimal = Decimal("0")
    output_cost_per_1m: Decimal = Decimal("0")
    cached_input_cost_per_1m: Decimal = Decimal("0")
    notes: Optional[str] = None

    @field_validator("provider")
    @classmethod
    def validate_provider(cls, value: str) -> str:
        if value.strip().lower() in RETIRED_PLATFORM_PROVIDERS:
            raise ValueError("此供應商已停用")
        return value


class LLMModelUpdate(BaseModel):
    display_name: Optional[str] = Field(None, max_length=200)
    is_active: Optional[bool] = None
    input_cost_per_1m: Optional[Decimal] = None
    output_cost_per_1m: Optional[Decimal] = None
    cached_input_cost_per_1m: Optional[Decimal] = None
    notes: Optional[str] = None


class LLMModelRead(BaseModel):
    id: int
    provider: str
    model_name: str
    display_name: Optional[str]
    is_active: bool
    input_cost_per_1m: Decimal
    output_cost_per_1m: Decimal
    cached_input_cost_per_1m: Decimal
    notes: Optional[str]
    created_at: datetime
    updated_at: Optional[datetime]

    model_config = {"from_attributes": True}
