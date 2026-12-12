from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import (
    CurrentUser,
    get_period_params,
    get_php_client,
    verify_project_access,
    verify_user_access,
)
from app.calculators.ktu import KtuCalculator, resolve_ktu_period
from app.infrastructure.db import get_db_session
from app.infrastructure.php_client import (
    PHPClient,
    PHPClientError,
    PHPForbiddenError,
    PHPNotFoundError,
)
from app.infrastructure.repositories import KtuRepository
from app.schemas import (
    ErrorDto,
    PeriodParams,
    ProjectKtuItem,
    ProjectKtuResponse,
    UserKtuItem,
    UserKtuResponse,
    get_current_analytics_date,
)

router = APIRouter(prefix="/api/analytics/ktu", tags=["KTU Analytics"])

_PROJECT_NAMES_CONCURRENCY = 5

_PROJECT_KTU_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorDto, "description": "Invalid period parameters"},
    401: {"model": ErrorDto, "description": "Missing or invalid authentication token"},
    403: {"model": ErrorDto, "description": "User is not a member of this project"},
    404: {"model": ErrorDto, "description": "Project or authenticated user not found"},
    422: {"model": ErrorDto, "description": "Validation Error"},
    503: {"model": ErrorDto, "description": "MySQL or PHP backend unavailable"},
}

_USER_KTU_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorDto, "description": "Invalid period parameters"},
    401: {"model": ErrorDto, "description": "Missing or invalid authentication token"},
    403: {"model": ErrorDto, "description": "Access denied to user analytics"},
    404: {"model": ErrorDto, "description": "Target or authenticated user not found"},
    422: {"model": ErrorDto, "description": "Validation Error"},
    503: {"model": ErrorDto, "description": "MySQL or PHP backend unavailable"},
}

_PERIOD_BEHAVIOR_NOTE = (
    "Период по умолчанию (если `periodStart` и `periodEnd` не переданы) — текущий календарный "
    "месяц. Если передан только `periodStart`, верхней границей берётся последний день месяца "
    "`periodStart`; если передан только `periodEnd` — первый день месяца `periodEnd`."
)


async def fetch_project_ktu_items(
    session: AsyncSession,
    *,
    project_id: int,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> list[ProjectKtuItem]:
    """Читает записи КТУ участников проекта за указанный период (по умолчанию — текущий месяц)."""
    effective_start, effective_end = resolve_ktu_period(
        period_start,
        period_end,
        reference_date=get_current_analytics_date(),
    )
    calculator = KtuCalculator(KtuRepository(session))
    try:
        records = await calculator.get_by_project(
            project_id,
            period_start=effective_start,
            period_end=effective_end,
        )
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    return [record.to_schema() for record in records]


async def _load_project_names(
    project_ids: set[int],
    php_client: PHPClient | None,
    token: str | None,
) -> dict[int, str | None]:
    """Параллельно загружает названия проектов из PHP API с ограничением и ранним выходом."""
    if php_client is None or not project_ids:
        return {}

    semaphore = asyncio.Semaphore(_PROJECT_NAMES_CONCURRENCY)
    backend_unavailable = asyncio.Event()

    async def _fetch_one(project_id: int) -> tuple[int, str | None]:
        if backend_unavailable.is_set():
            return project_id, None
        async with semaphore:
            if backend_unavailable.is_set():
                return project_id, None
            try:
                project_data = await php_client.get_project(project_id, token=token)
            except (PHPNotFoundError, PHPForbiddenError):
                return project_id, None
            except PHPClientError:
                backend_unavailable.set()
                return project_id, None

            raw_name = project_data.get("name")
            if raw_name is not None:
                cleaned = str(raw_name).strip()
                return project_id, cleaned or None
            return project_id, None

    results = await asyncio.gather(*(_fetch_one(pid) for pid in sorted(project_ids)))
    return dict(results)


async def fetch_user_ktu_items(
    session: AsyncSession,
    *,
    user_id: int,
    period_start: dt.date | None,
    period_end: dt.date | None,
    php_client: PHPClient | None = None,
    token: str | None = None,
) -> list[UserKtuItem]:
    """Читает записи КТУ пользователя по всем проектам и дополняет их названиями проектов."""
    effective_start, effective_end = resolve_ktu_period(
        period_start,
        period_end,
        reference_date=get_current_analytics_date(),
    )
    calculator = KtuCalculator(KtuRepository(session))
    try:
        records = await calculator.get_by_user(
            user_id,
            period_start=effective_start,
            period_end=effective_end,
        )
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    project_names = await _load_project_names(
        {record.project_id for record in records},
        php_client=php_client,
        token=token,
    )
    return [
        UserKtuItem(
            userId=record.user_id,
            projectId=record.project_id,
            projectName=project_names.get(record.project_id),
            userSpSum=float(record.user_sp_sum),
            totalSpSum=float(record.total_sp_sum),
            ktuValue=float(record.ktu_value),
            periodStart=record.period_start,
            periodEnd=record.period_end,
        )
        for record in records
    ]


@router.get(
    "/projects/{projectId}",
    response_model=ProjectKtuResponse,
    responses=_PROJECT_KTU_RESPONSES,
    description=f"Возвращает КТУ участников проекта.\n\n{_PERIOD_BEHAVIOR_NOTE}",
)
async def get_ktu_by_project(
    projectId: int = Path(..., ge=1),
    _user: CurrentUser = Depends(verify_project_access),
    period: PeriodParams = Depends(get_period_params),
    session: AsyncSession = Depends(get_db_session),
) -> ProjectKtuResponse:
    """Возвращает КТУ участников проекта за выбранный период (по умолчанию — текущий месяц)."""
    items = await fetch_project_ktu_items(
        session,
        project_id=projectId,
        period_start=period.periodStart,
        period_end=period.periodEnd,
    )
    return ProjectKtuResponse(items=items)


@router.get(
    "/users/{userId}",
    response_model=UserKtuResponse,
    responses=_USER_KTU_RESPONSES,
    description=(
        "Возвращает КТУ пользователя по всем проектам (доступно самому пользователю и админам; "
        f"для несуществующего `userId` возвращается `404 Not Found`).\n\n{_PERIOD_BEHAVIOR_NOTE}"
    ),
)
async def get_ktu_by_user(
    userId: int = Path(..., ge=1),
    current_user: CurrentUser = Depends(verify_user_access),
    period: PeriodParams = Depends(get_period_params),
    session: AsyncSession = Depends(get_db_session),
    php_client: PHPClient = Depends(get_php_client),
) -> UserKtuResponse:
    """Возвращает КТУ пользователя по всем проектам за период (по умолчанию — текущий месяц)."""
    items = await fetch_user_ktu_items(
        session,
        user_id=userId,
        period_start=period.periodStart,
        period_end=period.periodEnd,
        php_client=php_client,
        token=current_user.raw_token,
    )
    return UserKtuResponse(items=items)
