"""Wire models for the draft MCP Events methods."""

from __future__ import annotations

from typing import Any, Literal

from mcp_types import RequestParams
from pydantic import BaseModel, ConfigDict, Field


class EventsListParams(RequestParams):
    cursor: str | None = None


class WebhookSubscriptionDelivery(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mode: Literal["webhook"]
    url: str
    secret: str


class WebhookDeliveryReference(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mode: Literal["webhook"]
    url: str


class EventsSubscribeParams(RequestParams):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    delivery: WebhookSubscriptionDelivery
    cursor: str | None = None
    ttl_ms: int | None = Field(default=None, alias="ttlMs")


class EventsUnsubscribeParams(RequestParams):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    delivery: WebhookDeliveryReference
