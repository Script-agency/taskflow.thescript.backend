from __future__ import annotations

import os
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from app.api.dependencies import CurrentUser, get_current_user
from app.config import settings
from app.schemas import (
    DwellTimeItem,
    DwellTimeResponse,
    ProjectKtuItem,
    ProjectKtuResponse,
    ProjectSummaryItem,
    ProjectSummaryResponse,
    format_dwell_human,
    validate_period,
)

router = APIRouter(prefix="/api/analytics/projects", tags=["Projects Analytics"])


def _get_database_url() -> str:
    return (
        getattr(settings, "database_url", None)
        or getattr(settings, "mysql_url", None)
        or getattr(settings, "mysql_dsn", None)
        or os.getenv("DATABASE_URL", "")
    )


async def fetch_project_summary(
    project_id: int,
    period_start: date | None,
    period_end: date | None,
) -> ProjectSummaryItem:
    db_url = _get_database_url()
    if not db_url:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MySQL unavailable")

    engine = create_async_engine(db_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            summary_rows = (
                await conn.execute(
                    text(
                        "SELECT metric_key, metric_value FROM analytics_summary "
                        "WHERE scope_type = 'project' AND scope_id = :project_id "
                        "AND (:start IS NULL OR period_start >= :start) "
                        "AND (:end IS NULL OR period_end <= :end)"
                    ),
                    {"project_id": project_id, "start": period_start, "end": period_end},
                )
            ).mappings().all()

            action_rows = (
                await conn.execute(
                    text(
                        "SELECT action_type, COUNT(*) AS cnt FROM analytics_action_log "
                        "WHERE project_id = :project_id "
                        "AND (:start IS NULL OR DATE(created_at) >= :start) "
                        "AND (:end IS NULL OR DATE(created_at) <= :end) "
                        "GROUP BY action_type"
                    ),
                    {"project_id": project_id, "start": period_start, "end": period_end},
                )
            ).mappings().all()
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc
    finally:
        await engine.dispose()

    metrics = {row["metric_key"]: float(row["metric_value"]) for row in summary_rows}
    actions_by_type = {row["action_type"]: int(row["cnt"]) for row in action_rows}

    avg_lifetime = metrics.get("avg_task_lifetime_seconds")
    return ProjectSummaryItem(
        projectId=project_id,
        totalTasks=int(metrics.get("total_tasks", 0)),
        activeTasks=int(metrics.get("active_tasks", 0)),
        completedTasks=int(metrics.get("completed_tasks", 0)),
        conversionRate=round(metrics.get("conversion_rate", 0.0), 2),
        avgTaskLifetimeSeconds=int(avg_lifetime) if avg_lifetime is not None else None,
        totalActions=sum(actions_by_type.values()),
        actionsByType=actions_by_type,
        periodStart=period_start,
        periodEnd=period_end,
    )


async def fetch_project_dwell_time(
    project_id: int,
    period_start: date | None,
    period_end: date | None,
) -> list[DwellTimeItem]:
    db_url = _get_database_url()
    if not db_url:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MySQL unavailable")

    engine = create_async_engine(db_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT column_id, "
                        "AVG(dwell_seconds) AS avg_dwell_seconds, "
                        "COUNT(DISTINCT task_id) AS task_count, "
                        "SUM(CASE WHEN left_at IS NULL AND dwell_seconds IS NULL THEN 1 ELSE 0 END) AS open_count, "
                        "COUNT(*) AS total_rows "
                        "FROM analytics_task_dwell_time "
                        "WHERE project_id = :project_id "
                        "AND (:start IS NULL OR DATE(entered_at) >= :start) "
                        "AND (:end IS NULL OR DATE(entered_at) <= :end) "
                        "GROUP BY column_id "
                        "ORDER BY column_id ASC"
                    ),
                    {"project_id": project_id, "start": period_start, "end": period_end},
                )
            ).mappings().all()
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc
    finally:
        await engine.dispose()

    items: list[DwellTimeItem] = []
    for row in rows:
        is_final = row["avg_dwell_seconds"] is None and int(row["open_count"]) == int(row["total_rows"])
        avg_seconds = None if is_final or row["avg_dwell_seconds"] is None else int(round(float(row["avg_dwell_seconds"])))
        items.append(
            DwellTimeItem(
                columnId=int(row["column_id"]),
                columnName=f"Column {row['column_id']}",
                avgDwellSeconds=avg_seconds,
                avgDwellHuman=format_dwell_human(avg_seconds, is_final=is_final),
                taskCount=int(row["task_count"]),
            )
        )
    return items


async def fetch_project_ktu(
    project_id: int,
    period_start: date | None,
    period_end: date | None,
) -> list[ProjectKtuItem]:
    db_url = _get_database_url()
    if not db_url:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MySQL unavailable")

    engine = create_async_engine(db_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT user_id, project_id, user_sp_sum, total_sp_sum, ktu_value, "
                        "period_start, period_end "
                        "FROM analytics_ktu_records "
                        "WHERE project_id = :project_id "
                        "AND (:start IS NULL OR period_start >= :start) "
                        "AND (:end IS NULL OR period_end <= :end) "
                        "ORDER BY ktu_value DESC"
                    ),
                    {"project_id": project_id, "start": period_start, "end": period_end},
                )
            ).mappings().all()
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc
    finally:
        await engine.dispose()

    return [
        ProjectKtuItem(
            userId=int(row["user_id"]),
            projectId=int(row["project_id"]),
            userSpSum=float(row["user_sp_sum"]),
            totalSpSum=float(row["total_sp_sum"]),
            ktuValue=float(row["ktu_value"]),
            periodStart=row["period_start"],
            periodEnd=row["period_end"],
        )
        for row in rows
    ]


@router.get("/{projectId}/summary", response_model=ProjectSummaryResponse)
async def get_project_summary(
    projectId: int,
    periodStart: date | None = Query(default=None),
    periodEnd: date | None = Query(default=None),
    _user: CurrentUser = Depends(get_current_user),
) -> ProjectSummaryResponse:
    validate_period(periodStart, periodEnd)
    item = await fetch_project_summary(projectId, periodStart, periodEnd)
    return ProjectSummaryResponse(item=item)


@router.get("/{projectId}/dwell-time", response_model=DwellTimeResponse)
async def get_project_dwell_time(
    projectId: int,
    periodStart: date | None = Query(default=None),
    periodEnd: date | None = Query(default=None),
    _user: CurrentUser = Depends(get_current_user),
) -> DwellTimeResponse:
    validate_period(periodStart, periodEnd)
    items = await fetch_project_dwell_time(projectId, periodStart, periodEnd)
    return DwellTimeResponse(items=items)


@router.get("/{projectId}/ktu", response_model=ProjectKtuResponse)
async def get_project_ktu(
    projectId: int,
    periodStart: date | None = Query(default=None),
    periodEnd: date | None = Query(default=None),
    _user: CurrentUser = Depends(get_current_user),
) -> ProjectKtuResponse:
    validate_period(periodStart, periodEnd)
    items = await fetch_project_ktu(projectId, periodStart, periodEnd)
    return ProjectKtuResponse(items=items)