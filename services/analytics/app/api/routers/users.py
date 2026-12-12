from __future__ import annotations

import datetime as dt
import math
from collections import Counter
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from sqlalchemy import ColumnElement, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import (
    CurrentUser,
    get_period_params,
    get_php_client,
    verify_user_access,
)
from app.api.exception_handlers import EntityNotFoundError, ServiceUnavailableError
from app.calculators.summary import SummaryCalculator
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    UserTaskLoadModel,
    get_db_session,
)
from app.infrastructure.php_client import (
    PHPClient,
    PHPClientError,
    PHPForbiddenError,
    PHPNotFoundError,
    PHPUnauthorizedError,
)
from app.infrastructure.redis_client import RedisClient
from app.infrastructure.repositories import (
    ActionLogRepository,
    AnalyticsSummaryRepository,
    KtuRepository,
    UserTaskLoadRepository,
)
from app.schemas import (
    ActionLogItem,
    PaginationMeta,
    PeriodParams,
    TaskLoadSnapshot,
    UserActionsResponse,
    UserCompaniesItem,
    UserCompaniesResponse,
    UserCompanyRoleItem,
    UserKtuSummaryItem,
    UserProjectsItem,
    UserProjectsResponse,
    UserSummaryItem,
    UserSummaryResponse,
    UserTaskLoadDayItem,
    UserTaskLoadItem,
    UserTaskLoadResponse,
    get_current_analytics_date,
)

router = APIRouter(prefix="/api/analytics/users", tags=["Users Analytics"])

_USER_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"description": "Invalid period parameters"},
    401: {"description": "Missing or invalid authentication token"},
    403: {"description": "Access denied to user analytics"},
    404: {"description": "User not found"},
    503: {"description": "MySQL or PHP backend unavailable"},
}

_METRIC_ACTIVE_PROJECTS = "active_projects_count"
_METRIC_ACCESSIBLE_BOARDS = "accessible_boards_count"
_METRIC_COMPANIES_COUNT = "companies_count"
_PREFIX_PROJECT_MEMBER = "project_membership."
_PREFIX_PROJECT_BOARDS = "project_boards."
_PREFIX_COMPANY_MEMBER = "company_membership."
_PREFIX_COMPANY_ROLE = "company_role."


def _get_optional_redis_client(request: Request) -> RedisClient | None:
    raw_redis = getattr(request.app.state, "redis", None)
    if raw_redis is None:
        return None
    client = RedisClient(redis_url="")
    client._client = raw_redis
    return client


