from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Mapping, Sequence
from typing import Any, cast

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.calculators.dwell_time import DwellTimeCalculator
from app.calculators.summary import SummaryCalculator
from app.calculators.task_load import TaskLoadCalculator
from app.infrastructure.db import ActionLogModel, TaskDwellTimeModel
from app.infrastructure.php_client import PHPClient, PHPNotFoundError
from app.infrastructure.repositories import (
    AnalyticsSummaryRepository,
    ScopeType,
    TaskDwellTimeRepository,
)
from app.orchestration.rebuild.contracts import (
    DWELL_TIME_EVENTS,
    ENTITY_TASK,
    EVENT_TASK_ASSIGNED,
    EVENT_TASK_CREATED,
    EVENT_TASK_DELETED,
    EVENT_TASK_MOVED,
    EVENT_TASK_RESTORED,
    SQL_CHUNK_SIZE,
    TASK_LOAD_EVENTS,
    TASK_STATE_EVENTS,
    TaskStateSnapshot,
    dt_to_unix_ts,
    extract_metadata_user_ids,
    month_bounds,
    parse_int,
    parse_positive_int,
)
from app.orchestration.rebuild.storage import (
    load_task_state_map,
    load_task_state_snapshot,
    persist_task_state,
)

logger = logging.getLogger(__name__)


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
    """Восстанавливает исполнителя для исторических `TaskCreated` без поля `assignedTo`.

    Если после `TaskCreated` в `analytics_action_log` уже зафиксировано `TaskAssigned`
    для этой задачи, текущее поле `assignedTo` в PHP API относится к более позднему
    назначению, поэтому на момент создания исполнитель остаётся `None` и применяется
    при проигрывании последующего `TaskAssigned`.
    """
    if row.id in created_assignee_cache:
        return created_assignee_cache[row.id]

    if php_client is None or row.entity_type != ENTITY_TASK:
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
        created_assignee_cache[row.id] = None
        return None

    try:
        task_data = await php_client.get_task(row.entity_id, token=token)
    except PHPNotFoundError:
        created_assignee_cache[row.id] = None
        return None

    resolved = parse_positive_int(task_data, "assignedTo")
    created_assignee_cache[row.id] = resolved
    return resolved


async def enrich_task_event_payload(
    session: AsyncSession,
    php_client: PHPClient | None,
    *,
    payload: dict[str, Any],
    metadata: Mapping[str, Any],
    row: ActionLogModel,
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    created_assignee_cache: dict[int, int | None],
    token: str | None,
) -> Mapping[str, Any]:
    """Обогащает события задач флагами финальных колонок и историческим `assignedTo`."""
    effective_meta: Mapping[str, Any] = metadata
    if (
        row.action_type == EVENT_TASK_CREATED
        and row.entity_type == ENTITY_TASK
        and "assignedTo" not in metadata
        and parse_int(metadata, "column_id") is not None
    ):
        resolved_assignee = await resolve_historical_created_assignee(
            session,
            php_client,
            row=row,
            created_assignee_cache=created_assignee_cache,
            token=token,
        )
        updated_meta = dict(metadata)
        updated_meta["assignedTo"] = resolved_assignee
        effective_meta = updated_meta
        payload["metadata"] = updated_meta
        payload["assignedTo"] = resolved_assignee

    if row.action_type in DWELL_TIME_EVENTS:
        await enrich_task_final_flags(
            php_client,
            payload=payload,
            metadata=effective_meta,
            row=row,
            final_columns_cache=final_columns_cache,
            token=token,
        )
    return effective_meta


async def enrich_task_final_flags(
    php_client: PHPClient | None,
    *,
    payload: dict[str, Any],
    metadata: Mapping[str, Any],
    row: ActionLogModel,
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    token: str | None,
) -> None:
    """Обогащает `TaskCreated` и `TaskMovedToColumn` флагами финальности колонок из PHP API."""
    if row.action_type not in DWELL_TIME_EVENTS:
        return
    final_ids = await resolve_final_columns(
        php_client,
        board_id=row.board_id,
        project_id=row.project_id,
        final_columns_cache=final_columns_cache,
        token=token,
    )
    if not final_ids:
        return

    if row.action_type == EVENT_TASK_CREATED:
        col_id = parse_int(metadata, "column_id")
        if col_id is not None:
            payload["is_final"] = col_id in final_ids
        return

    old_col = parse_int(metadata, "oldColumnId")
    new_col = parse_int(metadata, "newColumnId")
    if old_col is not None and "was_final" not in payload:
        payload["was_final"] = old_col in final_ids
    if new_col is not None:
        payload["is_final"] = new_col in final_ids


