from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.calculators.ktu import KtuCalculator, resolve_ktu_period
from app.calculators.summary import SummaryCalculator
from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    UserTaskLoadModel,
)
from app.infrastructure.php_client import PHPClient, PHPNotFoundError
from app.infrastructure.repositories import (
    AnalyticsSummaryRepository,
    ScopeType,
    UserTaskLoadRepository,
)
from app.orchestration.rebuild.contracts import (
    ENTITY_TASK,
    MARKER_DATES,
    NON_NEGATIVE_SUMMARY_KEYS,
    SQL_CHUNK_SIZE,
    action_log_to_payload,
    compute_conversion_rate,
    is_summary_counter_key,
)
from app.orchestration.rebuild.replay import (
    enrich_task_event_payload,
    restore_pre_period_task_states,
)
from app.orchestration.rebuild.storage import (
    delete_dedup_markers,
    delete_task_state_markers,
    restore_scoped_summary_rows,
    snapshot_scoped_summary_rows,
)

logger = logging.getLogger(__name__)


async def recompute_user_total_load_slices(
    session: AsyncSession,
    *,
    task_load_repo: UserTaskLoadRepository,
    user_ids: set[int],
) -> None:
    """Пересчитывает суммарные срезы `user_task_load` (`project_id=None`) по всем проектам."""
    if not user_ids:
        return

    for user_id in sorted(user_ids):
        stmt = (
            select(UserTaskLoadModel)
            .where(UserTaskLoadModel.user_id == user_id)
            .order_by(UserTaskLoadModel.date.asc(), UserTaskLoadModel.id.asc())
        )
        rows = list((await session.scalars(stmt)).all())

        by_date_projects: dict[dt.date, dict[int, tuple[int, int, int]]] = {}
        existing_total_dates: set[dt.date] = set()
        for row in rows:
            if row.project_id is None:
                existing_total_dates.add(row.date)
            else:
                by_date_projects.setdefault(row.date, {})[row.project_id] = (
                    row.total_tasks,
                    row.active_tasks,
                    row.completed_tasks,
                )

        all_dates = sorted(set(by_date_projects.keys()) | existing_total_dates)
        latest_by_project: dict[int, tuple[int, int, int]] = {}
        stale_null_dates: list[dt.date] = []

        for day in all_dates:
            day_projects = by_date_projects.get(day)
            if day_projects:
                latest_by_project.update(day_projects)

            if not latest_by_project or day not in by_date_projects:
                if day in existing_total_dates:
                    stale_null_dates.append(day)
                continue

            await task_load_repo.upsert_daily_load(
                user_id=user_id,
                project_id=None,
                date=day,
                total_tasks=sum(vals[0] for vals in latest_by_project.values()),
                active_tasks=sum(vals[1] for vals in latest_by_project.values()),
                completed_tasks=sum(vals[2] for vals in latest_by_project.values()),
                commit=False,
            )

        for idx in range(0, len(stale_null_dates), SQL_CHUNK_SIZE):
            await session.execute(
                delete(UserTaskLoadModel).where(
                    UserTaskLoadModel.user_id == user_id,
                    UserTaskLoadModel.project_id.is_(None),
                    UserTaskLoadModel.date.in_(stale_null_dates[idx : idx + SQL_CHUNK_SIZE]),
                ),
            )


