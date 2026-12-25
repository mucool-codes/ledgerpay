"""Request bodies. Money is a strict positive integer count of paise: 500.5, "500" and true
are all rejected."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

PositivePaise = Annotated[StrictInt, Field(gt=0)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreatePaymentIn(_Body):
    amount: PositivePaise
    currency: Literal["INR"] = "INR"


class CaptureIn(_Body):
    amount: PositivePaise | None = None


class RefundIn(_Body):
    amount: PositivePaise | None = None


class CreateMerchantIn(_Body):
    name: str = Field(min_length=1, max_length=200)
    webhook_url: str | None = Field(default=None, max_length=2000)


class CreateApiKeyIn(_Body):
    mode: Literal["test", "live"] = "test"


class ErrorBody(BaseModel):
    error: dict[str, Any]
