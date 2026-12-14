from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

class SDKModel(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        extra="allow",
    )

class ExtensionError(SDKModel):
    code: str
    message: str
    details: Optional[Dict[str, Any]] = None

class ExtensionResponse(SDKModel):
    success: bool
    data: Optional[Any] = None
    error: Optional[ExtensionError] = None
    meta: Dict[str, Any] = Field(default_factory=dict)

class EventPayload(SDKModel):
    event_id: str = Field(alias="eventId")
    event_type: str = Field(alias="eventType")
    timestamp: datetime
    payload: Dict[str, Any] = Field(default_factory=dict)
    target_extension: Optional[str] = Field(
        default=None,
        alias="targetExtension",
    )

class Manifest(SDKModel):
    name: str
    version: str
    contract_version: str = Field(
        default="1.1",
        alias="contractVersion",
    )
    description: Optional[str] = None
    health_endpoint: str = Field(
        default="/health",
        alias="healthEndpoint",
    )
    subscribed_events: List[str] = Field(
        default_factory=list,
        alias="subscribedEvents",
    )