async def reconcile_cross_project_summaries_on_dates(
    session: AsyncSession,
    php_client: PHPClient | None,
    *,
    project_id: int,
    project_boards: set[int],
    dates: set[dt.date],
    summary_calc: SummaryCalculator,
    final_columns_cache: dict[tuple[str, int], frozenset[int]],
    created_assignee_cache: dict[int, int | None],
    affected_summary_scopes: set[tuple[ScopeType, int]],
    batch_size: int,
    token: str | None,
) -> None:
    """Синхронизирует `system`/`company`/`user` сводки в дни с событиями других проектов."""
    if not dates:
        return

    for day in sorted(dates):
        day_start = dt.datetime.combine(day, dt.time.min)
        day_end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min)

        day_other_project_ids: set[int] = set()
        day_other_board_ids: set[int] = set()
        day_other_task_ids: set[int] = set()
        has_events = False

        last_dt: dt.datetime | None = None
        last_id: int | None = None
        while True:
            scan_filters: list[ColumnElement[bool]] = [
                or_(
                    ActionLogModel.project_id.is_(None),
                    ActionLogModel.project_id != project_id,
                ),
                ActionLogModel.created_at >= day_start,
                ActionLogModel.created_at < day_end,
            ]
            if last_dt is not None and last_id is not None:
                scan_filters.append(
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
                    ActionLogModel.project_id,
                    ActionLogModel.board_id,
                    ActionLogModel.entity_type,
                    ActionLogModel.entity_id,
                )
                .where(*scan_filters)
                .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                .limit(batch_size)
            )
            scan_batch = (await session.execute(scan_stmt)).all()
            if not scan_batch:
                break

            has_events = True
            batch_event_ids: list[str] = []
            for row_id, _row_dt, row_pid, row_bid, row_etype, row_eid in scan_batch:
                batch_event_ids.append(f"action_log:{row_id}")
                if row_pid is not None:
                    day_other_project_ids.add(int(row_pid))
                if row_bid is not None and int(row_bid) not in project_boards:
                    day_other_board_ids.add(int(row_bid))
                if str(row_etype) == ENTITY_TASK:
                    day_other_task_ids.add(int(row_eid))

            await delete_dedup_markers(
                session,
                event_ids=batch_event_ids,
                delete_task_load=False,
                delete_summary=True,
            )
            last_id = int(scan_batch[-1][0])
            last_dt = scan_batch[-1][1]

        if not has_events:
            continue

        saved_day_rows = await snapshot_scoped_summary_rows(
            session,
            project_ids=day_other_project_ids,
            board_ids=day_other_board_ids,
            dates=[day],
            task_ids=day_other_task_ids,
        )

        if day_other_task_ids:
            await delete_task_state_markers(session, task_ids=day_other_task_ids)
            await restore_pre_period_task_states(
                session,
                php_client,
                task_ids=day_other_task_ids,
                period_start=day,
                final_columns_cache=final_columns_cache,
                created_assignee_cache=created_assignee_cache,
                token=token,
                batch_size=batch_size,
            )

        replay_dt: dt.datetime | None = None
        replay_id: int | None = None
        while True:
            replay_filters: list[ColumnElement[bool]] = [
                or_(
                    ActionLogModel.project_id.is_(None),
                    ActionLogModel.project_id != project_id,
                ),
                ActionLogModel.created_at >= day_start,
                ActionLogModel.created_at < day_end,
            ]
            if replay_dt is not None and replay_id is not None:
                replay_filters.append(
                    or_(
                        ActionLogModel.created_at > replay_dt,
                        and_(
                            ActionLogModel.created_at == replay_dt,
                            ActionLogModel.id > replay_id,
                        ),
                    ),
                )
            replay_stmt = (
                select(ActionLogModel)
                .where(*replay_filters)
                .order_by(ActionLogModel.created_at.asc(), ActionLogModel.id.asc())
                .limit(batch_size)
            )
            replay_batch = list((await session.scalars(replay_stmt)).all())
            if not replay_batch:
                break

            for row in replay_batch:
                payload = action_log_to_payload(row)
                raw_meta = payload.get("metadata")
                metadata: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
                await enrich_task_event_payload(
                    session,
                    php_client,
                    payload=payload,
                    metadata=metadata,
                    row=row,
                    final_columns_cache=final_columns_cache,
                    created_assignee_cache=created_assignee_cache,
                    token=token,
                )
                try:
                    async with session.begin_nested():
                        replayed_scopes = await summary_calc.handle_event(
                            payload,
                            refresh_cache=False,
                        )
                    for st, sid, _ev_date in replayed_scopes:
                        if st in ("system", "company", "user"):
                            affected_summary_scopes.add((st, sid))
                except ValueError as exc:
                    logger.warning(
                        "Skipping cross-project summary event id=%d during rebuild: %s",
                        row.id,
                        exc,
                    )

            replay_dt = replay_batch[-1].created_at
            replay_id = replay_batch[-1].id

        await restore_scoped_summary_rows(
            session,
            project_ids=day_other_project_ids,
            board_ids=day_other_board_ids,
            dates=[day],
            task_ids=day_other_task_ids,
            saved_rows=saved_day_rows,
        )