async def apply_row_to_task_state(
    session: AsyncSession,
    php_client: PHPClient | None,
    *,
    row: ActionLogModel,
    state: TaskStateSnapshot,
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    created_assignee_cache: dict[int, int | None],
    token: str | None,
) -> None:
    """Применяет PHP-событие задачи к снимку состояния `TaskStateSnapshot`."""
    metadata: Mapping[str, Any] = row.metadata_ if isinstance(row.metadata_, Mapping) else {}
    action_type = row.action_type
    state.last_dt = row.created_at
    event_ts = dt_to_unix_ts(row.created_at)

    if action_type == EVENT_TASK_CREATED:
        final_ids = await resolve_final_columns(
            php_client,
            board_id=row.board_id,
            project_id=row.project_id,
            final_columns_cache=final_columns_cache,
            token=token,
        )
        col_id = parse_int(metadata, "column_id")
        is_comp = bool(final_ids and col_id is not None and col_id in final_ids)
        if "assignedTo" in metadata:
            resolved_assignee = parse_positive_int(metadata, "assignedTo")
        elif col_id is not None:
            resolved_assignee = await resolve_historical_created_assignee(
                session,
                php_client,
                row=row,
                created_assignee_cache=created_assignee_cache,
                token=token,
            )
        else:
            resolved_assignee = None
        state.exists = True
        state.is_completed = is_comp
        state.is_deleted = False
        state.created_ts = event_ts
        state.assignee_id = resolved_assignee
        if is_comp:
            state.completed_ts = event_ts
            state.lifetime_counted = True
            state.lifetime_seconds = 0
        return

    if action_type == EVENT_TASK_ASSIGNED:
        state.exists = True
        state.assignee_id = parse_positive_int(metadata, "assignedTo")
        return

    if action_type == EVENT_TASK_DELETED:
        if not (state.exists and state.is_deleted):
            state.exists = True
            state.is_deleted = True
            if state.is_completed:
                state.lifetime_counted = False
        return

    if action_type == EVENT_TASK_RESTORED:
        state.exists = True
        state.is_deleted = False
        if (
            state.is_completed
            and state.created_ts is not None
            and state.completed_ts is not None
            and not state.lifetime_counted
        ):
            state.lifetime_counted = True
            state.lifetime_seconds = max(state.completed_ts - state.created_ts, 0)
        return

    if action_type == EVENT_TASK_MOVED:
        final_ids = await resolve_final_columns(
            php_client,
            board_id=row.board_id,
            project_id=row.project_id,
            final_columns_cache=final_columns_cache,
            token=token,
        )
        new_col = parse_int(metadata, "newColumnId")
        if not final_ids or new_col is None:
            return
        is_final = new_col in final_ids
        if is_final != state.is_completed:
            state.exists = True
            if is_final:
                state.is_completed = True
                state.completed_ts = event_ts
                if state.created_ts is not None:
                    state.lifetime_counted = True
                    state.lifetime_seconds = max(event_ts - state.created_ts, 0)
            else:
                state.is_completed = False
                state.lifetime_counted = False
                state.lifetime_seconds = 0


