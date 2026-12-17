from __future__ import annotations

import datetime as dt
import logging
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.dependencies import CurrentUser, get_php_client, require_admin
from app.api.exception_handlers import BadRequestError, EntityNotFoundError
from app.infrastructure.db import engine as default_engine
from app.infrastructure.php_client import (
    PHPClient,
    PHPClientError,
    PHPForbiddenError,
    PHPNotFoundError,
    PHPUnauthorizedError,
)
from app.infrastructure.redis_client import RedisClient
from app.infrastructure.service_php_client import create_background_php_client
from app.orchestration.rebuild_service import (
    RebuildDataError,
    RebuildLockError,
    RebuildResult,
    RebuildService,
)
from app.schemas import (
    ErrorDto,
    RebuildAcceptedItem,
    RebuildAcceptedResponse,
    RebuildRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/analytics", tags=["Analytics Admin"])

_DEFAULT_LOCK_TIMEOUT_SECONDS = 60.0
_FORCE_LOCK_TIMEOUT_SECONDS = 120.0

_REBUILD_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {"model": RebuildAcceptedResponse, "description": "Analytics rebuild scheduled"},
    400: {"model": ErrorDto, "description": "Invalid period or unsupported filter parameters"},
    401: {"model": ErrorDto, "description": "Missing or invalid authentication token"},
    403: {"model": ErrorDto, "description": "Admin privileges required"},
    404: {"model": ErrorDto, "description": "Authenticated user or target project not found"},
    422: {"model": ErrorDto, "description": "Validation Error"},
    503: {"model": ErrorDto, "description": "MySQL or PHP backend unavailable"},
}

_REBUILD_DESCRIPTION = (
    "Ставит полный или фильтрованный идемпотентный пересчёт производных таблиц аналитики "
    "по `analytics_action_log` в фоновую обработку (`BackgroundTasks`) и сразу возвращает "
    "`202 Accepted`.\n\n"
    "- `projectId`, `periodStart`, `periodEnd`: опциональные фильтры области пересчёта.\n"
    "- `userId`: не поддерживается `RebuildService`; при передаче возвращается `400 Bad Request`.\n"
    "- `force`: пересчёт всегда выполняется идемпотентно с перезаписью производных таблиц и "
    "инвалидацией кэша Redis; при `force=true` увеличивается таймаут ожидания блокировки."
)


def _resolve_db_engine(request: Request) -> AsyncEngine:
    """Возвращает пул MySQL из app.state либо глобальный engine по умолчанию."""
    state_engine = getattr(request.app.state, "db_engine", None)
    if isinstance(state_engine, AsyncEngine):
        return state_engine
    return default_engine


def _resolve_optional_redis_client(request: Request) -> RedisClient | None:
    """Оборачивает app.state.redis в RedisClient для инвалидации кэша после пересчёта."""
    raw_redis = getattr(request.app.state, "redis", None)
    if raw_redis is None:
        return None
    if isinstance(raw_redis, RedisClient):
        return raw_redis
    return RedisClient.from_existing(raw_redis)


def _create_background_php_client() -> PHPClient:
    """Создаёт отдельный экземпляр PHPClient для фоновой задачи пересчёта."""
    import os

    from app.config import settings

    raw_verify = os.getenv("PHP_API_VERIFY_SSL")
    verify = (
        settings.php_api_verify_ssl
        if raw_verify is None
        else raw_verify.lower() in {"1", "true", "yes", "on"}
    )
    return create_background_php_client(
        os.getenv("PHP_API_URL", settings.php_api_url), verify_ssl=verify
    )


async def _verify_mysql_available(db_engine: AsyncEngine) -> None:
    """Проверяет доступность MySQL быстрым SELECT 1 до возврата 202 Accepted."""
    try:
        async with db_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc


async def _verify_project_exists(
    project_id: int,
    php_client: PHPClient,
    token: str,
) -> None:
    """Проверяет существование целевого проекта в PHP-бэкенде перед запуском пересчёта."""
    try:
        project_data = await php_client.get_project(project_id, token=token)
    except PHPUnauthorizedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
        ) from exc
    except PHPForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied to project",
        ) from exc
    except PHPNotFoundError as exc:
        raise EntityNotFoundError("Project", project_id) from exc
    except PHPClientError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify project existence in PHP backend",
        ) from exc
    if not project_data:
        raise EntityNotFoundError("Project", project_id)


