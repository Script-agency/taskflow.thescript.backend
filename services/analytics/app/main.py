import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.api.exception_handlers import DEFAULT_ERROR_RESPONSES, register_exception_handlers
from app.api.routers import admin, boards, companies, ktu, projects, system, users
from app.config import settings
from app.schemas import HealthResponse

logging.basicConfig(level=settings.log_level.upper())
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Инициализирует и закрывает пулы MySQL и Redis."""
    engine: AsyncEngine = create_async_engine(
        settings.mysql_dsn,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
    )
    redis_client: Redis = Redis.from_url(settings.redis_url, decode_responses=True)

    app.state.db_engine = engine
    app.state.redis = redis_client
    logger.info("Analytics API started: DB and Redis pools initialized")

    try:
        yield
    finally:
        await redis_client.aclose()
        await engine.dispose()
        logger.info("Analytics API stopped: DB and Redis pools closed")


app = FastAPI(
    title="TASKFLOW Analytics API",
    version="1.0.0",
    docs_url="/api/analytics/docs",
    openapi_url="/api/analytics/openapi.json",
    lifespan=lifespan,
    responses=DEFAULT_ERROR_RESPONSES,
)

register_exception_handlers(app)

app.include_router(users.router)
app.include_router(projects.router)
app.include_router(boards.router)
app.include_router(companies.router)
app.include_router(system.router)
app.include_router(ktu.router)
app.include_router(admin.router)


def _custom_openapi() -> dict[str, Any]:
    if app.openapi_schema is not None:
        return app.openapi_schema

    schema = get_openapi(
        title=app.title,
        version=app.version,
        routes=app.routes,
    )

    for path_item in schema.get("paths", {}).values():
        if not isinstance(path_item, dict):
            continue
        for operation in path_item.values():
            if not isinstance(operation, dict):
                continue
            responses = operation.get("responses")
            if isinstance(responses, dict) and "422" in responses:
                responses["422"] = {
                    "description": "Validation Error",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ErrorDto"},
                        },
                    },
                }

    components_schemas = schema.get("components", {}).get("schemas")
    if isinstance(components_schemas, dict):
        components_schemas.pop("HTTPValidationError", None)
        components_schemas.pop("ValidationError", None)

    health_operation = schema.get("paths", {}).get("/api/analytics/health", {}).get("get")
    if isinstance(health_operation, dict):
        health_responses = health_operation.get("responses")
        if isinstance(health_responses, dict):
            for code in ("400", "401", "403", "404", "422"):
                health_responses.pop(code, None)

    app.openapi_schema = schema
    return schema


app.openapi = _custom_openapi  # type: ignore[method-assign]


@app.get(
    "/api/analytics/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse, "description": "MySQL unavailable"}},
)
async def health_check() -> JSONResponse:
    """Проверка состояния подключений к MySQL и Redis."""
    mysql_status = "ok"
    redis_status = "ok"

    try:
        async with app.state.db_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError) as exc:
        logger.warning("MySQL healthcheck failed: %s", exc)
        mysql_status = "error"

    try:
        await app.state.redis.ping()
    except (RedisError, OSError) as exc:
        logger.warning("Redis healthcheck failed: %s", exc)
        redis_status = "error"

    status_code = 200 if mysql_status == "ok" else 503
    overall = "ok" if mysql_status == "ok" and redis_status == "ok" else "degraded"
    return JSONResponse(
        status_code=status_code,
        content={
            "status": overall,
            "mysql": mysql_status,
            "redis": redis_status,
        },
    )
