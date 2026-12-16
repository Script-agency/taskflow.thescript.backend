from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    UserTaskLoadModel,
)
from app.infrastructure.php_client import PHPClient, PHPClientError, PHPNotFoundError
from app.orchestration.rebuild.contracts import (
    DWELL_TIME_EVENTS,
    ENTITY_TASK,
    EVENT_TASK_ASSIGNED,
    EVENT_TASK_CREATED,
    EVENT_TASK_DELETED,
    EVENT_TASK_MOVED,
    EVENT_TASK_RESTORED,
    MARKER_DATES,
    SQL_CHUNK_SIZE,
    TASK_LOAD_DEDUP_DATE,
    TASK_STATE_MARKER_DATE,
    RebuildDataError,
    parse_int,
    parse_positive_int,
)
from app.orchestration.rebuild.historical_solver import (
    UserLoadSeries,
    solve_project_unknown_assignees,
)
from app.orchestration.rebuild.storage import (
    build_action_log_filters,
    load_task_state_map,
)

_LIFECYCLE_EVENTS: tuple[str, ...] = (
    EVENT_TASK_CREATED,
    EVENT_TASK_MOVED,
    EVENT_TASK_ASSIGNED,
    EVENT_TASK_DELETED,
    EVENT_TASK_RESTORED,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ExistingProjectTaskStates:
    """Снимок служебных маркеров `task_state.*` задач проекта до очистки таблиц."""

    assignees: dict[int, int]
    processed_created_tasks: set[int]
    max_calculated_at: dict[int, dt.datetime]


def is_legacy_task_created_row(row: ActionLogModel) -> bool:
    """Проверяет, является ли событие историческим `TaskCreated` без поля `assignedTo`."""
    if row.action_type != EVENT_TASK_CREATED or row.entity_type != ENTITY_TASK:
        return False
    metadata: Mapping[str, Any] = row.metadata_ if isinstance(row.metadata_, Mapping) else {}
    return "assignedTo" not in metadata and parse_int(metadata, "column_id") is not None


async def resolve_final_columns(
    php_client: PHPClient | None,
    *,
    board_id: int | None,
    project_id: int | None,
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    token: str | None,
) -> frozenset[int]:
    """Загружает и кэширует ID финальных колонок доски/проекта из PHP BoardColumnDto."""
    if php_client is None:
        return frozenset()

    cache_key: tuple[str, int] | None = None
    if board_id is not None:
        cache_key = ("board", board_id)
    elif project_id is not None:
        cache_key = ("project", project_id)
    if cache_key is None:
        return frozenset()

    cached = final_columns_cache.get(cache_key)
    if cached is not None:
        return cached

    columns = (
        await php_client.get_board_columns(board_id, token=token)
        if board_id is not None
        else await php_client.get_project_columns(cast(int, project_id), token=token)
    )
    final_ids = frozenset(
        col_id
        for col in columns
        if (col_id := parse_int(col, "id")) is not None and bool(col.get("isFinal", False))
    )
    final_columns_cache[cache_key] = final_ids
    return final_ids


async def resolve_historical_created_assignee(
    session: AsyncSession,
    php_client: PHPClient | None,
    *,
    row: ActionLogModel,
    created_assignee_cache: dict[int, int | None],
    token: str | None,
) -> int | None:
    """Возвращает предразрешённого исполнителя исторического `TaskCreated` без потери данных."""
    if row.id in created_assignee_cache:
        return created_assignee_cache[row.id]

    if row.entity_type != ENTITY_TASK:
        created_assignee_cache[row.id] = None
        return None

    has_later_assign_stmt = (
        select(ActionLogModel.id)
        .where(
            ActionLogModel.entity_type == ENTITY_TASK,
            ActionLogModel.entity_id == row.entity_id,
            ActionLogModel.action_type == EVENT_TASK_ASSIGNED,
            or_(
                ActionLogModel.created_at > row.created_at,
                and_(
                    ActionLogModel.created_at == row.created_at,
                    ActionLogModel.id > row.id,
                ),
            ),
        )
        .limit(1)
    )
    if (await session.scalar(has_later_assign_stmt)) is not None:
        raise RebuildDataError(
            f"Cannot reliably recover historical assignee for TaskCreated "
            f"(action_log id={row.id}, task_id={row.entity_id}) prior to reassignment",
        )

    not_found_exc: PHPNotFoundError | None = None
    if php_client is not None:
        try:
            task_data = await php_client.get_task(row.entity_id, token=token)
        except PHPNotFoundError as exc:
            not_found_exc = exc
        else:
            resolved = parse_positive_int(task_data, "assignedTo")
            created_assignee_cache[row.id] = resolved
            return resolved

    state_map = await load_task_state_map(session, row.entity_id)
    if "task_state.assignee_id" in state_map:
        raw_assignee = state_map["task_state.assignee_id"]
        resolved = raw_assignee if raw_assignee > 0 else None
        created_assignee_cache[row.id] = resolved
        return resolved

    if not_found_exc is not None:
        raise PHPNotFoundError(
            f"Cannot recover historical assignee for TaskCreated "
            f"(action_log id={row.id}, task_id={row.entity_id}): "
            "task not found in PHP backend (404) and no prior analytics state exists",
        ) from not_found_exc

    raise RebuildDataError(
        f"Cannot recover historical assignee for TaskCreated "
        f"(action_log id={row.id}, task_id={row.entity_id}) without PHP backend",
    )


async def _collect_target_legacy_rows(
    session: AsyncSession,
    *,
    project_id: int | None,
    period_start: dt.date | None,
    period_end: dt.date | None,
    batch_size: int,
) -> list[ActionLogModel]:
    """Собирает все исторические `TaskCreated` без `assignedTo`, затрагиваемые пересчётом."""
    is_full = project_id is None and period_start is None and period_end is None
    if is_full:
        legacy_rows: list[ActionLogModel] = []
        last_dt: dt.datetime | None = None
        last_id: int | None = None
        while True:
            filters: list[ColumnElement[bool]] = [
                ActionLogModel.entity_type == ENTITY_TASK,
                ActionLogModel.action_type == EVENT_TASK_CREATED,
            ]
            if last_dt is not None and last_id is not None:
                filters.append(
                    or_(
                        ActionLogModel.created_at > last_dt,
                        and_(
                            ActionLogModel.created_at == last_dt,
                            ActionLogModel.id > last_id,
                        ),
                    ),
                )
            stmt = (
                select(ActionLogModel)
                .where(*filters)
                .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                .limit(batch_size)
            )
            batch = list((await session.scalars(stmt)).all())
            if not batch:
                break
            legacy_rows.extend(row for row in batch if is_legacy_task_created_row(row))
            last_dt = batch[-1].created_at
            last_id = batch[-1].id
        return legacy_rows

    relevant_task_ids: set[int] = set()
    scope_dates: set[dt.date] = set()
    base_filters = build_action_log_filters(
        project_id=project_id,
        period_start=period_start,
        period_end=period_end,
    )
    last_dt = None
    last_id = None
    while True:
        page_filters = list(base_filters)
        if last_dt is not None and last_id is not None:
            page_filters.append(
                or_(
                    ActionLogModel.created_at > last_dt,
                    and_(
                        ActionLogModel.created_at == last_dt,
                        ActionLogModel.id > last_id,
                    ),
                ),
            )
        scan_stmt = (
            select(
                ActionLogModel.id,
                ActionLogModel.created_at,
                ActionLogModel.entity_type,
                ActionLogModel.entity_id,
            )
            .where(*page_filters)
            .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
            .limit(batch_size)
        )
        rows = (await session.execute(scan_stmt)).all()
        if not rows:
            break
        for _row_id, row_dt, row_etype, row_eid in rows:
            scope_dates.add(row_dt.date())
            if str(row_etype) == ENTITY_TASK:
                relevant_task_ids.add(int(row_eid))
        last_id = int(rows[-1][0])
        last_dt = rows[-1][1]

    if project_id is not None:
        existing_dates_filters: list[ColumnElement[bool]] = [
            AnalyticsSummaryModel.scope_type == "project",
            AnalyticsSummaryModel.scope_id == project_id,
            AnalyticsSummaryModel.period_start.is_not(None),
            AnalyticsSummaryModel.period_start.notin_(MARKER_DATES),
        ]
        if period_start is not None:
            existing_dates_filters.append(AnalyticsSummaryModel.period_start >= period_start)
        if period_end is not None:
            existing_dates_filters.append(AnalyticsSummaryModel.period_end <= period_end)
        existing_dates_stmt = (
            select(AnalyticsSummaryModel.period_start).where(*existing_dates_filters).distinct()
        )
        existing_dates = (await session.scalars(existing_dates_stmt)).all()
        scope_dates.update(day for day in existing_dates if day is not None)

        for day in sorted(scope_dates):
            day_start = dt.datetime.combine(day, dt.time.min)
            day_end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min)
            day_tasks_stmt = (
                select(ActionLogModel.entity_id)
                .where(
                    ActionLogModel.entity_type == ENTITY_TASK,
                    ActionLogModel.created_at >= day_start,
                    ActionLogModel.created_at < day_end,
                )
                .distinct()
            )
            day_tasks = (await session.scalars(day_tasks_stmt)).all()
            relevant_task_ids.update(int(tid) for tid in day_tasks if tid is not None)

    if not relevant_task_ids:
        return []

    scoped_legacy: list[ActionLogModel] = []
    sorted_tids = sorted(relevant_task_ids)
    for idx in range(0, len(sorted_tids), SQL_CHUNK_SIZE):
        chunk = sorted_tids[idx : idx + SQL_CHUNK_SIZE]
        created_stmt = (
            select(ActionLogModel)
            .where(
                ActionLogModel.entity_type == ENTITY_TASK,
                ActionLogModel.action_type == EVENT_TASK_CREATED,
                ActionLogModel.entity_id.in_(chunk),
            )
            .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
        )
        created_rows = (await session.scalars(created_stmt)).all()
        scoped_legacy.extend(row for row in created_rows if is_legacy_task_created_row(row))
    return scoped_legacy


