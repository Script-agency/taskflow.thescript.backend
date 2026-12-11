from __future__ import annotations

import json
import logging
import os
from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
from types import TracebackType
from typing import Any

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import settings
from app.infrastructure.redis_client import RedisUnavailableError
from app.schemas import ErrorDto

logger = logging.getLogger(__name__)

_PERIOD_ERROR_MARKERS = ("periodStart", "periodEnd", "period_start", "period_end")
_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "set-cookie", "x-api-key"})
_SENSITIVE_SUBSTRINGS = (
    "password",
    "secret",
    "token",
    "cookie",
    "auth",
    "key",
    "session",
    "jwt",
    "csrf",
)
_MAX_ARG_LENGTH = 100

DEFAULT_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorDto, "description": "Bad Request"},
    401: {"model": ErrorDto, "description": "Unauthorized"},
    403: {"model": ErrorDto, "description": "Forbidden"},
    404: {"model": ErrorDto, "description": "Not Found"},
    422: {"model": ErrorDto, "description": "Validation Error"},
    500: {"model": ErrorDto, "description": "Internal Server Error"},
    503: {"model": ErrorDto, "description": "Service Unavailable"},
}


class AnalyticsError(HTTPException):
    """Базовое исключение API аналитики."""

    def __init__(
        self,
        status_code: int,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=message)
        self.message = message
        self.details = details


class BadRequestError(AnalyticsError):
    """Ошибка некорректного периода или входных параметров."""

    def __init__(
        self,
        message: str = "Invalid request parameters",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            status_code=status.HTTP_400_BAD_REQUEST,
            message=message,
            details=details,
        )


class EntityNotFoundError(AnalyticsError):
    """Ошибка отсутствующей сущности."""

    def __init__(
        self,
        entity: str,
        entity_id: int | str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        message = (
            f"{entity} {entity_id} not found" if entity_id is not None else f"{entity} not found"
        )
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            message=message,
            details=details,
        )


class ServiceUnavailableError(AnalyticsError):
    """Ошибка недоступности MySQL или Redis."""

    def __init__(
        self,
        message: str = "Service temporarily unavailable",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            message=message,
            details=details,
        )


def _is_debug_enabled() -> bool:
    app_env = os.getenv("APP_ENV", settings.app_env).strip().lower()
    if app_env in {"prod", "production"}:
        return False
    raw_debug = os.getenv("DEBUG")
    if raw_debug is not None:
        return raw_debug.strip().lower() in {"1", "true", "yes", "on"}
    return app_env == "dev" or settings.debug


def _get_debug_level() -> int:
    raw_level = os.getenv("DEBUG_LVL")
    if raw_level is None:
        return settings.debug_lvl
    try:
        return max(0, int(raw_level))
    except ValueError:
        return 0


def _build_error_response(
    status_code: int,
    message: str,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    payload = ErrorDto.create(
        code=status_code,
        message=message,
        details=details,
    ).model_dump(exclude_none=True)
    return JSONResponse(status_code=status_code, content=payload, headers=headers)


def _strip_pydantic_prefix(message: str) -> str:
    return message.removeprefix("Value error, ")


def _format_validation_error(err: Any) -> dict[str, Any]:
    if not isinstance(err, dict):
        return {"message": _strip_pydantic_prefix(str(err))}
    loc = [str(part) for part in err.get("loc", ())]
    raw_msg = str(err.get("msg", "Invalid value"))
    return {
        "field": ".".join(loc) if loc else "body",
        "message": _strip_pydantic_prefix(raw_msg),
        "type": str(err.get("type", "value_error")),
    }


def _is_period_error_item(err: Any) -> bool:
    if not isinstance(err, dict):
        return False
    loc_parts = {str(part) for part in err.get("loc", ())}
    msg = str(err.get("msg", ""))
    return any(marker in loc_parts or marker in msg for marker in _PERIOD_ERROR_MARKERS)


def _is_sensitive_key(name: str) -> bool:
    lowered = name.lower()
    return any(marker in lowered for marker in _SENSITIVE_SUBSTRINGS)


def _redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    redacted: dict[str, str] = {}
    for name, value in headers.items():
        if name.lower() in _SENSITIVE_HEADERS or _is_sensitive_key(name):
            redacted[name] = "[REDACTED]"
        else:
            redacted[name] = value
    return redacted


def _sanitize_debug_url(request: Request) -> str:
    """Возвращает URL запроса без query string, фрагмента и учётных данных."""
    url = request.url
    host = url.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{url.port}" if url.port is not None else host
    if url.scheme and netloc:
        return f"{url.scheme}://{netloc}{url.path}"
    return url.path


def _redact_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if _is_sensitive_key(str(key)) else _redact_json_value(val)
            for key, val in value.items()
        }
    if isinstance(value, list):
        return [_redact_json_value(item) for item in value]
    return value


async def _read_and_redact_body(request: Request) -> str:
    cached_body = request.scope.get("_analytics_raw_body")
    if isinstance(cached_body, bytes):
        raw_bytes = cached_body
    else:
        try:
            raw_bytes = await request.body()
        except RuntimeError:
            return ""
    if not raw_bytes:
        return ""
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return "[REDACTED]"
    try:
        parsed = json.loads(decoded)
    except json.JSONDecodeError:
        return "[REDACTED]"
    if isinstance(parsed, (dict, list)):
        return json.dumps(_redact_json_value(parsed), ensure_ascii=False)
    return "[REDACTED]"


