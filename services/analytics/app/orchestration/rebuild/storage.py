from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal
from typing import cast

from redis.exceptions import RedisError
from sqlalchemy import ColumnElement, and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
)
from app.infrastructure.redis_client import RedisClient, RedisUnavailableError
from app.infrastructure.repositories import AnalyticsSummaryRepository, ScopeType
from app.orchestration.rebuild.contracts import (
    ENTITY_TASK,
    MARKER_DATES,
    PROJECT_CACHE_PATTERNS,
    SQL_CHUNK_SIZE,
    STATIC_CACHE_PATTERNS,
    SUMMARY_DEDUP_DATE,
    TASK_LOAD_DEDUP_DATE,
    TASK_STATE_MARKER_DATE,
    FilteredScanInfo,
    SummarySnapshotRow,
    TaskStateSnapshot,
    extract_metadata_user_ids,
    is_summary_counter_key,
    summary_dedup_key,
    task_load_dedup_key,
)

logger = logging.getLogger(__name__)


def _iter_scope_summary_filters(
    *,
    project_ids: set[int],
    board_ids: set[int],
    dates: Sequence[dt.date],
    task_ids: set[int],
) -> Iterator[tuple[ColumnElement[bool], ...]]:
    """Генерирует батчевые WHERE-условия по проектам, доскам и маркерам `task_state.*`."""
    for scope_type, ids in (("project", project_ids), ("board", board_ids)):
        sorted_ids = sorted(ids)
        for idx in range(0, len(sorted_ids), SQL_CHUNK_SIZE):
            yield (
                AnalyticsSummaryModel.scope_type == scope_type,
                AnalyticsSummaryModel.scope_id.in_(sorted_ids[idx : idx + SQL_CHUNK_SIZE]),
                or_(
                    AnalyticsSummaryModel.period_start.is_(None),
                    AnalyticsSummaryModel.period_start.in_(dates),
                ),
            )
    sorted_tasks = sorted(task_ids)
    for idx in range(0, len(sorted_tasks), SQL_CHUNK_SIZE):
        yield (
            AnalyticsSummaryModel.scope_type == "system",
            AnalyticsSummaryModel.scope_id.in_(sorted_tasks[idx : idx + SQL_CHUNK_SIZE]),
            AnalyticsSummaryModel.period_start == TASK_STATE_MARKER_DATE,
            AnalyticsSummaryModel.period_end == TASK_STATE_MARKER_DATE,
        )