async def _fetch_project_lifecycle_events(
    session: AsyncSession,
    *,
    project_id: int | None,
    batch_size: int,
    max_date: dt.date | None = None,
) -> list[ActionLogModel]:
    """Загружает хронологическую историю жизненных циклов задач проекта до `max_date`."""
    events: list[ActionLogModel] = []
    last_dt: dt.datetime | None = None
    last_id: int | None = None
    if project_id is None:
        proj_cond: ColumnElement[bool] = ActionLogModel.project_id.is_(None)
    else:
        proj_cond = ActionLogModel.project_id == project_id
    max_dt_exclusive = (
        dt.datetime.combine(max_date + dt.timedelta(days=1), dt.time.min)
        if max_date is not None
        else None
    )
    while True:
        filters: list[ColumnElement[bool]] = [
            ActionLogModel.entity_type == ENTITY_TASK,
            proj_cond,
            ActionLogModel.action_type.in_(_LIFECYCLE_EVENTS),
        ]
        if max_dt_exclusive is not None:
            filters.append(ActionLogModel.created_at < max_dt_exclusive)
        if last_dt is not None and last_id is not None:
            filters.append(
                or_(
                    ActionLogModel.created_at > last_dt,
                    and_(
                        ActionLogModel.created_at == last_dt,
                        ActionLogModel.id > last_id,
                    ),
                ),
            )
        stmt = (
            select(ActionLogModel)
            .where(*filters)
            .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
            .limit(batch_size)
        )
        batch = list((await session.scalars(stmt)).all())
        if not batch:
            break
        events.extend(batch)
        last_dt = batch[-1].created_at
        last_id = batch[-1].id
    return events


