import datetime as dt
import math
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentUser, require_admin
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    TaskDwellTimeModel,
    get_db_session,
)
from app.infrastructure.repositories import ActionLogRepository
from app.schemas import (
    ActionLogItem,
    PaginationMeta,
    SystemActionsResponse,
    SystemSummaryItem,
    SystemSummaryResponse,
    format_dwell_human,
    validate_period,
)

router = APIRouter(prefix="/api/analytics/system", tags=["System Analytics"])

_SYSTEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"description": "Invalid period parameters"},
    401: {"description": "Missing or invalid authentication token"},
    403: {"description": "Admin privileges required"},
    503: {"description": "MySQL unavailable"},
}


def _build_datetime_period_filters(
    column: Any,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> list[ColumnElement[bool]]:
    """Формирует фильтры периода для DATETIME-колонки."""
    filters: list[ColumnElement[bool]] = []
    if period_start is not None:
        filters.append(column >= dt.datetime.combine(period_start, dt.time.min))
    if period_end is not None:
        next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
        filters.append(column < next_day)
    return filters


async def _load_system_summary_metrics(
    session: AsyncSession,
    *,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> dict[str, float]:
    """Загружает системные метрики по дневным строкам с fallback на точный снапшот."""
    base_filter = AnalyticsSummaryModel.scope_type == "system"
    daily_filters: list[ColumnElement[bool]] = [
        base_filter,
        AnalyticsSummaryModel.period_start.is_not(None),
        AnalyticsSummaryModel.period_end.is_not(None),
        AnalyticsSummaryModel.period_start == AnalyticsSummaryModel.period_end,
        AnalyticsSummaryModel.period_start != dt.date(1970, 1, 1),
        AnalyticsSummaryModel.period_start != dt.date(1970, 1, 2),
        AnalyticsSummaryModel.period_start != dt.date(1970, 1, 3),
    ]
    if period_start is not None:
        daily_filters.append(AnalyticsSummaryModel.period_start >= period_start)
    if period_end is not None:
        daily_filters.append(AnalyticsSummaryModel.period_end <= period_end)

    daily_stmt = (
        select(
            AnalyticsSummaryModel.metric_key,
            func.sum(AnalyticsSummaryModel.metric_value),
        )
        .where(*daily_filters)
        .group_by(AnalyticsSummaryModel.metric_key)
    )
    daily_rows = (await session.execute(daily_stmt)).all()
    if daily_rows:
        return {str(key): float(val) for key, val in daily_rows if val is not None}

    exact_filters: list[ColumnElement[bool]] = [
        base_filter,
        (
            AnalyticsSummaryModel.period_start.is_(None)
            if period_start is None
            else AnalyticsSummaryModel.period_start == period_start
        ),
        (
            AnalyticsSummaryModel.period_end.is_(None)
            if period_end is None
            else AnalyticsSummaryModel.period_end == period_end
        ),
    ]
    exact_stmt = (
        select(
            AnalyticsSummaryModel.metric_key,
            func.sum(AnalyticsSummaryModel.metric_value),
        )
        .where(*exact_filters)
        .group_by(AnalyticsSummaryModel.metric_key)
    )
    exact_rows = (await session.execute(exact_stmt)).all()
    return {str(key): float(val) for key, val in exact_rows if val is not None}


async def fetch_system_summary(
    session: AsyncSession,
    *,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> SystemSummaryItem:
    """Собирает глобальную сводку по системе (действия, задачи, сущности, dwell time)."""
    action_period_filters = _build_datetime_period_filters(
        ActionLogModel.created_at,
        period_start,
        period_end,
    )
    distinct_stmt = select(
        func.count(func.distinct(ActionLogModel.user_id)),
        func.count(func.distinct(ActionLogModel.project_id)),
        func.count(func.distinct(ActionLogModel.company_id)),
    ).where(*action_period_filters)

    dwell_period_filters = _build_datetime_period_filters(
        TaskDwellTimeModel.entered_at,
        period_start,
        period_end,
    )
    dwell_stmt = select(func.avg(TaskDwellTimeModel.dwell_seconds)).where(*dwell_period_filters)

    try:
        metrics = await _load_system_summary_metrics(
            session,
            period_start=period_start,
            period_end=period_end,
        )
        actions_by_type = await ActionLogRepository(session).count_by_action_type(
            period_start=period_start,
            period_end=period_end,
        )
        active_users, active_projects, active_companies = (
            await session.execute(distinct_stmt)
        ).one()
        raw_avg_dwell = await session.scalar(dwell_stmt)
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    avg_dwell_seconds = int(round(float(raw_avg_dwell))) if raw_avg_dwell is not None else None
    avg_dwell_human = (
        format_dwell_human(avg_dwell_seconds, is_final=False)
        if avg_dwell_seconds is not None
        else None
    )

    total_tasks = max(int(round(metrics.get("total_tasks", 0.0))), 0)
    completed_tasks = max(int(round(metrics.get("completed_tasks", 0.0))), 0)
    deleted_tasks = max(int(round(metrics.get("deleted_tasks", 0.0))), 0)
    raw_active = max(int(round(metrics.get("active_tasks", 0.0))), 0)
    active_tasks = (
        max(min(raw_active, max(total_tasks - completed_tasks, 0)), 0)
        if total_tasks > 0
        else raw_active
    )

    return SystemSummaryItem(
        totalActions=sum(actions_by_type.values()),
        actionsByType=actions_by_type,
        totalTasks=total_tasks,
        activeTasks=active_tasks,
        completedTasks=completed_tasks,
        deletedTasks=deleted_tasks,
        activeUsers=int(active_users or 0),
        activeProjects=int(active_projects or 0),
        activeCompanies=int(active_companies or 0),
        avgDwellSeconds=avg_dwell_seconds,
        avgDwellHuman=avg_dwell_human,
        periodStart=period_start,
        periodEnd=period_end,
    )


@router.get(
    "/summary",
    response_model=SystemSummaryResponse,
    responses=_SYSTEM_RESPONSES,
)
async def get_system_summary(
    periodStart: dt.date | None = Query(default=None),
    periodEnd: dt.date | None = Query(default=None),
    _admin: CurrentUser = Depends(require_admin),
    session: AsyncSession = Depends(get_db_session),
) -> SystemSummaryResponse:
    """Возвращает глобальную аналитическую сводку по системе (только для админов)."""
    validate_period(periodStart, periodEnd)
    item = await fetch_system_summary(
        session,
        period_start=periodStart,
        period_end=periodEnd,
    )
    return SystemSummaryResponse(item=item)


@router.get(
    "/actions",
    response_model=SystemActionsResponse,
    responses={**_SYSTEM_RESPONSES, 422: {"description": "Invalid pagination parameters"}},
)
async def get_system_actions(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=100),
    userId: int | None = Query(default=None),
    companyId: int | None = Query(default=None),
    projectId: int | None = Query(default=None),
    boardId: int | None = Query(default=None),
    actionType: str | None = Query(default=None),
    periodStart: dt.date | None = Query(default=None),
    periodEnd: dt.date | None = Query(default=None),
    _admin: CurrentUser = Depends(require_admin),
    session: AsyncSession = Depends(get_db_session),
) -> SystemActionsResponse:
    """Возвращает журнал действий по всей системе с фильтрацией и пагинацией (только админы)."""
    validate_period(periodStart, periodEnd)
    try:
        page_data = await ActionLogRepository(session).list_actions(
            user_id=userId,
            company_id=companyId,
            project_id=projectId,
            board_id=boardId,
            action_type=actionType,
            period_start=periodStart,
            period_end=periodEnd,
            page=page,
            limit=limit,
        )
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    pages = math.ceil(page_data.total / page_data.limit) if page_data.total > 0 else 0
    items = [
        ActionLogItem(
            id=row.id,
            userId=row.user_id,
            actionType=row.action_type,
            entityType=row.entity_type,
            entityId=row.entity_id,
            projectId=row.project_id,
            boardId=row.board_id,
            companyId=row.company_id,
            metadata=row.metadata_,
            createdAt=row.created_at,
        )
        for row in page_data.items
    ]
    return SystemActionsResponse(
        items=items,
        meta=PaginationMeta(
            total=page_data.total,
            page=page_data.page,
            limit=page_data.limit,
            pages=pages,
        ),
    )
