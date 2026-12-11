from __future__ import annotations

import os
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from app.api.dependencies import CurrentUser, get_php_client, verify_project_access
from app.config import settings
from app.infrastructure.php_client import PHPClient, PHPClientError, PHPNotFoundError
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
    return str(
        getattr(settings, "mysql_dsn", None)
        or getattr(settings, "database_url", None)
        or os.getenv("MYSQL_DSN", "")
    )


def _resolve_ktu_period(
    period_start: date | None,
    period_end: date | None,
) -> tuple[date, date]:
    today = date.today()
    if period_start is None and period_end is None:
        return today.replace(day=1), today
    if period_start is None and period_end is not None:
        return period_end.replace(day=1), period_end
    if period_start is not None and period_end is None:
        return period_start, today
    assert period_start is not None and period_end is not None
    return period_start, period_end


async def fetch_project_summary(
    project_id: int,
    period_start: date | None,
    period_end: date | None,
) -> ProjectSummaryItem:
    db_url = _get_database_url()
    if not db_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MySQL unavailable"
        )

    engine = create_async_engine(db_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            if period_start is None and period_end is None:
                summary_rows = list(
                    (
                        await conn.execute(
                            text(
                                "SELECT metric_key, "
                                "SUM(metric_value) AS sum_val, "
                                "AVG(metric_value) AS avg_val "
                                "FROM analytics_summary "
                                "WHERE scope_type = 'project' AND scope_id = :project_id "
                                "AND period_start IS NOT NULL AND period_end IS NOT NULL "
                                "AND period_start = period_end "
                                "AND period_start NOT IN "
                                "('1970-01-01', '1970-01-02', '1970-01-03') "
                                "GROUP BY metric_key"
                            ),
                            {"project_id": project_id},
                        )
                    )
                    .mappings()
                    .all()
                )
                if not summary_rows:
                    summary_rows = list(
                        (
                            await conn.execute(
                                text(
                                    "SELECT metric_key, "
                                    "SUM(metric_value) AS sum_val, "
                                    "AVG(metric_value) AS avg_val "
                                    "FROM analytics_summary "
                                    "WHERE scope_type = 'project' AND scope_id = :project_id "
                                    "AND period_start IS NULL AND period_end IS NULL "
                                    "GROUP BY metric_key"
                                ),
                                {"project_id": project_id},
                            )
                        )
                        .mappings()
                        .all()
                    )
            else:
                summary_rows = list(
                    (
                        await conn.execute(
                            text(
                                "SELECT metric_key, "
                                "SUM(metric_value) AS sum_val, "
                                "AVG(metric_value) AS avg_val "
                                "FROM analytics_summary "
                                "WHERE scope_type = 'project' AND scope_id = :project_id "
                                "AND period_start IS NOT NULL AND period_end IS NOT NULL "
                                "AND period_start = period_end "
                                "AND period_start NOT IN "
                                "('1970-01-01', '1970-01-02', '1970-01-03') "
                                "AND (:start IS NULL OR period_start >= :start) "
                                "AND (:end IS NULL OR period_end <= :end) "
                                "GROUP BY metric_key"
                            ),
                            {"project_id": project_id, "start": period_start, "end": period_end},
                        )
                    )
                    .mappings()
                    .all()
                )
                if not summary_rows:
                    summary_rows = list(
                        (
                            await conn.execute(
                                text(
                                    "SELECT metric_key, "
                                    "SUM(metric_value) AS sum_val, "
                                    "AVG(metric_value) AS avg_val "
                                    "FROM analytics_summary "
                                    "WHERE scope_type = 'project' AND scope_id = :project_id "
                                    "AND ((:start IS NULL AND period_start IS NULL) "
                                    "OR period_start = :start) "
                                    "AND ((:end IS NULL AND period_end IS NULL) "
                                    "OR period_end = :end) "
                                    "GROUP BY metric_key"
                                ),
                                {
                                    "project_id": project_id,
                                    "start": period_start,
                                    "end": period_end,
                                },
                            )
                        )
                        .mappings()
                        .all()
                    )
            action_rows = (
                (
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
                )
                .mappings()
                .all()
            )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc
    finally:
        await engine.dispose()

    sum_metrics = {
        str(row["metric_key"]): float(row["sum_val"])
        for row in summary_rows
        if row["sum_val"] is not None
    }
    avg_metrics = {
        str(row["metric_key"]): float(row["avg_val"])
        for row in summary_rows
        if row["avg_val"] is not None
    }
    actions_by_type = {row["action_type"]: int(row["cnt"]) for row in action_rows}

    total_tasks = max(int(round(sum_metrics.get("total_tasks", 0.0))), 0)
    completed_tasks = max(int(round(sum_metrics.get("completed_tasks", 0.0))), 0)
    deleted_tasks = max(int(round(sum_metrics.get("deleted_tasks", 0.0))), 0)
    raw_active = max(int(round(sum_metrics.get("active_tasks", 0.0))), 0)
    active_tasks = (
        max(min(raw_active, max(total_tasks - completed_tasks, 0)), 0)
        if total_tasks > 0
        else raw_active
    )
    if total_tasks > 0:
        conversion_rate = round(min(max((completed_tasks / total_tasks) * 100.0, 0.0), 100.0), 2)
    elif "total_tasks" in sum_metrics or "completed_tasks" in sum_metrics:
        conversion_rate = 0.0
    else:
        conversion_rate = round(min(max(avg_metrics.get("conversion_rate", 0.0), 0.0), 100.0), 2)

    lifetime_count = sum_metrics.get("task_lifetime_tasks_count", 0.0)
    avg_lifetime: float | None
    if lifetime_count > 0.0:
        avg_lifetime = max(sum_metrics.get("task_lifetime_seconds_sum", 0.0), 0.0) / lifetime_count
    elif "task_lifetime_tasks_count" in sum_metrics or (
        "completed_tasks" in sum_metrics and completed_tasks <= 0
    ):
        avg_lifetime = None
    else:
        avg_lifetime = avg_metrics.get("avg_task_lifetime_seconds")

    return ProjectSummaryItem(
        projectId=project_id,
        totalTasks=total_tasks,
        activeTasks=active_tasks,
        completedTasks=completed_tasks,
        deletedTasks=deleted_tasks,
        conversionRate=conversion_rate,
        avgTaskLifetimeSeconds=int(round(avg_lifetime)) if avg_lifetime is not None else None,
        totalActions=sum(actions_by_type.values()),
        actionsByType=actions_by_type,
        periodStart=period_start,
        periodEnd=period_end,
    )


async def fetch_project_dwell_time(
    project_id: int,
    period_start: date | None,
    period_end: date | None,
    columns_meta: list[dict[str, Any]],
) -> list[DwellTimeItem]:
    db_url = _get_database_url()
    if not db_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MySQL unavailable"
        )

    engine = create_async_engine(db_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT column_id, "
                            "AVG(dwell_seconds) AS avg_dwell_seconds, "
                            "COUNT(DISTINCT task_id) AS task_count "
                            "FROM analytics_task_dwell_time "
                            "WHERE project_id = :project_id "
                            "AND (:start IS NULL OR DATE(entered_at) >= :start) "
                            "AND (:end IS NULL OR DATE(entered_at) <= :end) "
                            "GROUP BY column_id "
                            "ORDER BY column_id ASC"
                        ),
                        {"project_id": project_id, "start": period_start, "end": period_end},
                    )
                )
                .mappings()
                .all()
            )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc
    finally:
        await engine.dispose()

    stats_by_col = {int(row["column_id"]): row for row in rows}
    meta_by_col: dict[int, dict[str, Any]] = {}
    for col in columns_meta:
        if col.get("id") is None:
            continue
        col_id = int(col["id"])
        raw_final = col["isFinal"] if "isFinal" in col else col.get("is_final", False)
        meta_by_col[col_id] = {
            "name": str(col.get("name") or col.get("label") or f"Column {col_id}"),
            "is_final": bool(raw_final),
        }

    ordered_col_ids: list[int] = [int(c["id"]) for c in columns_meta if c.get("id") is not None]
    for col_id in stats_by_col:
        if col_id not in meta_by_col:
            ordered_col_ids.append(col_id)

    items: list[DwellTimeItem] = []
    for col_id in ordered_col_ids:
        meta = meta_by_col.get(col_id, {"name": f"Column {col_id}", "is_final": False})
        row = stats_by_col.get(col_id)
        is_final = bool(meta["is_final"])

        if is_final:
            avg_seconds = None
            human = format_dwell_human(None, is_final=True)
        else:
            raw_avg = row["avg_dwell_seconds"] if row is not None else None
            avg_seconds = int(round(float(raw_avg))) if raw_avg is not None else 0
            human = format_dwell_human(avg_seconds, is_final=False)

        items.append(
            DwellTimeItem(
                columnId=col_id,
                columnName=str(meta["name"]),
                avgDwellSeconds=avg_seconds,
                avgDwellHuman=human,
                taskCount=int(row["task_count"]) if row is not None else 0,
            )
        )
    return items


