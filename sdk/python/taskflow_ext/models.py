from typing import Any

from pydantic import BaseModel, Field


class ExtensionError(BaseModel):
    code: str
    message: str


class ExtensionResponse(BaseModel):
    success: bool
    data: Any = None
    error: ExtensionError | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


class EventPayload(BaseModel):
    eventId: str = Field(min_length=1)
    eventType: str = Field(min_length=1)
    timestamp: str
    payload: dict[str, Any]


class Manifest(BaseModel):
    name: str
    version: str
    description: str = ""
    language: str
    entrypoint: str
    port: int = Field(ge=8081, le=8099)
    contractVersion: str
    endpoints: dict[str, str]
    subscribedEvents: list[str]
    permissions: dict[str, bool] = Field(default_factory=dict)
