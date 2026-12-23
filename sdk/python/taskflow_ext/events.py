import hmac
import os
from collections import OrderedDict
from typing import Callable

from fastapi import APIRouter, Depends, Header, HTTPException

from .models import EventPayload


def require_token(x_extension_token: str | None = Header(default=None)) -> None:
    expected = os.environ.get("EXTENSION_TOKEN", "")
    if not expected or not hmac.compare_digest((x_extension_token or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")


class Deduplicator:
    """Хранит последние eventId в памяти процесса (после перезапуска очищается)."""

    def __init__(self, size: int = 10000):
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._size = size

    def seen(self, event_id: str) -> bool:
        return event_id in self._seen

    def remember(self, event_id: str) -> None:
        self._seen[event_id] = None
        if len(self._seen) > self._size:
            self._seen.popitem(last=False)


def events_router(handler: Callable[[EventPayload], None], path: str = "/__events") -> APIRouter:
    router = APIRouter()
    dedup = Deduplicator()

    # async: события обрабатываются по очереди, без гонки на дублях.
    @router.post(path, dependencies=[Depends(require_token)])
    async def receive(event: EventPayload) -> dict:
        if dedup.seen(event.eventId):
            return {"status": "duplicate"}
        handler(event)
        dedup.remember(event.eventId)  # только после успешной обработки
        return {"status": "ok"}

    return router