async def _load_last_lifecycle_event_dates(
    session: AsyncSession,
    *,
    task_ids: set[int],
) -> dict[int, dt.date]:
    """Находит дату последнего жизненного события для указанных задач."""
    if not task_ids:
        return {}
    last_dates: dict[int, dt.date] = {}
    sorted_tids = sorted(task_ids)
    for idx in range(0, len(sorted_tids), SQL_CHUNK_SIZE):
        chunk = sorted_tids[idx : idx + SQL_CHUNK_SIZE]
        stmt = (
            select(ActionLogModel.entity_id, func.max(ActionLogModel.created_at))
            .where(
                ActionLogModel.entity_type == ENTITY_TASK,
                ActionLogModel.entity_id.in_(chunk),
                ActionLogModel.action_type.in_(_LIFECYCLE_EVENTS),
            )
            .group_by(ActionLogModel.entity_id)
        )
        for entity_id, max_dt in (await session.execute(stmt)).all():
            if max_dt is not None:
                last_dates[int(entity_id)] = max_dt.date()
    return last_dates


async def _load_existing_project_task_states(
    session: AsyncSession,
    *,
    task_ids: set[int],
) -> _ExistingProjectTaskStates:
    """Читает существующие маркеры `task_state.*` для задач проекта до очистки таблиц."""
    assignees: dict[int, int] = {}
    processed_created_tasks: set[int] = set()
    max_calculated_at: dict[int, dt.datetime] = {}

    sorted_tids = sorted(task_ids)
    for idx in range(0, len(sorted_tids), SQL_CHUNK_SIZE):
        chunk = sorted_tids[idx : idx + SQL_CHUNK_SIZE]
        state_stmt = select(AnalyticsSummaryModel).where(
            AnalyticsSummaryModel.scope_type == "system",
            AnalyticsSummaryModel.scope_id.in_(chunk),
            AnalyticsSummaryModel.period_start == TASK_STATE_MARKER_DATE,
            AnalyticsSummaryModel.period_end == TASK_STATE_MARKER_DATE,
        )
        rows = (await session.scalars(state_stmt)).all()
        for row in rows:
            tid = int(row.scope_id)
            prev_dt = max_calculated_at.get(tid)
            if prev_dt is None or row.calculated_at > prev_dt:
                max_calculated_at[tid] = row.calculated_at
            if row.metric_key == "task_state.assignee_id":
                assignees[tid] = int(round(float(row.metric_value)))
            elif row.metric_key == "task_state.created_ts":
                processed_created_tasks.add(tid)

    return _ExistingProjectTaskStates(
        assignees=assignees,
        processed_created_tasks=processed_created_tasks,
        max_calculated_at=max_calculated_at,
    )


