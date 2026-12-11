import datetime as dt
from collections import Counter
from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CompanyAccessContext, verify_company_access
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    UserTaskLoadModel,
    get_db_session,
)
from app.infrastructure.repositories import ActionLogRepository
from app.schemas import (
    CompanyMemberAnalyticsItem,
    CompanyMembersResponse,
    CompanySummaryItem,
    CompanySummaryResponse,
    validate_period,
)

router = APIRouter(prefix="/api/analytics/companies", tags=["Companies Analytics"])

_COMPANY_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"description": "Invalid period parameters"},
    401: {"description": "Missing or invalid authentication token"},
    403: {"description": "User is not a member of this company"},
    404: {"description": "Company not found"},
    503: {"description": "MySQL or PHP backend unavailable"},
}


def _extract_member_user_id(member: dict[str, Any]) -> int | None:
    """Извлекает целочисленный userId из объекта участника компании."""
    for key in ("userId", "user_id", "id"):
        raw = member.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def _build_action_period_filters(
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> list[ColumnElement[bool]]:
    """Формирует индекс-дружественные фильтры периода по created_at."""
    filters: list[ColumnElement[bool]] = []
    if period_start is not None:
        filters.append(ActionLogModel.created_at >= dt.datetime.combine(period_start, dt.time.min))
    if period_end is not None:
        next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
        filters.append(ActionLogModel.created_at < next_day)
    return filters


async def _load_company_summary_metrics(
    session: AsyncSession,
    *,
    company_id: int,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> dict[str, float]:
    """Загружает метрики компании по дневным строкам с fallback на точный снапшот."""
    base_filters: list[ColumnElement[bool]] = [
        AnalyticsSummaryModel.scope_type == "company",
        AnalyticsSummaryModel.scope_id == company_id,
    ]
    daily_filters: list[ColumnElement[bool]] = [
        *base_filters,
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
        *base_filters,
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


async def fetch_company_summary(
    session: AsyncSession,
    *,
    company_id: int,
    company_name: str | None,
    members: list[dict[str, Any]],
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> CompanySummaryItem:
    """Собирает сводную аналитику компании из БД и метаданных участников."""
    try:
        metrics = await _load_company_summary_metrics(
            session,
            company_id=company_id,
            period_start=period_start,
            period_end=period_end,
        )
        actions_by_type = await ActionLogRepository(session).count_by_action_type(
            company_id=company_id,
            period_start=period_start,
            period_end=period_end,
        )
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    roles_counter: Counter[str] = Counter()
    for member in members:
        raw_role = member.get("role")
        role_name = str(raw_role).strip() if raw_role else "member"
        roles_counter[role_name] += 1

    total_tasks = max(int(round(metrics.get("total_tasks", 0.0))), 0)
    completed_tasks = max(int(round(metrics.get("completed_tasks", 0.0))), 0)
    deleted_tasks = max(int(round(metrics.get("deleted_tasks", 0.0))), 0)
    raw_active = max(int(round(metrics.get("active_tasks", 0.0))), 0)
    active_tasks = (
        max(min(raw_active, max(total_tasks - completed_tasks, 0)), 0)
        if total_tasks > 0
        else raw_active
    )

    return CompanySummaryItem(
        companyId=company_id,
        companyName=company_name,
        membersCount=len(members),
        totalTasks=total_tasks,
        activeTasks=active_tasks,
        completedTasks=completed_tasks,
        deletedTasks=deleted_tasks,
        totalActions=sum(actions_by_type.values()),
        actionsByType=actions_by_type,
        rolesDistribution=dict(sorted(roles_counter.items())),
        periodStart=period_start,
        periodEnd=period_end,
    )


async def fetch_company_members_analytics(
    session: AsyncSession,
    *,
    company_id: int,
    members: list[dict[str, Any]],
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> list[CompanyMemberAnalyticsItem]:
    """Собирает аналитику активности и средней нагрузки по каждому участнику компании."""
    member_roles: dict[int, str | None] = {}
    for member in members:
        uid = _extract_member_user_id(member)
        if uid is None or uid in member_roles:
            continue
        raw_role = member.get("role")
        member_roles[uid] = str(raw_role) if raw_role is not None else None

    if not member_roles:
        return []

    user_ids = list(member_roles.keys())
    action_filters: list[ColumnElement[bool]] = [
        ActionLogModel.company_id == company_id,
        ActionLogModel.user_id.in_(user_ids),
        *_build_action_period_filters(period_start, period_end),
    ]
    actions_stmt = (
        select(
            ActionLogModel.user_id,
            ActionLogModel.action_type,
            func.count(ActionLogModel.id),
        )
        .where(*action_filters)
        .group_by(ActionLogModel.user_id, ActionLogModel.action_type)
    )

    load_filters: list[ColumnElement[bool]] = [
        UserTaskLoadModel.user_id.in_(user_ids),
        UserTaskLoadModel.project_id.is_(None),
    ]
    if period_start is not None:
        load_filters.append(UserTaskLoadModel.date >= period_start)
    if period_end is not None:
        load_filters.append(UserTaskLoadModel.date <= period_end)

    load_stmt = (
        select(
            UserTaskLoadModel.user_id,
            func.avg(UserTaskLoadModel.total_tasks),
            func.avg(UserTaskLoadModel.active_tasks),
            func.avg(UserTaskLoadModel.completed_tasks),
        )
        .where(*load_filters)
        .group_by(UserTaskLoadModel.user_id)
    )

    try:
        action_rows: Sequence[Any] = (await session.execute(actions_stmt)).all()
        load_rows: Sequence[Any] = (await session.execute(load_stmt)).all()
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    actions_by_user: dict[int, dict[str, int]] = {user_id: {} for user_id in user_ids}
    for row_uid, action_type, cnt in action_rows:
        actions_by_user[int(row_uid)][str(action_type)] = int(cnt)

    load_by_user: dict[int, tuple[float, float, float]] = {}
    for row_uid, avg_total, avg_active, avg_completed in load_rows:
        load_by_user[int(row_uid)] = (
            round(float(avg_total), 2) if avg_total is not None else 0.0,
            round(float(avg_active), 2) if avg_active is not None else 0.0,
            round(float(avg_completed), 2) if avg_completed is not None else 0.0,
        )

    items: list[CompanyMemberAnalyticsItem] = []
    for member_uid, role in member_roles.items():
        user_actions = dict(sorted(actions_by_user[member_uid].items()))
        avg_total_f, avg_active_f, avg_completed_f = load_by_user.get(member_uid, (0.0, 0.0, 0.0))
        items.append(
            CompanyMemberAnalyticsItem(
                userId=member_uid,
                role=role,
                totalActions=sum(user_actions.values()),
                actionsByType=user_actions,
                avgTotalTasks=avg_total_f,
                avgActiveTasks=avg_active_f,
                avgCompletedTasks=avg_completed_f,
            ),
        )

    items.sort(key=lambda item: (-item.totalActions, item.userId))
    return items


@router.get(
    "/{companyId}/summary",
    response_model=CompanySummaryResponse,
    responses=_COMPANY_RESPONSES,
)
async def get_company_summary(
    companyId: int,
    periodStart: dt.date | None = Query(default=None),
    periodEnd: dt.date | None = Query(default=None),
    access: CompanyAccessContext = Depends(verify_company_access),
    session: AsyncSession = Depends(get_db_session),
) -> CompanySummaryResponse:
    """Возвращает сводную аналитику по компании за период."""
    validate_period(periodStart, periodEnd)
    raw_name = access.company.get("name")
    company_name = str(raw_name) if raw_name is not None else None
    item = await fetch_company_summary(
        session,
        company_id=companyId,
        company_name=company_name,
        members=access.members,
        period_start=periodStart,
        period_end=periodEnd,
    )
    return CompanySummaryResponse(item=item)


@router.get(
    "/{companyId}/members",
    response_model=CompanyMembersResponse,
    responses=_COMPANY_RESPONSES,
)
async def get_company_members_analytics(
    companyId: int,
    periodStart: dt.date | None = Query(default=None),
    periodEnd: dt.date | None = Query(default=None),
    access: CompanyAccessContext = Depends(verify_company_access),
    session: AsyncSession = Depends(get_db_session),
) -> CompanyMembersResponse:
    """Возвращает аналитику по участникам компании (активность и нагрузка)."""
    validate_period(periodStart, periodEnd)
    items = await fetch_company_members_analytics(
        session,
        company_id=companyId,
        members=access.members,
        period_start=periodStart,
        period_end=periodEnd,
    )
    return CompanyMembersResponse(items=items)