async def refresh_existing_all_time_summaries(
    session: AsyncSession,
    *,
    summary_repo: AnalyticsSummaryRepository,
    scopes: set[tuple[ScopeType, int]],
    calculated_at: dt.datetime,
) -> None:
    """Пересчитывает существующие all-time сводки (`period_start=None`) по дневным строкам."""
    for scope_type, scope_id in sorted(scopes):
        existing_all_time = await summary_repo.get_summary(
            scope_type=scope_type,
            scope_id=scope_id,
            period_start=None,
            period_end=None,
        )
        stale_ids = [row.id for row in existing_all_time if is_summary_counter_key(row.metric_key)]
        if not stale_ids:
            continue

        await session.execute(
            delete(AnalyticsSummaryModel).where(AnalyticsSummaryModel.id.in_(stale_ids)),
        )

        stmt = (
            select(
                AnalyticsSummaryModel.metric_key,
                func.sum(AnalyticsSummaryModel.metric_value),
            )
            .where(
                AnalyticsSummaryModel.scope_type == scope_type,
                AnalyticsSummaryModel.scope_id == scope_id,
                AnalyticsSummaryModel.period_start.is_not(None),
                AnalyticsSummaryModel.period_end.is_not(None),
                AnalyticsSummaryModel.period_start.notin_(MARKER_DATES),
            )
            .group_by(AnalyticsSummaryModel.metric_key)
        )
        rows = (await session.execute(stmt)).all()
        totals: dict[str, Decimal] = {
            str(key): Decimal(str(val))
            for key, val in rows
            if val is not None and is_summary_counter_key(str(key))
        }
        if not totals:
            continue

        for key in list(totals.keys()):
            if key in NON_NEGATIVE_SUMMARY_KEYS or key.startswith("actions."):
                totals[key] = max(totals[key], Decimal("0"))

        if scope_type in ("project", "board", "system"):
            total_tasks = int(totals.get("total_tasks", Decimal("0")))
            completed_tasks = int(totals.get("completed_tasks", Decimal("0")))
            if "total_tasks" in totals or "completed_tasks" in totals:
                totals["conversion_rate"] = compute_conversion_rate(total_tasks, completed_tasks)

            lifetime_sum = totals.get("task_lifetime_seconds_sum", Decimal("0"))
            lifetime_cnt = totals.get("task_lifetime_tasks_count", Decimal("0"))
            if lifetime_cnt > 0:
                avg_val = round(float(lifetime_sum) / float(lifetime_cnt), 2)
                totals["avg_task_lifetime_seconds"] = Decimal(f"{avg_val:.2f}")
            else:
                totals.pop("avg_task_lifetime_seconds", None)
        else:
            totals.pop("conversion_rate", None)
            totals.pop("avg_task_lifetime_seconds", None)

        for metric_key, metric_value in sorted(totals.items()):
            await summary_repo.upsert_summary(
                scope_type=scope_type,
                scope_id=scope_id,
                metric_key=metric_key,
                metric_value=metric_value,
                period_start=None,
                period_end=None,
                calculated_at=calculated_at,
                commit=False,
            )


async def _delete_stale_ktu_records(
    session: AsyncSession,
    *,
    project_id: int | None,
    period_start: dt.date | None,
    period_end: dt.date | None,
    active_targets: set[tuple[int, dt.date, dt.date]],
) -> None:
    """Удаляет устаревшие записи КТУ в области пересчёта, не вошедшие в `active_targets`."""
    filters: list[ColumnElement[bool]] = []
    if project_id is not None:
        filters.append(KtuRecordModel.project_id == project_id)
    if period_start is not None:
        filters.append(KtuRecordModel.period_start >= period_start)
    if period_end is not None:
        filters.append(KtuRecordModel.period_end <= period_end)

    stmt = select(
        KtuRecordModel.id,
        KtuRecordModel.project_id,
        KtuRecordModel.period_start,
        KtuRecordModel.period_end,
    ).where(*filters)
    stale_ids = [
        int(row_id)
        for row_id, pid, p_start, p_end in (await session.execute(stmt)).all()
        if (int(pid), p_start, p_end) not in active_targets
    ]
    for idx in range(0, len(stale_ids), SQL_CHUNK_SIZE):
        await session.execute(
            delete(KtuRecordModel).where(
                KtuRecordModel.id.in_(stale_ids[idx : idx + SQL_CHUNK_SIZE]),
            ),
        )


async def recalculate_ktu(
    *,
    session: AsyncSession,
    php_client: PHPClient | None,
    ktu_calc: KtuCalculator,
    discovered_project_periods: dict[tuple[int, dt.date, dt.date], dt.datetime],
    discovered_projects: set[int],
    project_id: int | None,
    period_start: dt.date | None,
    period_end: dt.date | None,
    token: str | None,
    fallback_calc_dt: dt.datetime,
) -> None:
    """Пересчитывает КТУ через PHP API; критическая ошибка PHP прерывает транзакцию."""
    if php_client is None:
        return

    targets: dict[tuple[int, dt.date, dt.date], dt.datetime] = dict(discovered_project_periods)
    if not targets and discovered_projects:
        p_start, p_end = resolve_ktu_period(period_start, period_end)
        for pid in discovered_projects:
            targets[(pid, p_start, p_end)] = fallback_calc_dt

    await _delete_stale_ktu_records(
        session,
        project_id=project_id,
        period_start=period_start,
        period_end=period_end,
        active_targets=set(targets.keys()),
    )

    for (pid, p_start, p_end), calc_dt in sorted(targets.items()):
        try:
            await ktu_calc.calculate_for_project(
                pid,
                period_start=p_start,
                period_end=p_end,
                token=token,
                persist=True,
                auto_commit=False,
                calculated_at=calc_dt,
            )
        except PHPNotFoundError as exc:
            logger.warning(
                "Skipping KTU recalculation for deleted project=%d (%s..%s): %s",
                pid,
                p_start,
                p_end,
                exc,
            )