def build_action_log_filters(
    *,
    project_id: int | None,
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> list[ColumnElement[bool]]:
    """Строит WHERE-условия выборки `analytics_action_log` по проекту и периоду."""
    filters: list[ColumnElement[bool]] = []
    if project_id is not None:
        filters.append(ActionLogModel.project_id == project_id)
    if period_start is not None:
        filters.append(
            ActionLogModel.created_at >= dt.datetime.combine(period_start, dt.time.min),
        )
    if period_end is not None:
        next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
        filters.append(ActionLogModel.created_at < next_day)
    return filters


async def fetch_action_batch(
    session: AsyncSession,
    *,
    project_id: int | None,
    period_start: dt.date | None,
    period_end: dt.date | None,
    last_created_at: dt.datetime | None,
    last_id: int | None,
    batch_size: int,
) -> list[ActionLogModel]:
    """Читает очередной хронологический батч `analytics_action_log` с keyset-пагинацией."""
    filters = build_action_log_filters(
        project_id=project_id,
        period_start=period_start,
        period_end=period_end,
    )
    if last_created_at is not None and last_id is not None:
        filters.append(
            or_(
                ActionLogModel.created_at > last_created_at,
                and_(
                    ActionLogModel.created_at == last_created_at,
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
    return list((await session.scalars(stmt)).all())


async def clear_all_derived_tables(session: AsyncSession, *, clear_ktu: bool = True) -> None:
    """Очищает производные таблицы аналитики перед полным пересчётом."""
    await session.execute(delete(TaskDwellTimeModel))
    await session.execute(delete(UserTaskLoadModel))
    if clear_ktu:
        await session.execute(delete(KtuRecordModel))
    await session.execute(delete(AnalyticsSummaryModel))


async def delete_task_state_markers(session: AsyncSession, *, task_ids: set[int]) -> None:
    """Удаляет служебные маркеры состояния `task_state.*` для указанных задач."""
    sorted_tasks = sorted(task_ids)
    for idx in range(0, len(sorted_tasks), SQL_CHUNK_SIZE):
        task_chunk = sorted_tasks[idx : idx + SQL_CHUNK_SIZE]
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "system",
                AnalyticsSummaryModel.scope_id.in_(task_chunk),
                AnalyticsSummaryModel.period_start == TASK_STATE_MARKER_DATE,
                AnalyticsSummaryModel.period_end == TASK_STATE_MARKER_DATE,
            ),
        )


async def delete_dedup_markers(
    session: AsyncSession,
    *,
    event_ids: Sequence[str],
    delete_task_load: bool,
    delete_summary: bool,
) -> None:
    """Удаляет маркеры дедупликации событий перед повторным проигрыванием."""
    if not event_ids:
        return
    tl_keys = [task_load_dedup_key(eid)[0] for eid in event_ids] if delete_task_load else []
    sum_keys = [summary_dedup_key(eid)[0] for eid in event_ids] if delete_summary else []

    for marker_date, keys in ((TASK_LOAD_DEDUP_DATE, tl_keys), (SUMMARY_DEDUP_DATE, sum_keys)):
        for idx in range(0, len(keys), SQL_CHUNK_SIZE):
            await session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "system",
                    AnalyticsSummaryModel.period_start == marker_date,
                    AnalyticsSummaryModel.period_end == marker_date,
                    AnalyticsSummaryModel.metric_key.in_(keys[idx : idx + SQL_CHUNK_SIZE]),
                ),
            )


async def scan_filtered_scope(
    session: AsyncSession,
    *,
    project_id: int | None,
    period_start: dt.date | None,
    period_end: dt.date | None,
    batch_size: int,
    created_assignee_cache: Mapping[int, int | None] | None = None,
) -> FilteredScanInfo:
    """Собирает затронутые доски, компании, задачи, даты и пользователей и чистит маркеры."""
    board_ids: set[int] = set()
    company_ids: set[int] = set()
    task_ids: set[int] = set()
    dates: set[dt.date] = set()
    user_ids: set[int] = set()

    last_created_at: dt.datetime | None = None
    last_id: int | None = None

    while True:
        batch = await fetch_action_batch(
            session,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
            last_created_at=last_created_at,
            last_id=last_id,
            batch_size=batch_size,
        )
        if not batch:
            break

        batch_event_ids: list[str] = []
        batch_task_ids: set[int] = set()

        for row in batch:
            batch_event_ids.append(f"action_log:{row.id}")
            dates.add(row.created_at.date())
            user_ids.update(extract_metadata_user_ids(row))
            if created_assignee_cache is not None:
                hist_uid = created_assignee_cache.get(row.id)
                if hist_uid is not None and hist_uid > 0:
                    user_ids.add(hist_uid)
            if row.board_id is not None:
                board_ids.add(row.board_id)
            if row.company_id is not None:
                company_ids.add(row.company_id)
            if row.entity_type == ENTITY_TASK:
                batch_task_ids.add(row.entity_id)

        await delete_dedup_markers(
            session,
            event_ids=batch_event_ids,
            delete_task_load=True,
            delete_summary=True,
        )
        if batch_task_ids:
            await delete_task_state_markers(session, task_ids=batch_task_ids)
            if period_start is not None or period_end is not None:
                task_ids.update(batch_task_ids)

        last_row = batch[-1]
        last_created_at = last_row.created_at
        last_id = last_row.id

    if project_id is not None:
        for stmt, target in (
            (
                select(TaskDwellTimeModel.board_id)
                .where(TaskDwellTimeModel.project_id == project_id)
                .distinct(),
                board_ids,
            ),
            (
                select(UserTaskLoadModel.user_id)
                .where(UserTaskLoadModel.project_id == project_id)
                .distinct(),
                user_ids,
            ),
            (
                select(KtuRecordModel.user_id)
                .where(KtuRecordModel.project_id == project_id)
                .distinct(),
                user_ids,
            ),
        ):
            vals = (await session.scalars(stmt)).all()
            target.update(int(val) for val in vals if val is not None)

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
        dates.update(day for day in existing_dates if day is not None)

    return FilteredScanInfo(
        board_ids=board_ids,
        company_ids=company_ids,
        task_ids=task_ids,
        dates=dates,
        user_ids=user_ids,
    )