async def restore_pre_period_task_states(
    session: AsyncSession,
    php_client: PHPClient | None,
    *,
    task_ids: set[int],
    period_start: dt.date,
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    created_assignee_cache: dict[int, int | None],
    token: str | None,
    batch_size: int,
) -> None:
    """Восстанавливает состояния `task_state.*` задач на момент перед `period_start`."""
    cutoff_dt = dt.datetime.combine(period_start, dt.time.min)
    states: dict[int, TaskStateSnapshot] = {}

    sorted_tasks = sorted(task_ids)
    for idx in range(0, len(sorted_tasks), SQL_CHUNK_SIZE):
        task_chunk = sorted_tasks[idx : idx + SQL_CHUNK_SIZE]
        last_dt: dt.datetime | None = None
        last_id: int | None = None

        while True:
            filters: list[ColumnElement[bool]] = [
                ActionLogModel.entity_type == ENTITY_TASK,
                ActionLogModel.entity_id.in_(task_chunk),
                ActionLogModel.created_at < cutoff_dt,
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
            prior_rows = list((await session.scalars(stmt)).all())
            if not prior_rows:
                break

            for row in prior_rows:
                state = states.setdefault(row.entity_id, TaskStateSnapshot())
                await apply_row_to_task_state(
                    session,
                    php_client,
                    row=row,
                    state=state,
                    final_columns_cache=final_columns_cache,
                    created_assignee_cache=created_assignee_cache,
                    token=token,
                )

            last_dt = prior_rows[-1].created_at
            last_id = prior_rows[-1].id

    summary_repo = AnalyticsSummaryRepository(session)
    for task_id, state in sorted(states.items()):
        if not state.exists:
            continue
        await persist_task_state(
            summary_repo=summary_repo,
            task_id=task_id,
            state=state,
            fallback_dt=cutoff_dt,
        )


async def fast_forward_post_period_task_states(
    session: AsyncSession,
    php_client: PHPClient | None,
    *,
    task_ids: set[int],
    period_end: dt.date,
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    created_assignee_cache: dict[int, int | None],
    token: str | None,
    batch_size: int,
) -> None:
    """Догоняет маркеры `task_state.*` событиями после `period_end` после периодного пересчёта."""
    next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
    summary_repo = AnalyticsSummaryRepository(session)
    sorted_tasks = sorted(task_ids)

    for idx in range(0, len(sorted_tasks), SQL_CHUNK_SIZE):
        task_chunk = sorted_tasks[idx : idx + SQL_CHUNK_SIZE]
        states: dict[int, TaskStateSnapshot] = {}
        last_dt: dt.datetime | None = None
        last_id: int | None = None

        while True:
            filters: list[ColumnElement[bool]] = [
                ActionLogModel.entity_type == ENTITY_TASK,
                ActionLogModel.entity_id.in_(task_chunk),
                ActionLogModel.created_at >= next_day,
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
            post_rows = list((await session.scalars(stmt)).all())
            if not post_rows:
                break

            for row in post_rows:
                tid = row.entity_id
                state = states.get(tid)
                if state is None:
                    state = await load_task_state_snapshot(session, tid)
                    states[tid] = state
                await apply_row_to_task_state(
                    session,
                    php_client,
                    row=row,
                    state=state,
                    final_columns_cache=final_columns_cache,
                    created_assignee_cache=created_assignee_cache,
                    token=token,
                )

            last_dt = post_rows[-1].created_at
            last_id = post_rows[-1].id

        for task_id, state in sorted(states.items()):
            if not state.exists:
                continue
            await persist_task_state(
                summary_repo=summary_repo,
                task_id=task_id,
                state=state,
                fallback_dt=next_day,
            )


def _match_post_period_closing_interval(
    *,
    ev: ActionLogModel,
    task_open_rows: Sequence[TaskDwellTimeModel],
) -> TaskDwellTimeModel | None:
    if not task_open_rows or ev.action_type != EVENT_TASK_MOVED:
        return None
    if ev.project_id is None or ev.board_id is None:
        return None
    metadata: Mapping[str, Any] = ev.metadata_ if isinstance(ev.metadata_, Mapping) else {}
    old_col = parse_int(metadata, "oldColumnId")
    new_col = parse_int(metadata, "newColumnId")
    if old_col is None or new_col is None or old_col == new_col:
        return None
    for open_row in reversed(task_open_rows):
        if open_row.column_id == old_col:
            return open_row
    return None


async def close_post_period_dwell_intervals(
    session: AsyncSession,
    *,
    project_id: int | None,
    period_start: dt.date | None,
    period_end: dt.date,
    dwell_repo: TaskDwellTimeRepository,
    batch_size: int,
) -> None:
    """Закрывает открытые интервалы периода первым `TaskMovedToColumn` после `period_end`."""
    next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
    dwell_filters: list[ColumnElement[bool]] = [
        TaskDwellTimeModel.left_at.is_(None),
        TaskDwellTimeModel.entered_at < next_day,
    ]
    if project_id is not None:
        dwell_filters.append(TaskDwellTimeModel.project_id == project_id)
    if period_start is not None:
        dwell_filters.append(
            TaskDwellTimeModel.entered_at >= dt.datetime.combine(period_start, dt.time.min),
        )

    last_open_id = 0
    while True:
        open_stmt = (
            select(TaskDwellTimeModel)
            .where(*dwell_filters, TaskDwellTimeModel.id > last_open_id)
            .order_by(TaskDwellTimeModel.id.asc())
            .limit(batch_size)
        )
        open_rows = list((await session.scalars(open_stmt)).all())
        if not open_rows:
            break
        last_open_id = open_rows[-1].id

        open_by_task: dict[int, list[TaskDwellTimeModel]] = {}
        for open_row in open_rows:
            open_by_task.setdefault(open_row.task_id, []).append(open_row)
        for rows_list in open_by_task.values():
            rows_list.sort(key=lambda r: (r.entered_at, r.id))

        all_open_task_ids = sorted(open_by_task.keys())
        for chunk_idx in range(0, len(all_open_task_ids), SQL_CHUNK_SIZE):
            chunk_open_by_task: dict[int, list[TaskDwellTimeModel]] = {
                tid: open_by_task[tid]
                for tid in all_open_task_ids[chunk_idx : chunk_idx + SQL_CHUNK_SIZE]
            }
            last_dt: dt.datetime | None = None
            last_ev_id: int | None = None

            while chunk_open_by_task:
                ev_filters: list[ColumnElement[bool]] = [
                    ActionLogModel.entity_type == ENTITY_TASK,
                    ActionLogModel.entity_id.in_(sorted(chunk_open_by_task.keys())),
                    ActionLogModel.action_type == EVENT_TASK_MOVED,
                    ActionLogModel.created_at >= next_day,
                ]
                if last_dt is not None and last_ev_id is not None:
                    ev_filters.append(
                        or_(
                            ActionLogModel.created_at > last_dt,
                            and_(
                                ActionLogModel.created_at == last_dt,
                                ActionLogModel.id > last_ev_id,
                            ),
                        ),
                    )
                ev_stmt = (
                    select(ActionLogModel)
                    .where(*ev_filters)
                    .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                    .limit(batch_size)
                )
                ev_batch = list((await session.scalars(ev_stmt)).all())
                if not ev_batch:
                    break

                for ev in ev_batch:
                    task_open_rows = chunk_open_by_task.get(ev.entity_id)
                    if not task_open_rows:
                        continue
                    target_row = _match_post_period_closing_interval(
                        ev=ev,
                        task_open_rows=task_open_rows,
                    )
                    if target_row is None:
                        continue
                    await dwell_repo.close_interval(
                        task_id=target_row.task_id,
                        column_id=target_row.column_id,
                        left_at=ev.created_at,
                        interval_id=target_row.id,
                    )
                    task_open_rows.remove(target_row)
                    if not task_open_rows:
                        del chunk_open_by_task[ev.entity_id]

                last_dt = ev_batch[-1].created_at
                last_ev_id = ev_batch[-1].id


async def replay_single_event(
    *,
    session: AsyncSession,
    php_client: PHPClient | None,
    payload: dict[str, Any],
    row: ActionLogModel,
    dwell_calc: DwellTimeCalculator,
    task_load_calc: TaskLoadCalculator,
    summary_calc: SummaryCalculator,
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    created_assignee_cache: dict[int, int | None],
    discovered_projects: set[int],
    discovered_project_periods: dict[tuple[int, dt.date, dt.date], dt.datetime],
    affected_boards: set[int],
    affected_companies: set[int],
    affected_users: set[int],
    affected_load_users: set[int],
    affected_summary_scopes: set[tuple[ScopeType, int]],
    affected_dates: set[dt.date],
    token: str | None,
) -> bool:
    """Проигрывает одну запись `analytics_action_log` через калькуляторы в savepoint."""
    action_type = row.action_type
    raw_metadata = payload.get("metadata")
    metadata: Mapping[str, Any] = raw_metadata if isinstance(raw_metadata, Mapping) else {}
    enriched_payload = dict(payload)
    task_id = row.entity_id if row.entity_type == ENTITY_TASK else None

    metadata = await enrich_task_event_payload(
        session,
        php_client,
        payload=enriched_payload,
        metadata=metadata,
        row=row,
        final_columns_cache=final_columns_cache,
        created_assignee_cache=created_assignee_cache,
        token=token,
    )

    local_affected_scopes: list[tuple[ScopeType, int, dt.date]] = []
    local_load_users: set[int] = set()

    try:
        async with session.begin_nested():
            if action_type in {EVENT_TASK_CREATED, EVENT_TASK_ASSIGNED}:
                parse_int(metadata, "assignedTo", strict=True)

            if action_type in DWELL_TIME_EVENTS:
                await dwell_calc.handle_event(enriched_payload)

            if action_type in TASK_LOAD_EVENTS:
                tl_payload = dict(enriched_payload)
                if token is not None and "token" not in tl_payload:
                    tl_payload["token"] = token

                state_assignee: int | None = None
                should_run_task_load = True

                if task_id is not None and action_type in TASK_STATE_EVENTS:
                    state_map = await load_task_state_map(session, task_id)
                    raw_assignee = state_map.get("task_state.assignee_id")
                    state_assignee = (
                        raw_assignee if (raw_assignee is not None and raw_assignee > 0) else None
                    )
                    if action_type == EVENT_TASK_ASSIGNED:
                        if state_assignee is not None:
                            tl_payload["old_assignee_id"] = state_assignee
                        tl_payload["is_completed"] = bool(
                            state_map.get("task_state.is_completed", 0),
                        )
                        new_assignee = parse_positive_int(metadata, "assignedTo")
                        if state_assignee is None and new_assignee is None:
                            should_run_task_load = False
                    elif state_map:
                        tl_payload["assignee_id"] = state_assignee
                        if action_type in {EVENT_TASK_DELETED, EVENT_TASK_RESTORED}:
                            tl_payload["is_completed"] = bool(
                                state_map.get("task_state.is_completed", 0),
                            )
                        if action_type == EVENT_TASK_MOVED and "was_final" not in tl_payload:
                            tl_payload["was_final"] = bool(
                                state_map.get("task_state.is_completed", 0),
                            )

                if should_run_task_load:
                    await task_load_calc.handle_event(tl_payload)

                local_load_users.update(extract_metadata_user_ids(row))
                enriched_assignee = parse_positive_int(metadata, "assignedTo")
                if enriched_assignee is not None:
                    local_load_users.add(enriched_assignee)
                if state_assignee is not None:
                    local_load_users.add(state_assignee)

            local_affected_scopes = await summary_calc.handle_event(
                enriched_payload,
                refresh_cache=False,
            )
    except (ValueError, PHPNotFoundError) as exc:
        logger.warning(
            "Skipping action_log id=%d (action_type=%s) during rebuild: %s",
            row.id,
            action_type,
            exc,
        )
        return False

    event_date = row.created_at.date()
    affected_dates.add(event_date)
    affected_users.update(extract_metadata_user_ids(row))
    affected_users.update(local_load_users)
    affected_load_users.update(local_load_users)
    if row.board_id is not None:
        affected_boards.add(row.board_id)
    if row.company_id is not None:
        affected_companies.add(row.company_id)
    if row.project_id is not None:
        discovered_projects.add(row.project_id)
        p_start, p_end = month_bounds(event_date)
        period_key = (row.project_id, p_start, p_end)
        prev_dt = discovered_project_periods.get(period_key)
        if prev_dt is None or row.created_at > prev_dt:
            discovered_project_periods[period_key] = row.created_at

    for scope_type, scope_id, _ev_date in local_affected_scopes:
        affected_summary_scopes.add((scope_type, scope_id))
    return True