async def _load_first_later_assign_dates(
    session: AsyncSession,
    *,
    legacy_rows: Sequence[ActionLogModel],
) -> dict[int, dt.date]:
    """Находит дату первого последующего `TaskAssigned` для каждого исторического `TaskCreated`."""
    if not legacy_rows:
        return {}
    task_ids = sorted({row.entity_id for row in legacy_rows})
    assign_by_task: dict[int, list[tuple[dt.datetime, int]]] = {}
    for idx in range(0, len(task_ids), SQL_CHUNK_SIZE):
        chunk = task_ids[idx : idx + SQL_CHUNK_SIZE]
        assign_stmt = (
            select(ActionLogModel)
            .where(
                ActionLogModel.entity_type == ENTITY_TASK,
                ActionLogModel.action_type == EVENT_TASK_ASSIGNED,
                ActionLogModel.entity_id.in_(chunk),
            )
            .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
        )
        rows = (await session.scalars(assign_stmt)).all()
        for assign_row in rows:
            raw_meta = assign_row.metadata_
            meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
            try:
                parse_int(meta, "assignedTo", strict=True)
            except ValueError:
                continue
            assign_by_task.setdefault(assign_row.entity_id, []).append(
                (assign_row.created_at, assign_row.id),
            )

    first_assign_dates: dict[int, dt.date] = {}
    for row in legacy_rows:
        for assign_dt, assign_id in assign_by_task.get(row.entity_id, ()):
            if (assign_dt, assign_id) > (row.created_at, row.id):
                first_assign_dates[row.id] = assign_dt.date()
                break
    return first_assign_dates


