from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict


class CamelModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class DwellTimeItem(CamelModel):
    columnId: int
    columnName: str
    avgDwellSeconds: int | None
    avgDwellHuman: str
    taskCount: int


class DwellTimeResponse(CamelModel):
    items: list[DwellTimeItem]


class ProjectSummaryItem(CamelModel):
    projectId: int
    totalTasks: int
    activeTasks: int
    completedTasks: int
    conversionRate: float
    avgTaskLifetimeSeconds: int | None
    totalActions: int
    actionsByType: dict[str, int]
    periodStart: date | None
    periodEnd: date | None


class ProjectSummaryResponse(CamelModel):
    item: ProjectSummaryItem


class ProjectKtuItem(CamelModel):
    userId: int
    projectId: int
    userSpSum: float
    totalSpSum: float
    ktuValue: float
    periodStart: date
    periodEnd: date


class ProjectKtuResponse(CamelModel):
    items: list[ProjectKtuItem]


class BoardSummaryItem(CamelModel):
    boardId: int
    totalTasks: int
    activeTasks: int
    completedTasks: int
    conversionRate: float
    avgTaskLifetimeSeconds: int | None
    totalActions: int
    actionsByType: dict[str, int]
    periodStart: date | None
    periodEnd: date | None


class BoardSummaryResponse(CamelModel):
    item: BoardSummaryItem


def format_dwell_human(seconds: int | float | None, is_final: bool = False) -> str:
    if is_final or seconds is None:
        return "final"

    total_seconds = max(0, int(round(seconds)))
    if total_seconds < 60:
        return f"{total_seconds} sec"

    minutes = total_seconds // 60
    if minutes < 60:
        return f"{minutes} min"

    hours = total_seconds // 3600
    if hours < 24:
        return f"{hours} hour" if hours == 1 else f"{hours} hours"

    days = total_seconds // 86400
    return f"{days} day" if days == 1 else f"{days} days"


def validate_period(period_start: date | None, period_end: date | None) -> None:
    from fastapi import HTTPException, status

    today = date.today()
    if period_start and period_start > today:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="periodStart cannot be in the future",
        )
    if period_end and period_end > today:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="periodEnd cannot be in the future",
        )
    if period_start and period_end and period_start > period_end:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="periodStart cannot be greater than periodEnd",
        )