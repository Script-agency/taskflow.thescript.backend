from __future__ import annotations

import datetime as dt
import logging
import os
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.calculators.dwell_time import DwellTimeCalculator
from app.calculators.ktu import KtuCalculator
from app.calculators.summary import SummaryCalculator
from app.calculators.task_load import TaskLoadCalculator
from app.infrastructure.db import ActionLogModel
from app.infrastructure.php_client import PHPClient, PHPClientError
from app.infrastructure.redis_client import RedisClient
from app.infrastructure.repositories import (
    ActionLogRepository,
    AnalyticsSummaryRepository,
    KtuRepository,
    ScopeType,
    TaskDwellTimeRepository,
    UserTaskLoadRepository,
)
from app.orchestration.rebuild.contracts import (
    FilteredScanInfo,
    RebuildDataError,
    RebuildLockError,
    RebuildResult,
    action_log_to_payload,
    rebuild_advisory_lock,
    utc_now_naive,
)
from app.orchestration.rebuild.historical import prepopulate_historical_assignees
from app.orchestration.rebuild.reconcile import (
    recalculate_ktu,
    recompute_user_total_load_slices,
    reconcile_cross_project_summaries_on_dates,
    refresh_existing_all_time_summaries,
)
from app.orchestration.rebuild.replay import (
    close_post_period_dwell_intervals,
    fast_forward_post_period_task_states,
    replay_single_event,
    restore_pre_period_task_states,
)
from app.orchestration.rebuild.storage import (
    clear_all_derived_tables,
    clear_filtered_derived_tables,
    count_derived_records,
    fetch_action_batch,
    invalidate_redis_cache,
    scan_filtered_scope,
)

__all__ = [
    "RebuildDataError",
    "RebuildLockError",
    "RebuildResult",
    "RebuildService",
    "action_log_to_payload",
]

logger = logging.getLogger(__name__)