async def _load_observed_project_load(
    session: AsyncSession,
    *,
    project_id: int | None,
    max_date: dt.date,
) -> dict[int, UserLoadSeries]:
    """Читает фактические дневные срезы `analytics_user_task_load` проекта до `max_date`."""
    if project_id is None:
        proj_cond: ColumnElement[bool] = UserTaskLoadModel.project_id.is_(None)
    else:
        proj_cond = UserTaskLoadModel.project_id == project_id
    load_stmt = (
        select(UserTaskLoadModel)
        .where(proj_cond, UserTaskLoadModel.date <= max_date)
        .order_by(
            UserTaskLoadModel.user_id.asc(),
            UserTaskLoadModel.date.asc(),
            UserTaskLoadModel.id.asc(),
        )
    )
    rows = (await session.scalars(load_stmt)).all()
    observed: dict[int, UserLoadSeries] = {}
    for row in rows:
        if row.user_id > 0:
            observed.setdefault(int(row.user_id), {})[row.date] = (
                int(row.total_tasks),
                int(row.active_tasks),
                int(row.completed_tasks),
            )
    return observed


async def _can_trust_empty_task_load_for_unassigned(
    session: AsyncSession,
    *,
    creation_dates: set[dt.date],
) -> bool:
    """Проверяет, что пустой `user_task_load` действительно отражает `assignedTo=None`."""
    dedup_stmt = (
        select(AnalyticsSummaryModel.id)
        .where(
            AnalyticsSummaryModel.scope_type == "system",
            AnalyticsSummaryModel.period_start == TASK_LOAD_DEDUP_DATE,
            AnalyticsSummaryModel.period_end == TASK_LOAD_DEDUP_DATE,
        )
        .limit(1)
    )
    has_tl_dedup = (await session.scalar(dedup_stmt)) is not None
    if has_tl_dedup or not creation_dates:
        return True

    sorted_dates = sorted(creation_dates)
    user_tasks_stmt = (
        select(AnalyticsSummaryModel.id)
        .where(
            AnalyticsSummaryModel.scope_type == "user",
            AnalyticsSummaryModel.metric_key == "total_tasks",
            AnalyticsSummaryModel.period_start.in_(sorted_dates),
            AnalyticsSummaryModel.period_end.in_(sorted_dates),
            AnalyticsSummaryModel.metric_value != 0,
        )
        .limit(1)
    )
    return (await session.scalar(user_tasks_stmt)) is None


