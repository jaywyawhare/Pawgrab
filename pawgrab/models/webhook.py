from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, HttpUrl


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    DELIVERED = "delivered"
    RETRYING = "retrying"
    FAILED = "failed"


class DeliveryAttempt(BaseModel):
    at: int = Field(description="Unix time of the attempt")
    status_code: int | None = Field(default=None, description="HTTP status the receiver answered with")
    error: str | None = Field(default=None, description="Why there was no answer")
    duration_ms: float


class WebhookDelivery(BaseModel):
    id: str = Field(description="Sent as X-Webhook-Id; the same on every attempt, so receivers can drop repeats")
    target: str = Field(description="Scheme and host of the webhook; the rest of the URL may be secret and is left out")
    status: DeliveryStatus
    attempts: list[DeliveryAttempt] = Field(default=[], description="The last 20 attempts")
    created_at: int
    next_attempt_at: int | None = Field(default=None, description="When the worker tries again")
    payload: dict[str, Any]


class DeliveryListResponse(BaseModel):
    deliveries: list[WebhookDelivery]
    total: int
    page: int
    limit: int
    has_next: bool


class TestWebhookRequest(BaseModel):
    url: HttpUrl = Field(description="Public URL that receives the sample payload")


class TestWebhookResponse(DeliveryAttempt):
    delivered: bool
    signed: bool = Field(description="Whether the server signs webhooks")
