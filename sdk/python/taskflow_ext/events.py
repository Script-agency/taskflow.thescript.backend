import hmac
from typing import Any, Callable, Dict, Set

from pydantic import ValidationError as PydanticValidationError

from .models import EventPayload

class EventHandler:
    def __init__(self, extension_token: str):
        self.extension_token = extension_token
        self.processed_events: Set[str] = set()
        self.handlers: Dict[str, Callable] = {}

    def on(self, event_type: str, callback: Callable = None):
        def decorator(func):
            self.handlers[event_type] = func
            return func

        if callback is not None:
            return decorator(callback)

        return decorator

    def handle(self, headers: Dict[str, str], body: Dict[str, Any]):
        normalized_headers = {
            key.lower(): value for key, value in headers.items()
        }
        token = normalized_headers.get("x-extension-token", "")

        if not hmac.compare_digest(token, self.extension_token):
            return 401, {"success": False, "error": "Unauthorized"}

        try:
            event = EventPayload.model_validate(body)
        except (PydanticValidationError, ValueError):
            return 400, {"success": False, "error": "Invalid event payload"}

        if event.event_id in self.processed_events:
            return 200, {
                "success": True,
                "message": "Event already processed",
                "duplicate": True,
            }

        callback = self.handlers.get(event.event_type)

        if callback is None:
            return 200, {
                "success": True,
                "message": "No handler registered",
            }

        try:
            callback(event)
            self.processed_events.add(event.event_id)
        except Exception:
            return 500, {
                "success": False,
                "error": "Event processing failed",
            }

        return 200, {
            "success": True,
            "message": "Event processed",
            "duplicate": False,
        }

def create_events_router(handler: EventHandler):
    """Create a FastAPI router with the POST /__events endpoint."""
    from fastapi import APIRouter, Request
    from fastapi.responses import JSONResponse

    router = APIRouter()

    @router.post("/__events")
    async def receive_event(request: Request):
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"success": False, "error": "Invalid JSON"},
            )

        if not isinstance(body, dict):
            return JSONResponse(
                status_code=400,
                content={"success": False, "error": "Invalid event payload"},
            )

        status_code, result = handler.handle(dict(request.headers), body)
        return JSONResponse(status_code=status_code, content=result)

    return router