async def _solve_project_targets_at_cutoff(
    session: AsyncSession,
    php_client: PHPClient | None,
    *,
    proj_id: int | None,
    cutoff_date: dt.date,
    proj_target_ids: set[int],
    unresolved_targets: Sequence[ActionLogModel],
    target_first_assign_dates: Mapping[int, dt.date],
    proj_assignee_cache: dict[int, int | None],
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    token: str | None,
    batch_size: int,
) -> list[dict[int, int | None]]:
    """Решает неизвестных исполнителей целевых задач на срезе проекта до `cutoff_date`."""
    project_events = await _fetch_project_lifecycle_events(
        session,
        project_id=proj_id,
        batch_size=batch_size,
        max_date=cutoff_date,
    )
    proj_legacy_rows = [row for row in project_events if is_legacy_task_created_row(row)]
    if not proj_legacy_rows:
        return []

    all_proj_task_ids = {ev.entity_id for ev in project_events}
    existing_states = await _load_existing_project_task_states(
        session,
        task_ids=all_proj_task_ids,
    )

    non_target_legacy_rows = [row for row in proj_legacy_rows if row.id not in proj_target_ids]
    first_assign_dates: dict[int, dt.date] = dict(target_first_assign_dates)
    if non_target_legacy_rows:
        first_assign_dates.update(
            await _load_first_later_assign_dates(
                session,
                legacy_rows=non_target_legacy_rows,
            ),
        )

    unresolved_target_ids = {row.id for row in unresolved_targets}
    unknown_rows: list[ActionLogModel] = []

    for row in proj_legacy_rows:
        if row.id in proj_assignee_cache:
            continue
        if row.id in unresolved_target_ids or row.id in first_assign_dates:
            unknown_rows.append(row)
            continue

        # Для вспомогательной (нецелевой) задачи сначала используем сохранённое
        # состояние task_state.*, чтобы не запрашивать PHP по посторонним задачам.
        if row.entity_id in existing_states.assignees:
            raw_assignee = existing_states.assignees[row.entity_id]
            proj_assignee_cache[row.id] = raw_assignee if raw_assignee > 0 else None
            continue

        if php_client is not None:
            try:
                task_data = await php_client.get_task(row.entity_id, token=token)
            except PHPClientError as exc:
                logger.warning(
                    "Ignoring PHP error for non-target historical task_id=%d "
                    "(action_log id=%d) during scoped rebuild: %s",
                    row.entity_id,
                    row.id,
                    exc,
                )
            else:
                proj_assignee_cache[row.id] = parse_positive_int(task_data, "assignedTo")
                continue

        unknown_rows.append(row)

    for ev in project_events:
        if ev.action_type in DWELL_TIME_EVENTS:
            await resolve_final_columns(
                php_client,
                board_id=ev.board_id,
                project_id=ev.project_id,
                final_columns_cache=final_columns_cache,
                token=token,
            )

    obs_by_user = await _load_observed_project_load(
        session,
        project_id=proj_id,
        max_date=cutoff_date,
    )
    can_trust_empty = True
    if not obs_by_user:
        can_trust_empty = await _can_trust_empty_task_load_for_unassigned(
            session,
            creation_dates={row.created_at.date() for row in unknown_rows},
        )
    allow_unassigned_row_ids: set[int] = set()
    if can_trust_empty:
        allow_unassigned_row_ids = {
            row.id
            for row in unknown_rows
            if row.entity_id in existing_states.processed_created_tasks
        }

    solutions = solve_project_unknown_assignees(
        events=project_events,
        unknown_rows=unknown_rows,
        target_row_ids=unresolved_target_ids,
        obs_by_user=obs_by_user,
        allow_unassigned_row_ids=allow_unassigned_row_ids,
        first_assign_dates=first_assign_dates,
        created_assignee_cache=proj_assignee_cache,
        final_columns_cache=final_columns_cache,
    )

    if not solutions and existing_states.max_calculated_at:
        processed_events = [
            ev
            for ev in project_events
            if ev.entity_id in existing_states.max_calculated_at
            and ev.created_at <= existing_states.max_calculated_at[ev.entity_id]
        ]
        processed_unknown_rows = [
            row
            for row in unknown_rows
            if row.id in unresolved_target_ids
            or (
                row.entity_id in existing_states.max_calculated_at
                and row.created_at <= existing_states.max_calculated_at[row.entity_id]
            )
        ]
        solutions = solve_project_unknown_assignees(
            events=processed_events,
            unknown_rows=processed_unknown_rows,
            target_row_ids=unresolved_target_ids,
            obs_by_user=obs_by_user,
            allow_unassigned_row_ids=allow_unassigned_row_ids,
            first_assign_dates=first_assign_dates,
            created_assignee_cache=proj_assignee_cache,
            final_columns_cache=final_columns_cache,
        )

    return solutions