async def clear_filtered_derived_tables(
    session: AsyncSession,
    *,
    project_id: int | None,
    board_ids: set[int],
    affected_dates: set[dt.date],
    period_start: dt.date | None,
    period_end: dt.date | None,
    clear_ktu: bool = False,
) -> set[tuple[ScopeType, int]]:
    """Очищает только затронутый срез производных таблиц для фильтрованного пересчёта."""
    cleared_scopes: set[tuple[ScopeType, int]] = set()

    dwell_filters: list[ColumnElement[bool]] = []
    if project_id is not None:
        dwell_filters.append(TaskDwellTimeModel.project_id == project_id)
    if period_start is not None:
        dwell_filters.append(
            TaskDwellTimeModel.entered_at >= dt.datetime.combine(period_start, dt.time.min),
        )
    if period_end is not None:
        next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
        dwell_filters.append(TaskDwellTimeModel.entered_at < next_day)
    if dwell_filters:
        await session.execute(delete(TaskDwellTimeModel).where(*dwell_filters))

    load_filters: list[ColumnElement[bool]] = []
    if project_id is not None:
        load_filters.append(UserTaskLoadModel.project_id == project_id)
    if period_start is not None:
        load_filters.append(UserTaskLoadModel.date >= period_start)
    if period_end is not None:
        load_filters.append(UserTaskLoadModel.date <= period_end)
    if load_filters:
        await session.execute(delete(UserTaskLoadModel).where(*load_filters))

    if clear_ktu:
        ktu_filters: list[ColumnElement[bool]] = []
        if project_id is not None:
            ktu_filters.append(KtuRecordModel.project_id == project_id)
        if period_start is not None:
            ktu_filters.append(KtuRecordModel.period_end >= period_start)
        if period_end is not None:
            ktu_filters.append(KtuRecordModel.period_start <= period_end)
        if ktu_filters:
            await session.execute(delete(KtuRecordModel).where(*ktu_filters))

    summary_period_filters: list[ColumnElement[bool]] = []
    if period_start is not None:
        summary_period_filters.append(AnalyticsSummaryModel.period_start >= period_start)
    if period_end is not None:
        summary_period_filters.append(AnalyticsSummaryModel.period_end <= period_end)

    if project_id is not None:
        cleared_scopes.add(("project", project_id))
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "project",
                AnalyticsSummaryModel.scope_id == project_id,
                *summary_period_filters,
            ),
        )

        sorted_boards = sorted(board_ids)
        cleared_scopes.update(("board", bid) for bid in sorted_boards)
        for idx in range(0, len(sorted_boards), SQL_CHUNK_SIZE):
            await session.execute(
                delete(AnalyticsSummaryModel).where(
                    AnalyticsSummaryModel.scope_type == "board",
                    AnalyticsSummaryModel.scope_id.in_(sorted_boards[idx : idx + SQL_CHUNK_SIZE]),
                    *summary_period_filters,
                ),
            )

        if affected_dates:
            sorted_dates = sorted(affected_dates)
            for idx in range(0, len(sorted_dates), SQL_CHUNK_SIZE):
                date_chunk = sorted_dates[idx : idx + SQL_CHUNK_SIZE]
                cross_stmt = select(
                    AnalyticsSummaryModel.id,
                    AnalyticsSummaryModel.scope_type,
                    AnalyticsSummaryModel.scope_id,
                    AnalyticsSummaryModel.metric_key,
                ).where(
                    AnalyticsSummaryModel.scope_type.in_(("system", "company", "user")),
                    AnalyticsSummaryModel.period_start.in_(date_chunk),
                    AnalyticsSummaryModel.period_end.in_(date_chunk),
                )
                ids_to_del: list[int] = []
                for row_id, stype, sid, mkey in (await session.execute(cross_stmt)).all():
                    if is_summary_counter_key(str(mkey)):
                        ids_to_del.append(int(row_id))
                        cleared_scopes.add((cast(ScopeType, str(stype)), int(sid)))
                for del_idx in range(0, len(ids_to_del), SQL_CHUNK_SIZE):
                    await session.execute(
                        delete(AnalyticsSummaryModel).where(
                            AnalyticsSummaryModel.id.in_(
                                ids_to_del[del_idx : del_idx + SQL_CHUNK_SIZE],
                            ),
                        ),
                    )
    elif summary_period_filters:
        period_scope_stmt = (
            select(AnalyticsSummaryModel.scope_type, AnalyticsSummaryModel.scope_id)
            .where(
                AnalyticsSummaryModel.period_start.is_not(None),
                AnalyticsSummaryModel.period_start.notin_(MARKER_DATES),
                *summary_period_filters,
            )
            .distinct()
        )
        for stype, sid in (await session.execute(period_scope_stmt)).all():
            cleared_scopes.add((cast(ScopeType, str(stype)), int(sid)))
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.period_start.is_not(None),
                AnalyticsSummaryModel.period_start.notin_(MARKER_DATES),
                *summary_period_filters,
            ),
        )

    return cleared_scopes