async def fetch_project_ktu(
    project_id: int,
    period_start: date,
    period_end: date,
) -> list[ProjectKtuItem]:
    db_url = _get_database_url()
    if not db_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MySQL unavailable"
        )

    engine = create_async_engine(db_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT user_id, project_id, user_sp_sum, "
                            "total_sp_sum, ktu_value, period_start, period_end "
                            "FROM analytics_ktu_records "
                            "WHERE project_id = :project_id "
                            "AND period_start >= :start "
                            "AND period_end <= :end "
                            "ORDER BY ktu_value DESC"
                        ),
                        {"project_id": project_id, "start": period_start, "end": period_end},
                    )
                )
                .mappings()
                .all()
            )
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
    _user: CurrentUser = Depends(verify_project_access),
) -> ProjectSummaryResponse:
    validate_period(periodStart, periodEnd)
    item = await fetch_project_summary(projectId, periodStart, periodEnd)
    return ProjectSummaryResponse(item=item)


@router.get("/{projectId}/dwell-time", response_model=DwellTimeResponse)
async def get_project_dwell_time(
    projectId: int,
    periodStart: date | None = Query(default=None),
    periodEnd: date | None = Query(default=None),
    user: CurrentUser = Depends(verify_project_access),
    php_client: PHPClient = Depends(get_php_client),
) -> DwellTimeResponse:
    validate_period(periodStart, periodEnd)
    try:
        columns_meta = await php_client.get_project_columns(projectId, token=user.raw_token)
    except PHPNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project {projectId} not found",
        ) from exc
    except PHPClientError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to load project columns from PHP backend",
        ) from exc

    items = await fetch_project_dwell_time(projectId, periodStart, periodEnd, columns_meta)
    return DwellTimeResponse(items=items)


@router.get("/{projectId}/ktu", response_model=ProjectKtuResponse)
async def get_project_ktu(
    projectId: int,
    periodStart: date | None = Query(default=None),
    periodEnd: date | None = Query(default=None),
    _user: CurrentUser = Depends(verify_project_access),
) -> ProjectKtuResponse:
    validate_period(periodStart, periodEnd)
    effective_start, effective_end = _resolve_ktu_period(periodStart, periodEnd)
    items = await fetch_project_ktu(projectId, effective_start, effective_end)
    return ProjectKtuResponse(items=items)