async def prepopulate_historical_assignees(
    session: AsyncSession,
    php_client: PHPClient | None,
    *,
    project_id: int | None,
    period_start: dt.date | None,
    period_end: dt.date | None,
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    token: str | None,
    batch_size: int,
) -> dict[int, int | None]:
    """Восстанавливает исполнителей старых `TaskCreated` до очистки производных таблиц."""
    target_legacy_rows = await _collect_target_legacy_rows(
        session,
        project_id=project_id,
        period_start=period_start,
        period_end=period_end,
        batch_size=batch_size,
    )
    if not target_legacy_rows:
        return {}

    created_assignee_cache: dict[int, int | None] = {}
    targets_by_project: dict[int | None, list[ActionLogModel]] = {}
    for row in target_legacy_rows:
        targets_by_project.setdefault(row.project_id, []).append(row)

    has_none_project = None in targets_by_project
    int_projects = sorted(pid for pid in targets_by_project if pid is not None)
    ordered_projects: list[int | None] = [None] if has_none_project else []
    ordered_projects.extend(int_projects)

    for proj_id in ordered_projects:
        proj_target_rows = targets_by_project[proj_id]
        proj_target_ids = {row.id for row in proj_target_rows}
        proj_target_task_ids = {row.entity_id for row in proj_target_rows}

        target_existing_states = await _load_existing_project_task_states(
            session,
            task_ids=proj_target_task_ids,
        )
        target_first_assign_dates = await _load_first_later_assign_dates(
            session,
            legacy_rows=proj_target_rows,
        )

        unresolved_targets: list[ActionLogModel] = []
        not_found_errors: dict[int, PHPNotFoundError] = {}

        for row in proj_target_rows:
            if row.id in target_first_assign_dates:
                unresolved_targets.append(row)
                continue

            if php_client is not None:
                try:
                    task_data = await php_client.get_task(row.entity_id, token=token)
                except PHPNotFoundError as exc:
                    not_found_errors[row.id] = exc
                else:
                    created_assignee_cache[row.id] = parse_positive_int(task_data, "assignedTo")
                    continue

            if row.entity_id in target_existing_states.assignees:
                raw_assignee = target_existing_states.assignees[row.entity_id]
                created_assignee_cache[row.id] = raw_assignee if raw_assignee > 0 else None
                continue

            unresolved_targets.append(row)

        if not unresolved_targets:
            continue

        unreassigned_target_task_ids = {
            row.entity_id for row in unresolved_targets if row.id not in target_first_assign_dates
        }
        last_target_event_dates = await _load_last_lifecycle_event_dates(
            session,
            task_ids=unreassigned_target_task_ids,
        )
        dependency_cutoff = max(
            target_first_assign_dates.get(
                row.id,
                last_target_event_dates.get(row.entity_id, row.created_at.date()),
            )
            for row in unresolved_targets
        )
        max_target_created_date = max(row.created_at.date() for row in unresolved_targets)

        candidate_cutoffs: list[dt.date] = []
        if period_end is not None:
            period_cutoff = max(period_end, max_target_created_date)
            if period_cutoff < dependency_cutoff:
                candidate_cutoffs.append(period_cutoff)
        candidate_cutoffs.append(dependency_cutoff)

        proj_assignee_cache: dict[int, int | None] = {
            row.id: created_assignee_cache[row.id]
            for row in proj_target_rows
            if row.id in created_assignee_cache
        }
        solutions: list[dict[int, int | None]] = []
        for cutoff_date in candidate_cutoffs:
            solutions = await _solve_project_targets_at_cutoff(
                session,
                php_client,
                proj_id=proj_id,
                cutoff_date=cutoff_date,
                proj_target_ids=proj_target_ids,
                unresolved_targets=unresolved_targets,
                target_first_assign_dates=target_first_assign_dates,
                proj_assignee_cache=proj_assignee_cache,
                final_columns_cache=final_columns_cache,
                token=token,
                batch_size=batch_size,
            )
            if len(solutions) <= 1:
                break

        if len(solutions) != 1:
            for target_row in unresolved_targets:
                if target_row.id in not_found_errors:
                    raise PHPNotFoundError(
                        f"Cannot recover historical assignee for TaskCreated "
                        f"(action_log id={target_row.id}, task_id={target_row.entity_id}): "
                        "task not found in PHP backend (404) and no prior analytics state exists",
                    ) from not_found_errors[target_row.id]
            reason = (
                "multiple ambiguous historical assignees match existing metrics"
                if len(solutions) > 1
                else "original assignee cannot be reliably determined from available data"
            )
            sample = unresolved_targets[0]
            raise RebuildDataError(
                f"Cannot reliably recover historical assignee for TaskCreated "
                f"(action_log id={sample.id}, task_id={sample.entity_id}): {reason}",
            )

        created_assignee_cache.update(
            {
                row_id: assignee
                for row_id, assignee in solutions[0].items()
                if row_id in proj_target_ids
            },
        )

    return created_assignee_cache