_ASGIApp = Callable[
    [
        MutableMapping[str, Any],
        Callable[[], Awaitable[MutableMapping[str, Any]]],
        Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]


class _DebugBodyCaptureMiddleware:
    """Кеширует тело HTTP-запроса в scope при DEBUG_LVL >= 2 для 500-обработчика."""

    def __init__(self, app: _ASGIApp) -> None:
        self.app = app

    async def __call__(
        self,
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[MutableMapping[str, Any]]],
        send: Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http" or not _is_debug_enabled() or _get_debug_level() < 2:
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []
        more_body = True
        while more_body:
            message = await receive()
            if message.get("type") != "http.request":
                break
            chunk = message.get("body", b"")
            if isinstance(chunk, bytes) and chunk:
                chunks.append(chunk)
            more_body = bool(message.get("more_body", False))

        raw_body = b"".join(chunks)
        scope["_analytics_raw_body"] = raw_body
        body_sent = False

        async def replay_receive() -> MutableMapping[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


def _format_trace_arg(name: str, value: Any) -> str:
    if _is_sensitive_key(name):
        return "[REDACTED]"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        if len(value) > _MAX_ARG_LENGTH:
            return f"{value[:_MAX_ARG_LENGTH]}..."
        return value
    if isinstance(value, (list, tuple, set, frozenset)):
        return f"{type(value).__name__}({len(value)})"
    if isinstance(value, dict):
        return f"dict({len(value)})"
    return f"Object({type(value).__name__})"


def _extract_trace(exc: BaseException, *, include_args: bool) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    tb: TracebackType | None = exc.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        code = frame.f_code
        item: dict[str, Any] = {
            "file": code.co_filename,
            "line": tb.tb_lineno,
            "function": code.co_name,
        }
        if include_args:
            arg_count = code.co_argcount + code.co_kwonlyargcount
            arg_names = code.co_varnames[:arg_count]
            args_payload = {
                name: _format_trace_arg(name, frame.f_locals[name])
                for name in arg_names
                if name in frame.f_locals
            }
            if args_payload:
                item["args"] = args_payload
        frames.append(item)
        tb = tb.tb_next
    return frames


def _log_http_error(request: Request, status_code: int, message: str) -> None:
    if status_code == status.HTTP_404_NOT_FOUND:
        logger.info("404 Not Found on %s %s: %s", request.method, request.url.path, message)
    elif status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
        logger.error("HTTP %d on %s %s: %s", status_code, request.method, request.url.path, message)
    else:
        logger.warning(
            "HTTP %d on %s %s: %s",
            status_code,
            request.method,
            request.url.path,
            message,
        )


def register_exception_handlers(app: FastAPI) -> None:
    """Регистрирует глобальные обработчики исключений FastAPI."""
    app.add_middleware(_DebugBodyCaptureMiddleware)

    @app.exception_handler(AnalyticsError)
    async def handle_analytics_error(request: Request, exc: AnalyticsError) -> JSONResponse:
        _log_http_error(request, exc.status_code, exc.message)
        return _build_error_response(
            status_code=exc.status_code,
            message=exc.message,
            details=exc.details,
            headers=dict(exc.headers) if exc.headers else None,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        if isinstance(exc.detail, str) and exc.detail.strip():
            message = exc.detail
        elif exc.detail is not None:
            message = str(exc.detail)
        else:
            message = "HTTP error"
        _log_http_error(request, exc.status_code, message)
        return _build_error_response(
            status_code=exc.status_code,
            message=message,
            headers=dict(exc.headers) if exc.headers else None,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        raw_errors: Sequence[Any] = exc.errors()
        formatted = [_format_validation_error(err) for err in raw_errors]
        period_errors = [
            item
            for raw, item in zip(raw_errors, formatted, strict=True)
            if _is_period_error_item(raw)
        ]
        if period_errors:
            status_code = status.HTTP_400_BAD_REQUEST
            message = str(period_errors[0]["message"])
        else:
            status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
            message = "Validation error"
        _log_http_error(request, status_code, message)
        return _build_error_response(
            status_code=status_code,
            message=message,
            details={"errors": formatted},
        )

    @app.exception_handler(SQLAlchemyError)
    async def handle_sqlalchemy_error(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        logger.error("MySQL error on %s %s: %s", request.method, request.url.path, exc)
        return _build_error_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            message="MySQL service unavailable",
        )

    @app.exception_handler(RedisError)
    async def handle_redis_error(request: Request, exc: RedisError) -> JSONResponse:
        """Возвращает 503 только при неперехваченном сбое Redis (когда нельзя обойтись MySQL)."""
        logger.error("Redis error on %s %s: %s", request.method, request.url.path, exc)
        return _build_error_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            message="Redis service unavailable",
        )

    @app.exception_handler(RedisUnavailableError)
    async def handle_redis_unavailable_error(
        request: Request,
        exc: RedisUnavailableError,
    ) -> JSONResponse:
        """Возвращает 503 при критической недоступности Redis для конкретного запроса."""
        logger.error("Redis unavailable on %s %s: %s", request.method, request.url.path, exc)
        return _build_error_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            message="Redis service unavailable",
        )

    @app.exception_handler(Exception)
    async def handle_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
        details: dict[str, Any] | None = None
        if _is_debug_enabled():
            debug_lvl = _get_debug_level()
            debug_details: dict[str, Any] = {}
            if debug_lvl >= 1:
                debug_details["trace"] = _extract_trace(exc, include_args=debug_lvl >= 3)
            if debug_lvl >= 2:
                debug_details["request"] = {
                    "method": request.method,
                    "url": _sanitize_debug_url(request),
                    "headers": _redact_headers(dict(request.headers)),
                    "body": await _read_and_redact_body(request),
                }
            if debug_details:
                details = debug_details

        return _build_error_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            message="Internal server error",
            details=details,
        )