class RebuildService:
    """Сервис полного или фильтрованного идемпотентного пересчёта аналитики."""

    def __init__(
        self,
        db_engine: AsyncEngine,
        *,
        redis_client: RedisClient | None = None,
        php_client: PHPClient | None = None,
        batch_size: int = 500,
        lock_timeout_seconds: float = 60,
    ) -> None:
        """Инициализирует сервис пулом MySQL и опциональными клиентами Redis и PHP."""
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if lock_timeout_seconds <= 0:
            raise ValueError("lock_timeout_seconds must be > 0")
        self._db_engine = db_engine
        self._session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=db_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        self._redis_client = redis_client
        self._php_client = php_client
        self._batch_size = batch_size
        self._lock_timeout_seconds = lock_timeout_seconds

    async def rebuild(
        self,
        *,
        project_id: int | None = None,
        period_start: dt.date | None = None,
        period_end: dt.date | None = None,
        batch_size: int | None = None,
        token: str | None = None,
    ) -> RebuildResult:
        """Выполняет идемпотентный пересчёт производных таблиц по `analytics_action_log`."""
        effective_batch_size = self._batch_size if batch_size is None else batch_size
        if effective_batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if project_id is not None and project_id < 1:
            raise ValueError("project_id must be >= 1")
        if period_start is not None and period_end is not None and period_start > period_end:
            raise ValueError("period_start cannot be greater than period_end")

        started_at = utc_now_naive()
        is_full_rebuild = project_id is None and period_start is None and period_end is None
        effective_token = token if token is not None else (os.getenv("PHP_API_TOKEN") or None)

        affected_boards: set[int] = set()
        affected_users: set[int] = set()
        affected_companies: set[int] = set()
        affected_load_users: set[int] = set()
        affected_summary_scopes: set[tuple[ScopeType, int]] = set()
        affected_dates: set[dt.date] = set()

        processed_events = 0
        batches_processed = 0
        skipped_events = 0

        try:
            async with rebuild_advisory_lock(
                self._db_engine,
                timeout_seconds=self._lock_timeout_seconds,
            ):
                async with self._session_factory() as session:
                    async with session.begin():
                        final_columns_cache: dict[tuple[str, int], frozenset[int]] = {}
                        created_assignee_cache = await prepopulate_historical_assignees(
                            session,
                            self._php_client,
                            project_id=project_id,
                            period_start=period_start,
                            period_end=period_end,
                            final_columns_cache=final_columns_cache,
                            token=effective_token,
                            batch_size=effective_batch_size,
                        )
                        scan_info: FilteredScanInfo | None = None

                        if is_full_rebuild:
                            await clear_all_derived_tables(session, clear_ktu=True)
                        else:
                            scan_info = await scan_filtered_scope(
                                session,
                                project_id=project_id,
                                period_start=period_start,
                                period_end=period_end,
                                batch_size=effective_batch_size,
                                created_assignee_cache=created_assignee_cache,
                            )
                            affected_boards.update(scan_info.board_ids)
                            affected_companies.update(scan_info.company_ids)
                            affected_dates.update(scan_info.dates)
                            affected_load_users.update(scan_info.user_ids)
                            affected_users.update(scan_info.user_ids)

                            cleared_scopes = await clear_filtered_derived_tables(
                                session,
                                project_id=project_id,
                                board_ids=scan_info.board_ids,
                                affected_dates=scan_info.dates,
                                period_start=period_start,
                                period_end=period_end,
                                clear_ktu=False,
                            )
                            affected_summary_scopes.update(cleared_scopes)

                            if period_start is not None and scan_info.task_ids:
                                await restore_pre_period_task_states(
                                    session,
                                    self._php_client,
                                    task_ids=scan_info.task_ids,
                                    period_start=period_start,
                                    final_columns_cache=final_columns_cache,
                                    created_assignee_cache=created_assignee_cache,
                                    token=effective_token,
                                    batch_size=effective_batch_size,
                                )

                        dwell_repo = TaskDwellTimeRepository(session, auto_commit=False)
                        dwell_calc = DwellTimeCalculator(dwell_repo)
                        task_load_repo = UserTaskLoadRepository(session)
                        summary_repo = AnalyticsSummaryRepository(session)
                        action_repo = ActionLogRepository(session)
                        ktu_repo = KtuRepository(session)

                        task_load_calc = TaskLoadCalculator(
                            repository=task_load_repo,
                            summary_repository=summary_repo,
                            php_client=self._php_client,
                        )
                        summary_calc = SummaryCalculator(
                            summary_repository=summary_repo,
                            action_log_repository=action_repo,
                            dwell_time_repository=dwell_repo,
                            task_load_repository=task_load_repo,
                            ktu_repository=ktu_repo,
                            php_client=None,
                            redis_client=None,
                        )
                        ktu_calc = KtuCalculator(
                            repository=ktu_repo,
                            php_client=self._php_client,
                        )

                        discovered_project_periods: dict[
                            tuple[int, dt.date, dt.date],
                            dt.datetime,
                        ] = {}
                        discovered_projects: set[int] = set()
                        if project_id is not None:
                            discovered_projects.add(project_id)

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
                                batch_size=effective_batch_size,
                            )
                            if not batch:
                                break

                            batches_processed += 1
                            for row in batch:
                                payload = action_log_to_payload(row)
                                ok = await self._replay_single_event(
                                    session=session,
                                    payload=payload,
                                    row=row,
                                    dwell_calc=dwell_calc,
                                    task_load_calc=task_load_calc,
                                    summary_calc=summary_calc,
                                    final_columns_cache=final_columns_cache,
                                    created_assignee_cache=created_assignee_cache,
                                    discovered_projects=discovered_projects,
                                    discovered_project_periods=discovered_project_periods,
                                    affected_boards=affected_boards,
                                    affected_companies=affected_companies,
                                    affected_users=affected_users,
                                    affected_load_users=affected_load_users,
                                    affected_summary_scopes=affected_summary_scopes,
                                    affected_dates=affected_dates,
                                    token=effective_token,
                                )
                                if ok:
                                    processed_events += 1
                                else:
                                    skipped_events += 1

                            last_row = batch[-1]
                            last_created_at = last_row.created_at
                            last_id = last_row.id

                        if period_end is not None:
                            await close_post_period_dwell_intervals(
                                session,
                                project_id=project_id,
                                period_start=period_start,
                                period_end=period_end,
                                dwell_repo=dwell_repo,
                                batch_size=effective_batch_size,
                            )
                            if scan_info is not None and scan_info.task_ids:
                                await fast_forward_post_period_task_states(
                                    session,
                                    self._php_client,
                                    task_ids=scan_info.task_ids,
                                    period_end=period_end,
                                    final_columns_cache=final_columns_cache,
                                    created_assignee_cache=created_assignee_cache,
                                    token=effective_token,
                                    batch_size=effective_batch_size,
                                )

                        if project_id is not None:
                            await recompute_user_total_load_slices(
                                session,
                                task_load_repo=task_load_repo,
                                user_ids=affected_load_users,
                            )
                            await reconcile_cross_project_summaries_on_dates(
                                session,
                                self._php_client,
                                project_id=project_id,
                                project_boards=affected_boards,
                                dates=affected_dates,
                                summary_calc=summary_calc,
                                final_columns_cache=final_columns_cache,
                                created_assignee_cache=created_assignee_cache,
                                affected_summary_scopes=affected_summary_scopes,
                                batch_size=effective_batch_size,
                                token=effective_token,
                            )
                            await refresh_existing_all_time_summaries(
                                session,
                                summary_repo=summary_repo,
                                scopes=affected_summary_scopes,
                                calculated_at=started_at,
                            )
                        elif period_start is not None or period_end is not None:
                            await refresh_existing_all_time_summaries(
                                session,
                                summary_repo=summary_repo,
                                scopes=affected_summary_scopes,
                                calculated_at=started_at,
                            )

                        await recalculate_ktu(
                            session=session,
                            php_client=self._php_client,
                            ktu_calc=ktu_calc,
                            discovered_project_periods=discovered_project_periods,
                            discovered_projects=discovered_projects,
                            project_id=project_id,
                            period_start=period_start,
                            period_end=period_end,
                            token=effective_token,
                            fallback_calc_dt=started_at,
                        )

                        (
                            dwell_count,
                            task_load_count,
                            ktu_count,
                            summary_count,
                        ) = await count_derived_records(
                            session,
                            project_id=project_id,
                            board_ids=affected_boards,
                            period_start=period_start,
                            period_end=period_end,
                        )
        except PHPClientError as exc:
            logger.error(
                "Analytics rebuild aborted due to PHP API error (transaction rolled back): %s",
                exc,
            )
            raise
        except RebuildDataError as exc:
            logger.error(
                "Analytics rebuild aborted due to unrecoverable historical data "
                "(transaction rolled back): %s",
                exc,
            )
            raise

        affected_users.update(affected_load_users)
        for scope_type, scope_id in affected_summary_scopes:
            if scope_type == "user":
                affected_users.add(scope_id)
            elif scope_type == "company":
                affected_companies.add(scope_id)
            elif scope_type == "board":
                affected_boards.add(scope_id)

        invalidated_keys = await invalidate_redis_cache(
            self._redis_client,
            is_full_rebuild=is_full_rebuild,
            project_id=project_id,
            board_ids=affected_boards,
            user_ids=affected_users,
            company_ids=affected_companies,
        )

        finished_at = utc_now_naive()
        logger.info(
            "Analytics rebuild completed: events=%d batches=%d skipped=%d "
            "dwell=%d task_load=%d ktu=%d summary=%d cache_invalidated=%d",
            processed_events,
            batches_processed,
            skipped_events,
            dwell_count,
            task_load_count,
            ktu_count,
            summary_count,
            invalidated_keys,
        )
        return RebuildResult(
            status="completed",
            processed_events=processed_events,
            batches_processed=batches_processed,
            skipped_events=skipped_events,
            dwell_time_records=dwell_count,
            task_load_records=task_load_count,
            ktu_records=ktu_count,
            summary_records=summary_count,
            cache_keys_invalidated=invalidated_keys,
            project_id=project_id,
            period_start=period_start,
            period_end=period_end,
            started_at=started_at,
            finished_at=finished_at,
        )

    async def _replay_single_event(
        self,
        *,
        session: AsyncSession,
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
        """Делегирует реплей одного события модулю `rebuild.replay`."""
        return await replay_single_event(
            session=session,
            php_client=self._php_client,
            payload=payload,
            row=row,
            dwell_calc=dwell_calc,
            task_load_calc=task_load_calc,
            summary_calc=summary_calc,
            final_columns_cache=final_columns_cache,
            created_assignee_cache=created_assignee_cache,
            discovered_projects=discovered_projects,
            discovered_project_periods=discovered_project_periods,
            affected_boards=affected_boards,
            affected_companies=affected_companies,
            affected_users=affected_users,
            affected_load_users=affected_load_users,
            affected_summary_scopes=affected_summary_scopes,
            affected_dates=affected_dates,
            token=token,
        )