def _build_datetime_period_filters(
    column: Any,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if period_start is not None:
        filters.append(column >= dt.datetime.combine(period_start, dt.time.min))
    if period_end is not None:
        next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
        filters.append(column < next_day)
    return filters


async def _find_period_active_project_ids(
    session: AsyncSession,
    *,
    user_id: int,
    period_start: dt.date,
    period_end: dt.date,
) -> set[int]:
    project_ids: set[int] = set()

    action_stmt = (
        select(ActionLogModel.project_id)
        .where(
            ActionLogModel.user_id == user_id,
            ActionLogModel.project_id.is_not(None),
            *_build_datetime_period_filters(
                ActionLogModel.created_at,
                period_start,
                period_end,
            ),
        )
        .distinct()
    )
    for pid in (await session.scalars(action_stmt)).all():
        if pid is not None:
            project_ids.add(int(pid))

    load_stmt = (
        select(UserTaskLoadModel.project_id)
        .where(
            UserTaskLoadModel.user_id == user_id,
            UserTaskLoadModel.project_id.is_not(None),
            UserTaskLoadModel.date >= period_start,
            UserTaskLoadModel.date <= period_end,
        )
        .distinct()
    )
    for pid in (await session.scalars(load_stmt)).all():
        if pid is not None:
            project_ids.add(int(pid))

    ktu_stmt = (
        select(KtuRecordModel.project_id)
        .where(
            KtuRecordModel.user_id == user_id,
            KtuRecordModel.period_end >= period_start,
            KtuRecordModel.period_start <= period_end,
        )
        .distinct()
    )
    for pid in (await session.scalars(ktu_stmt)).all():
        if pid is not None:
            project_ids.add(int(pid))

    marker_stmt = select(AnalyticsSummaryModel.metric_key).where(
        AnalyticsSummaryModel.scope_type == "user",
        AnalyticsSummaryModel.scope_id == user_id,
        AnalyticsSummaryModel.period_start.is_(None),
        AnalyticsSummaryModel.period_end.is_(None),
        AnalyticsSummaryModel.metric_key.like(f"{_PREFIX_PROJECT_MEMBER}%"),
        AnalyticsSummaryModel.metric_value > 0,
        *_build_datetime_period_filters(
            AnalyticsSummaryModel.calculated_at,
            period_start,
            period_end,
        ),
    )
    for key in (await session.scalars(marker_stmt)).all():
        suffix = str(key)[len(_PREFIX_PROJECT_MEMBER) :]
        if suffix.isdigit():
            project_ids.add(int(suffix))

    return project_ids


async def _find_period_active_company_ids(
    session: AsyncSession,
    *,
    user_id: int,
    period_start: dt.date,
    period_end: dt.date,
) -> set[int]:
    company_ids: set[int] = set()

    action_stmt = (
        select(ActionLogModel.company_id)
        .where(
            ActionLogModel.user_id == user_id,
            ActionLogModel.company_id.is_not(None),
            *_build_datetime_period_filters(
                ActionLogModel.created_at,
                period_start,
                period_end,
            ),
        )
        .distinct()
    )
    for cid in (await session.scalars(action_stmt)).all():
        if cid is not None:
            company_ids.add(int(cid))

    marker_stmt = select(AnalyticsSummaryModel.metric_key).where(
        AnalyticsSummaryModel.scope_type == "user",
        AnalyticsSummaryModel.scope_id == user_id,
        AnalyticsSummaryModel.period_start.is_(None),
        AnalyticsSummaryModel.period_end.is_(None),
        AnalyticsSummaryModel.metric_key.like(f"{_PREFIX_COMPANY_MEMBER}%"),
        AnalyticsSummaryModel.metric_value > 0,
        *_build_datetime_period_filters(
            AnalyticsSummaryModel.calculated_at,
            period_start,
            period_end,
        ),
    )
    for key in (await session.scalars(marker_stmt)).all():
        rest = str(key)[len(_PREFIX_COMPANY_MEMBER) :]
        parts = rest.split(".", 1)
        if parts and parts[0].isdigit():
            company_ids.add(int(parts[0]))

    return company_ids


async def _resolve_user_projects_state(
    session: AsyncSession,
    *,
    user_id: int,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> tuple[list[int], dict[int, int], int, int, bool]:
    """Resolve user active project IDs and stored board counts for all-time or a period."""
    summary_repo = AnalyticsSummaryRepository(session)
    all_time_rows = await summary_repo.get_summary(
        scope_type="user",
        scope_id=user_id,
        period_start=None,
        period_end=None,
    )
    all_time_map = {row.metric_key: int(round(float(row.metric_value))) for row in all_time_rows}

    has_project_markers = any(k.startswith(_PREFIX_PROJECT_MEMBER) for k in all_time_map)
    active_project_ids: list[int] = sorted(
        int(k[len(_PREFIX_PROJECT_MEMBER) :])
        for k, v in all_time_map.items()
        if k.startswith(_PREFIX_PROJECT_MEMBER)
        and v > 0
        and k[len(_PREFIX_PROJECT_MEMBER) :].isdigit()
    )
    boards_by_project: dict[int, int] = {
        int(k[len(_PREFIX_PROJECT_BOARDS) :]): max(v, 0)
        for k, v in all_time_map.items()
        if k.startswith(_PREFIX_PROJECT_BOARDS) and k[len(_PREFIX_PROJECT_BOARDS) :].isdigit()
    }

    if period_start is not None or period_end is not None:
        effective_start = period_start or dt.date(1970, 1, 1)
        effective_end = period_end or get_current_analytics_date()
        period_pids = await _find_period_active_project_ids(
            session,
            user_id=user_id,
            period_start=effective_start,
            period_end=effective_end,
        )
        if has_project_markers:
            filtered_ids = sorted(set(active_project_ids) & period_pids)
        else:
            filtered_ids = sorted(period_pids)
        return filtered_ids, boards_by_project, len(filtered_ids), 0, True

    if has_project_markers:
        return active_project_ids, boards_by_project, len(active_project_ids), 0, True

    fallback_projects = max(all_time_map.get(_METRIC_ACTIVE_PROJECTS, 0), 0)
    fallback_boards = max(all_time_map.get(_METRIC_ACCESSIBLE_BOARDS, 0), 0)
    return [], {}, fallback_projects, fallback_boards, False


async def _resolve_user_company_roles_state(
    session: AsyncSession,
    *,
    user_id: int,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> tuple[dict[int, str], int, dict[str, int], bool]:
    """Resolve user company memberships and role distribution for all-time or a period."""
    summary_repo = AnalyticsSummaryRepository(session)
    all_time_rows = await summary_repo.get_summary(
        scope_type="user",
        scope_id=user_id,
        period_start=None,
        period_end=None,
    )
    all_time_map = {row.metric_key: int(round(float(row.metric_value))) for row in all_time_rows}

    has_company_markers = any(k.startswith(_PREFIX_COMPANY_MEMBER) for k in all_time_map)
    company_roles: dict[int, str] = {}
    for key, value in all_time_map.items():
        if not key.startswith(_PREFIX_COMPANY_MEMBER) or value <= 0:
            continue
        rest = key[len(_PREFIX_COMPANY_MEMBER) :]
        parts = rest.split(".", 1)
        if len(parts) == 2 and parts[0].isdigit() and parts[1]:
            company_roles[int(parts[0])] = parts[1]

    if period_start is not None or period_end is not None:
        effective_start = period_start or dt.date(1970, 1, 1)
        effective_end = period_end or get_current_analytics_date()
        period_cids = await _find_period_active_company_ids(
            session,
            user_id=user_id,
            period_start=effective_start,
            period_end=effective_end,
        )
        if has_company_markers:
            filtered_roles = {
                cid: role for cid, role in company_roles.items() if cid in period_cids
            }
        else:
            filtered_roles = {cid: "member" for cid in sorted(period_cids)}
        roles_dist = dict(sorted(Counter(filtered_roles.values()).items()))
        return filtered_roles, len(filtered_roles), roles_dist, True

    if has_company_markers:
        roles_dist = dict(sorted(Counter(company_roles.values()).items()))
        return company_roles, len(company_roles), roles_dist, True

    fallback_count = max(all_time_map.get(_METRIC_COMPANIES_COUNT, 0), 0)
    fallback_roles = {
        key[len(_PREFIX_COMPANY_ROLE) :]: value
        for key, value in sorted(all_time_map.items())
        if key.startswith(_PREFIX_COMPANY_ROLE) and value > 0
    }
    return {}, fallback_count, fallback_roles, False


async def fetch_user_summary_item(
    session: AsyncSession,
    *,
    user_id: int,
    period_start: dt.date | None,
    period_end: dt.date | None,
    php_client: PHPClient | None = None,
    token: str | None = None,
    redis_client: RedisClient | None = None,
) -> UserSummaryItem:
    """Build user analytics summary for the requested period."""
    calculator = SummaryCalculator(
        summary_repository=AnalyticsSummaryRepository(session),
        action_log_repository=ActionLogRepository(session),
        task_load_repository=UserTaskLoadRepository(session),
        ktu_repository=KtuRepository(session),
        redis_client=redis_client,
    )
    try:
        dto = await calculator.calculate_user_summary(
            user_id,
            period_start=period_start,
            period_end=period_end,
            use_cache=redis_client is not None,
            persist=False,
        )
        _, _, active_projects_count, _, _ = await _resolve_user_projects_state(
            session,
            user_id=user_id,
            period_start=period_start,
            period_end=period_end,
        )
        _, companies_count, _, _ = await _resolve_user_company_roles_state(
            session,
            user_id=user_id,
            period_start=period_start,
            period_end=period_end,
        )
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    ktu_items: list[UserKtuSummaryItem] = []
    for project_id, ktu_val in sorted(dto.ktu_by_project.items()):
        project_name: str | None = None
        if php_client is not None:
            try:
                project_data = await php_client.get_project(project_id, token=token)
                raw_name = project_data.get("name")
                if raw_name is not None:
                    project_name = str(raw_name)
            except PHPClientError:
                project_name = None
        ktu_items.append(
            UserKtuSummaryItem(
                projectId=project_id,
                projectName=project_name,
                ktu=round(float(ktu_val), 2),
            ),
        )

    return UserSummaryItem(
        userId=dto.user_id,
        totalActions=dto.total_actions,
        actionsByType=dto.actions_by_type,
        taskLoad=TaskLoadSnapshot(
            total=dto.total_tasks,
            active=dto.active_tasks,
            completed=dto.completed_tasks,
        ),
        activeProjects=active_projects_count,
        companies=companies_count,
        ktuSummary=ktu_items,
        periodStart=period_start,
        periodEnd=period_end,
    )


async def fetch_user_task_load_item(
    session: AsyncSession,
    *,
    user_id: int,
    project_id: int | None,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> UserTaskLoadItem:
    """Build current, average, and daily task load dynamics for a user."""
    load_repo = UserTaskLoadRepository(session)
    try:
        dynamics = await load_repo.get_dynamics(
            user_id=user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
        avg_load = await load_repo.get_average_load(
            user_id=user_id,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
        )
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    if dynamics:
        latest = dynamics[-1]
        current = TaskLoadSnapshot(
            total=latest.total_tasks,
            active=latest.active_tasks,
            completed=latest.completed_tasks,
        )
        avg_total = round(avg_load.avg_total_tasks, 2)
        avg_active = round(avg_load.avg_active_tasks, 2)
        avg_completed = round(avg_load.avg_completed_tasks, 2)
        history = [
            UserTaskLoadDayItem(
                date=row.date,
                projectId=row.project_id,
                totalTasks=row.total_tasks,
                activeTasks=row.active_tasks,
                completedTasks=row.completed_tasks,
            )
            for row in dynamics
        ]
    else:
        current = TaskLoadSnapshot(total=0, active=0, completed=0)
        avg_total = 0.0
        avg_active = 0.0
        avg_completed = 0.0
        history = []

        if project_id is None:
            summary_item = await fetch_user_summary_item(
                session,
                user_id=user_id,
                period_start=period_start,
                period_end=period_end,
            )
            current = summary_item.taskLoad
            avg_total = float(current.total)
            avg_active = float(current.active)
            avg_completed = float(current.completed)

    return UserTaskLoadItem(
        userId=user_id,
        current=current,
        avgTotalTasks=avg_total,
        avgActiveTasks=avg_active,
        avgCompletedTasks=avg_completed,
        history=history,
        periodStart=period_start,
        periodEnd=period_end,
    )


async def fetch_user_projects_item(
    session: AsyncSession,
    *,
    user_id: int,
    period_start: dt.date | None,
    period_end: dt.date | None,
    php_client: PHPClient | None = None,
    token: str | None = None,
) -> UserProjectsItem:
    """Return active projects and accessible boards count for a user."""
    try:
        (
            project_ids,
            boards_by_project,
            active_projects_count,
            fallback_boards,
            has_explicit_ids,
        ) = await _resolve_user_projects_state(
            session,
            user_id=user_id,
            period_start=period_start,
            period_end=period_end,
        )
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    if not has_explicit_ids:
        return UserProjectsItem(
            userId=user_id,
            activeProjects=active_projects_count,
            accessibleBoards=fallback_boards,
            projectIds=[],
        )

    accessible_boards = 0
    for pid in project_ids:
        if pid in boards_by_project:
            accessible_boards += boards_by_project[pid]
            continue

        if php_client is None:
            raise ServiceUnavailableError("PHP backend client is unavailable")

        try:
            boards = await php_client.get_project_boards(pid, token=token)
        except PHPUnauthorizedError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication token",
            ) from exc
        except PHPForbiddenError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied to project {pid} boards",
            ) from exc
        except PHPNotFoundError as exc:
            raise EntityNotFoundError("Project", pid) from exc
        except PHPClientError as exc:
            raise ServiceUnavailableError(
                "Unable to load project boards from PHP backend",
            ) from exc

        accessible_boards += len(boards)

    return UserProjectsItem(
        userId=user_id,
        activeProjects=active_projects_count,
        accessibleBoards=accessible_boards,
        projectIds=project_ids,
    )


async def fetch_user_companies_item(
    session: AsyncSession,
    *,
    user_id: int,
    period_start: dt.date | None,
    period_end: dt.date | None,
    php_client: PHPClient | None = None,
    token: str | None = None,
) -> UserCompaniesItem:
    """Return user companies count, roles, and role distribution."""
    try:
        (
            company_roles,
            companies_count,
            roles_distribution,
            has_explicit_companies,
        ) = await _resolve_user_company_roles_state(
            session,
            user_id=user_id,
            period_start=period_start,
            period_end=period_end,
        )
    except (SQLAlchemyError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MySQL unavailable",
        ) from exc

    if not has_explicit_companies:
        return UserCompaniesItem(
            userId=user_id,
            companiesCount=companies_count,
            rolesDistribution=roles_distribution,
            companies=[],
        )

    companies_list: list[UserCompanyRoleItem] = []
    for cid in sorted(company_roles.keys()):
        role = company_roles[cid]
        company_name: str | None = None
        if php_client is not None:
            try:
                company_data = await php_client.get_company(cid, token=token)
                raw_name = company_data.get("name")
                if raw_name is not None:
                    company_name = str(raw_name)
            except PHPClientError:
                company_name = None
        companies_list.append(
            UserCompanyRoleItem(
                companyId=cid,
                companyName=company_name,
                role=role,
            ),
        )

    return UserCompaniesItem(
        userId=user_id,
        companiesCount=companies_count,
        rolesDistribution=roles_distribution,
        companies=companies_list,
    )


@router.get(
    "/{userId}/summary",
    response_model=UserSummaryResponse,
    responses=_USER_RESPONSES,
)
async def get_user_summary(
    request: Request,
    userId: int = Path(..., ge=1),
    period: PeriodParams = Depends(get_period_params),
    current_user: CurrentUser = Depends(verify_user_access),
    session: AsyncSession = Depends(get_db_session),
    php_client: PHPClient = Depends(get_php_client),
) -> UserSummaryResponse:
    """Return user analytics summary for the requested period."""
    item = await fetch_user_summary_item(
        session,
        user_id=userId,
        period_start=period.periodStart,
        period_end=period.periodEnd,
        php_client=php_client,
        token=current_user.raw_token,
        redis_client=_get_optional_redis_client(request),
    )
    return UserSummaryResponse(item=item)


@router.get(
    "/{userId}/actions",
    response_model=UserActionsResponse,
    responses={**_USER_RESPONSES, 422: {"description": "Invalid pagination or path parameters"}},
)
async def get_user_actions(
    userId: int = Path(..., ge=1),
    page: int = Query(default=1, ge=1),
    perPage: int | None = Query(default=None, ge=1, le=100),
    limit: int = Query(default=50, ge=1, le=100, include_in_schema=False),
    per_page: int | None = Query(default=None, ge=1, le=100, include_in_schema=False),
    actionType: str | None = Query(default=None),
    projectId: int | None = Query(default=None, ge=1),
    boardId: int | None = Query(default=None, ge=1),
    companyId: int | None = Query(default=None, ge=1),
    period: PeriodParams = Depends(get_period_params),
    _user: CurrentUser = Depends(verify_user_access),
    session: AsyncSession = Depends(get_db_session),
) -> UserActionsResponse:
    """Return paginated user action log with period and entity filters."""
    effective_limit = (
        perPage if perPage is not None else (per_page if per_page is not None else limit)
    )
    try:
        page_data = await ActionLogRepository(session).list_actions(
            user_id=userId,
            company_id=companyId,
            project_id=projectId,
            board_id=boardId,
            action_type=actionType,
            period_start=period.periodStart,
            period_end=period.periodEnd,
            page=page,
            limit=effective_limit,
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
    return UserActionsResponse(
        items=items,
        meta=PaginationMeta(
            total=page_data.total,
            page=page_data.page,
            limit=page_data.limit,
            pages=pages,
        ),
    )


@router.get(
    "/{userId}/task-load",
    response_model=UserTaskLoadResponse,
    responses=_USER_RESPONSES,
)
async def get_user_task_load(
    userId: int = Path(..., ge=1),
    projectId: int | None = Query(default=None, ge=1),
    period: PeriodParams = Depends(get_period_params),
    _user: CurrentUser = Depends(verify_user_access),
    session: AsyncSession = Depends(get_db_session),
) -> UserTaskLoadResponse:
    """Return current, average, and daily task load dynamics for a user."""
    item = await fetch_user_task_load_item(
        session,
        user_id=userId,
        project_id=projectId,
        period_start=period.periodStart,
        period_end=period.periodEnd,
    )
    return UserTaskLoadResponse(item=item)


@router.get(
    "/{userId}/projects",
    response_model=UserProjectsResponse,
    responses=_USER_RESPONSES,
)
async def get_user_projects(
    userId: int = Path(..., ge=1),
    period: PeriodParams = Depends(get_period_params),
    current_user: CurrentUser = Depends(verify_user_access),
    session: AsyncSession = Depends(get_db_session),
    php_client: PHPClient = Depends(get_php_client),
) -> UserProjectsResponse:
    """Return active projects and accessible boards count for a user."""
    item = await fetch_user_projects_item(
        session,
        user_id=userId,
        period_start=period.periodStart,
        period_end=period.periodEnd,
        php_client=php_client,
        token=current_user.raw_token,
    )
    return UserProjectsResponse(item=item)


@router.get(
    "/{userId}/companies",
    response_model=UserCompaniesResponse,
    responses=_USER_RESPONSES,
)
async def get_user_companies(
    userId: int = Path(..., ge=1),
    period: PeriodParams = Depends(get_period_params),
    current_user: CurrentUser = Depends(verify_user_access),
    session: AsyncSession = Depends(get_db_session),
    php_client: PHPClient = Depends(get_php_client),
) -> UserCompaniesResponse:
    """Return user companies count, roles, and role distribution for a period."""
    item = await fetch_user_companies_item(
        session,
        user_id=userId,
        period_start=period.periodStart,
        period_end=period.periodEnd,
        php_client=php_client,
        token=current_user.raw_token,
    )
    return UserCompaniesResponse(item=item)
