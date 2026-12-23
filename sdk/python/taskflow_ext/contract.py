import time
from typing import Any

from fastapi import APIRouter

from .models import ExtensionError, ExtensionResponse


def success(data: Any, extension: str, version: str, started: float) -> ExtensionResponse:
    return ExtensionResponse(success=True, data=data, meta=_meta(extension, version, started))


def failure(code: str, message: str, extension: str, version: str, started: float) -> ExtensionResponse:
    error = ExtensionError(code=code, message=message)
    return ExtensionResponse(success=False, error=error, meta=_meta(extension, version, started))


def _meta(extension: str, version: str, started: float) -> dict[str, Any]:
    elapsed = int((time.monotonic() - started) * 1000)
    return {"extension": extension, "version": version, "processingTime": elapsed}


def health_router(extension: str, version: str) -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    def health() -> dict:
        return {"status": "ok", "extension": extension, "version": version}

    return router