async def load_task_state_map(session: AsyncSession, task_id: int) -> dict[str, int]:
    """Читает сохранённые маркеры `task_state.*` задачи из `analytics_summary`."""
    stmt = select(AnalyticsSummaryModel).where(
        AnalyticsSummaryModel.scope_type == "system",
        AnalyticsSummaryModel.scope_id == task_id,
        AnalyticsSummaryModel.period_start == TASK_STATE_MARKER_DATE,
        AnalyticsSummaryModel.period_end == TASK_STATE_MARKER_DATE,
    )
    rows = list((await session.scalars(stmt)).all())
    return {row.metric_key: int(round(float(row.metric_value))) for row in rows}


async def load_task_state_snapshot(session: AsyncSession, task_id: int) -> TaskStateSnapshot:
    """Загружает состояние задачи из маркеров в структуру `TaskStateSnapshot`."""
    state_map = await load_task_state_map(session, task_id)
    if not state_map:
        return TaskStateSnapshot()
    raw_assignee = state_map.get("task_state.assignee_id")
    resolved_assignee = raw_assignee if (raw_assignee is not None and raw_assignee > 0) else None
    return TaskStateSnapshot(
        exists=True,
        is_completed=bool(state_map.get("task_state.is_completed", 0)),
        is_deleted=bool(state_map.get("task_state.is_deleted", 0)),
        assignee_id=resolved_assignee,
        created_ts=state_map.get("task_state.created_ts"),
        completed_ts=state_map.get("task_state.completed_ts"),
        lifetime_counted=bool(state_map.get("task_state.lifetime_counted", 0)),
        lifetime_seconds=max(state_map.get("task_state.lifetime_seconds", 0), 0),
    )


