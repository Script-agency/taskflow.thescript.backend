from __future__ import annotations

import os

import redis.asyncio as aioredis
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings

app = FastAPI(
    title="TaskFlow Analytics API",
    docs_url="/api/analytics/docs",
    openapi_url="/api/analytics/openapi.json",
)


def _get_database_url() -> str:
    return (
        getattr(settings, "database_url", None)
        or getattr(settings, "mysql_url", None)
        or getattr(settings, "mysql_dsn", None)
        or os.getenv("DATABASE_URL", "")
    )


def _get_redis_url() -> str:
    return (
        getattr(settings, "redis_url", None)
        or os.getenv("REDIS_URL", "redis://cache:6379/0")
    )


async def check_mysql() -> bool:
    database_url = _get_database_url()
    if not database_url:
        return False
    engine = create_async_engine(database_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
    finally:
        await engine.dispose()


async def check_redis() -> bool:
    client = aioredis.from_url(
        _get_redis_url(),
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    try:
        await client.ping()
        return True
    except Exception:
        return False
    finally:
        await client.aclose()


@app.get("/api/analytics/health")
async def health() -> JSONResponse:
    mysql_ok = await check_mysql()
    redis_ok = await check_redis()

    status_code = 200 if mysql_ok else 503
    overall_status = "ok" if (mysql_ok and redis_ok) else "degraded"

    return JSONResponse(
        status_code=status_code,
        content={
            "status": overall_status,
            "mysql": "ok" if mysql_ok else "error",
            "redis": "ok" if redis_ok else "error",
        },
    )