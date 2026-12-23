"""Small helper library implementing the Taskflow extension HTTP contract."""

import asyncio
import hmac
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Header, HTTPException, Request
from fastapi.responses import JSONResponse

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]


def health_payload(name: str, version: str) -> dict[str, str]:
    """Build a standard health payload."""
    return {"status": "ok", "name": name, "version": version}


def event_endpoint(
    token: str,
    processed_ids: set[str],
    handler: EventHandler,
) -> Callable[..., Awaitable[JSONResponse]]:
    """Create a token-protected, process-local idempotent event endpoint."""
    event_lock = asyncio.Lock()

    async def receive(request: Request, x_extension_token: str | None = Header(default=None)) -> JSONResponse:
        if not token or x_extension_token is None or not hmac.compare_digest(x_extension_token, token):
            raise HTTPException(status_code=401, detail="Invalid extension token")
        payload = await request.json()
        event_id = payload.get("eventId")
        event_type = payload.get("eventType")
        if not isinstance(event_id, str) or not event_id or not isinstance(event_type, str) or not event_type:
            raise HTTPException(status_code=400, detail="eventId and eventType are required")
        async with event_lock:
            duplicate = event_id in processed_ids
            if not duplicate:
                await handler(payload)
                processed_ids.add(event_id)
        return JSONResponse(status_code=200 if duplicate else 202, content={
            "success": True,
            "data": {"accepted": True, "duplicate": duplicate, "eventId": event_id},
            "error": None,
            "meta": None,
        })
    return receive