async def persist_task_state(
    *,
    summary_repo: AnalyticsSummaryRepository,
    task_id: int,
    state: TaskStateSnapshot,
    fallback_dt: dt.datetime,
) -> None:
    """Сохраняет `TaskStateSnapshot` задачи в служебные маркеры `analytics_summary`."""
    calc_dt = state.last_dt or fallback_dt
    assignee_val = (
        state.assignee_id if (state.assignee_id is not None and state.assignee_id > 0) else 0
    )
    state_values: dict[str, Decimal] = {
        "task_state.is_completed": Decimal("1" if state.is_completed else "0"),
        "task_state.is_deleted": Decimal("1" if state.is_deleted else "0"),
        "task_state.lifetime_counted": Decimal("1" if state.lifetime_counted else "0"),
        "task_state.lifetime_seconds": Decimal(state.lifetime_seconds),
        "task_state.assignee_id": Decimal(assignee_val),
    }
    if state.created_ts is not None:
        state_values["task_state.created_ts"] = Decimal(state.created_ts)
    if state.completed_ts is not None:
        state_values["task_state.completed_ts"] = Decimal(state.completed_ts)

    for metric_key, metric_value in state_values.items():
        await summary_repo.upsert_summary(
            scope_type="system",
            scope_id=task_id,
            metric_key=metric_key,
            metric_value=metric_value,
            period_start=TASK_STATE_MARKER_DATE,
            period_end=TASK_STATE_MARKER_DATE,
            calculated_at=calc_dt,
            commit=False,
        )


async def snapshot_scoped_summary_rows(
    session: AsyncSession,
    *,
    project_ids: set[int],
    board_ids: set[int],
    dates: Sequence[dt.date],
    task_ids: set[int],
) -> list[SummarySnapshotRow]:
    """Делает снимок сводок соседних проектов/досок и состояний задач перед сверкой дня."""
    rows: list[AnalyticsSummaryModel] = []
    for conds in _iter_scope_summary_filters(
        project_ids=project_ids,
        board_ids=board_ids,
        dates=dates,
        task_ids=task_ids,
    ):
        rows.extend((await session.scalars(select(AnalyticsSummaryModel).where(*conds))).all())

    return [
        SummarySnapshotRow(
            scope_type=row.scope_type,
            scope_id=row.scope_id,
            metric_key=row.metric_key,
            metric_value=Decimal(row.metric_value),
            period_start=row.period_start,
            period_end=row.period_end,
            calculated_at=row.calculated_at,
        )
        for row in rows
    ]


async def restore_scoped_summary_rows(
    session: AsyncSession,
    *,
    project_ids: set[int],
    board_ids: set[int],
    dates: Sequence[dt.date],
    task_ids: set[int],
    saved_rows: Sequence[SummarySnapshotRow],
) -> None:
    """Восстанавливает сохранённые строки `analytics_summary` после сверки дня."""
    for conds in _iter_scope_summary_filters(
        project_ids=project_ids,
        board_ids=board_ids,
        dates=dates,
        task_ids=task_ids,
    ):
        await session.execute(delete(AnalyticsSummaryModel).where(*conds))

    for snap in saved_rows:
        session.add(
            AnalyticsSummaryModel(
                scope_type=snap.scope_type,
                scope_id=snap.scope_id,
                metric_key=snap.metric_key,
                metric_value=snap.metric_value,
                period_start=snap.period_start,
                period_end=snap.period_end,
                calculated_at=snap.calculated_at,
            ),
        )
    await session.flush()