async def run_rebuild_task(
    *,
    job_id: str,
    db_engine: AsyncEngine,
    redis_client: RedisClient | None = None,
    project_id: int | None = None,
    period_start: dt.date | None = None,
    period_end: dt.date | None = None,
    force: bool = False,
    token: str | None = None,
) -> RebuildResult | None:
    """Выполняет фоновый идемпотентный пересчёт аналитики через RebuildService."""
    lock_timeout = _FORCE_LOCK_TIMEOUT_SECONDS if force else _DEFAULT_LOCK_TIMEOUT_SECONDS
    logger.info(
        "Starting background analytics rebuild: job_id=%s project_id=%s "
        "period_start=%s period_end=%s force=%s",
        job_id,
        project_id,
        period_start,
        period_end,
        force,
    )
    php_client = _create_background_php_client()
    try:
        await php_client.connect()
        service = RebuildService(
            db_engine=db_engine,
            redis_client=redis_client,
            php_client=php_client,
            lock_timeout_seconds=lock_timeout,
        )
        result = await service.rebuild(
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
            token=token,
        )
        logger.info(
            "Background analytics rebuild completed: job_id=%s status=%s events=%d "
            "dwell=%d task_load=%d ktu=%d summary=%d cache_invalidated=%d",
            job_id,
            result.status,
            result.processed_events,
            result.dwell_time_records,
            result.task_load_records,
            result.ktu_records,
            result.summary_records,
            result.cache_keys_invalidated,
        )
        return result
    except RebuildLockError as exc:
        logger.warning(
            "Background analytics rebuild skipped (lock timeout): job_id=%s error=%s",
            job_id,
            exc,
        )
        return None
    except PHPClientError as exc:
        logger.error(
            "Background analytics rebuild failed due to PHP backend error "
            "(transaction rolled back): job_id=%s error=%s",
            job_id,
            exc,
        )
        return None
    except RebuildDataError as exc:
        logger.error(
            "Background analytics rebuild failed due to unrecoverable historical data "
            "(transaction rolled back): job_id=%s error=%s",
            job_id,
            exc,
        )
        return None
    except (SQLAlchemyError, OSError) as exc:
        logger.error(
            "Background analytics rebuild failed due to database error: job_id=%s error=%s",
            job_id,
            exc,
        )
        return None
    except Exception:  # noqa: BLE001
        logger.exception("Unhandled error during background analytics rebuild: job_id=%s", job_id)
        return None
    finally:
        await php_client.close()


@router.post(
    "/rebuild",
    response_model=RebuildAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_REBUILD_RESPONSES,
    description=_REBUILD_DESCRIPTION,
)
async def trigger_analytics_rebuild(
    request: Request,
    background_tasks: BackgroundTasks,
    payload: RebuildRequest | None = Body(default=None),
    admin: CurrentUser = Depends(require_admin),
    php_client: PHPClient = Depends(get_php_client),
) -> RebuildAcceptedResponse:
    """Ставит полный или фильтрованный пересчёт аналитики в фоновую обработку (только админы)."""
    effective = payload or RebuildRequest()
    if effective.userId is not None:
        raise BadRequestError("Filtering rebuild by userId is not supported")

    if effective.projectId is not None:
        await _verify_project_exists(effective.projectId, php_client, admin.raw_token)

    db_engine = _resolve_db_engine(request)
    await _verify_mysql_available(db_engine)
    redis_client = _resolve_optional_redis_client(request)

    job_id = str(uuid4())
    accepted_at = dt.datetime.now(dt.UTC).replace(microsecond=0)

    background_tasks.add_task(
        run_rebuild_task,
        job_id=job_id,
        db_engine=db_engine,
        redis_client=redis_client,
        project_id=effective.projectId,
        period_start=effective.periodStart,
        period_end=effective.periodEnd,
        force=effective.force,
        token=admin.raw_token,
    )

    return RebuildAcceptedResponse(
        item=RebuildAcceptedItem(
            jobId=job_id,
            status="accepted",
            message="Analytics rebuild scheduled",
            projectId=effective.projectId,
            periodStart=effective.periodStart,
            periodEnd=effective.periodEnd,
            acceptedAt=accepted_at,
        ),
    )