async def count_derived_records(
    session: AsyncSession,
    *,
    project_id: int | None,
    board_ids: set[int],
    period_start: dt.date | None,
    period_end: dt.date | None,
) -> tuple[int, int, int, int]:
    """Подсчитывает итоговые записи в четырёх производных таблицах в заданном срезе."""
    dwell_filters: list[ColumnElement[bool]] = []
    if project_id is not None:
        dwell_filters.append(TaskDwellTimeModel.project_id == project_id)
    if period_start is not None:
        dwell_filters.append(
            TaskDwellTimeModel.entered_at >= dt.datetime.combine(period_start, dt.time.min),
        )
    if period_end is not None:
        next_day = dt.datetime.combine(period_end + dt.timedelta(days=1), dt.time.min)
        dwell_filters.append(TaskDwellTimeModel.entered_at < next_day)
    dwell_count = int(
        (await session.scalar(select(func.count(TaskDwellTimeModel.id)).where(*dwell_filters)))
        or 0,
    )

    load_filters: list[ColumnElement[bool]] = []
    if project_id is not None:
        load_filters.append(UserTaskLoadModel.project_id == project_id)
    if period_start is not None:
        load_filters.append(UserTaskLoadModel.date >= period_start)
    if period_end is not None:
        load_filters.append(UserTaskLoadModel.date <= period_end)
    task_load_count = int(
        (await session.scalar(select(func.count(UserTaskLoadModel.id)).where(*load_filters))) or 0,
    )

    ktu_filters: list[ColumnElement[bool]] = []
    if project_id is not None:
        ktu_filters.append(KtuRecordModel.project_id == project_id)
    if period_start is not None:
        ktu_filters.append(KtuRecordModel.period_end >= period_start)
    if period_end is not None:
        ktu_filters.append(KtuRecordModel.period_start <= period_end)
    ktu_count = int(
        (await session.scalar(select(func.count(KtuRecordModel.id)).where(*ktu_filters))) or 0,
    )

    summary_filters: list[ColumnElement[bool]] = [
        or_(
            AnalyticsSummaryModel.period_start.is_(None),
            AnalyticsSummaryModel.period_start.notin_(MARKER_DATES),
        ),
    ]
    if project_id is not None:
        scope_conds: list[ColumnElement[bool]] = [
            and_(
                AnalyticsSummaryModel.scope_type == "project",
                AnalyticsSummaryModel.scope_id == project_id,
            ),
        ]
        if board_ids:
            scope_conds.append(
                and_(
                    AnalyticsSummaryModel.scope_type == "board",
                    AnalyticsSummaryModel.scope_id.in_(sorted(board_ids)),
                ),
            )
        summary_filters.append(or_(*scope_conds))
    if period_start is not None:
        summary_filters.append(
            or_(
                AnalyticsSummaryModel.period_start.is_(None),
                AnalyticsSummaryModel.period_start >= period_start,
            ),
        )
    if period_end is not None:
        summary_filters.append(
            or_(
                AnalyticsSummaryModel.period_end.is_(None),
                AnalyticsSummaryModel.period_end <= period_end,
            ),
        )
    summary_count = int(
        (
            await session.scalar(
                select(func.count(AnalyticsSummaryModel.id)).where(*summary_filters),
            )
        )
        or 0,
    )
    return dwell_count, task_load_count, ktu_count, summary_count


async def invalidate_redis_cache(
    redis_client: RedisClient | None,
    *,
    is_full_rebuild: bool,
    project_id: int | None,
    board_ids: set[int],
    user_ids: set[int],
    company_ids: set[int],
) -> int:
    """Сбрасывает устаревшие ключи Redis, не затрагивая стрим `analytics:events`."""
    if redis_client is None:
        return 0

    patterns: list[str] = []
    if is_full_rebuild or project_id is None:
        patterns.extend(STATIC_CACHE_PATTERNS)
    else:
        patterns.append(f"analytics:summary:project:{project_id}:*")
        patterns.append("analytics:summary:system:*")
        for bid in sorted(board_ids):
            patterns.append(f"analytics:summary:board:{bid}:*")
        for uid in sorted(user_ids):
            patterns.append(f"analytics:summary:user:{uid}:*")
        for cid in sorted(company_ids):
            patterns.append(f"analytics:summary:company:{cid}:*")
        patterns.extend(PROJECT_CACHE_PATTERNS)

    deleted = 0
    for pattern in patterns:
        try:
            deleted += await redis_client.invalidate_by_pattern(pattern)
        except (RedisUnavailableError, RedisError) as exc:
            logger.warning("Failed to invalidate Redis cache pattern '%s': %s", pattern, exc)
            break
    return deleted
