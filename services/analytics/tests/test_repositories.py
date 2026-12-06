import asyncio
import datetime as dt
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select

from app.infrastructure.db import (
    ActionLogModel,
    AnalyticsSummaryModel,
    KtuRecordModel,
    TaskDwellTimeModel,
    UserTaskLoadModel,
    async_session_factory,
    engine,
)
from app.infrastructure.repositories import (
    ActionLogRepository,
    AnalyticsSummaryRepository,
    KtuRepository,
    TaskDwellTimeRepository,
    UserTaskLoadRepository,
)

TEST_USER_ID = 999101
TEST_PROJECT_ID = 9910
TEST_ALT_PROJECT_ID = 9911
TEST_BOARD_ID = 9920
TEST_COMPANY_ID = 9930
TEST_TASK_ID = 99101


async def _cleanup_test_rows() -> None:
    """Удаляет тестовые записи из всех 5 таблиц аналитики."""
    async with async_session_factory() as session:
        await session.execute(delete(ActionLogModel).where(ActionLogModel.user_id == TEST_USER_ID))
        await session.execute(
            delete(TaskDwellTimeModel).where(TaskDwellTimeModel.task_id == TEST_TASK_ID)
        )
        await session.execute(
            delete(UserTaskLoadModel).where(UserTaskLoadModel.user_id == TEST_USER_ID)
        )
        await session.execute(delete(KtuRecordModel).where(KtuRecordModel.user_id == TEST_USER_ID))
        await session.execute(
            delete(AnalyticsSummaryModel).where(
                AnalyticsSummaryModel.scope_type == "project",
                AnalyticsSummaryModel.scope_id == TEST_PROJECT_ID,
            )
        )
        await session.commit()


@pytest_asyncio.fixture(autouse=True)
async def isolated_db_state() -> AsyncIterator[None]:
    """Очищает тестовые данные до и после каждого теста."""
    await _cleanup_test_rows()
    try:
        yield
    finally:
        await _cleanup_test_rows()
        # В pytest-asyncio с function-scope loop закрытие пула защищает от Event loop is closed.
        await engine.dispose()


@pytest.mark.asyncio
async def test_action_log_record_idempotency_and_concurrency() -> None:
    """5 параллельных воркеров не создают дубль, но разные проекты сохраняются отдельно."""
    created_at = dt.datetime(2026, 12, 1, 10, 0, 0)

    async def worker_record() -> int:
        async with async_session_factory() as session:
            row = await ActionLogRepository(session).record_action(
                user_id=TEST_USER_ID,
                action_type="task.created",
                entity_type="task",
                entity_id=TEST_TASK_ID,
                project_id=TEST_PROJECT_ID,
                board_id=TEST_BOARD_ID,
                company_id=TEST_COMPANY_ID,
                created_at=created_at,
            )
            return row.id

    ids = await asyncio.gather(*(worker_record() for _ in range(5)))

    async with async_session_factory() as session:
        repo = ActionLogRepository(session)
        other_project = await repo.record_action(
            user_id=TEST_USER_ID,
            action_type="task.created",
            entity_type="task",
            entity_id=TEST_TASK_ID,
            project_id=TEST_ALT_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            company_id=TEST_COMPANY_ID,
            created_at=created_at,
        )
        page = await repo.list_actions(user_id=TEST_USER_ID)

    assert len(set(ids)) == 1
    assert other_project.id != ids[0]
    assert page.total == 2


@pytest.mark.asyncio
async def test_action_log_filters_pagination_and_validation() -> None:
    """Проверяет фильтры, порядок пагинации, datetime-границы и ValueError."""
    async with async_session_factory() as session:
        repo = ActionLogRepository(session)
        await repo.record_action(
            user_id=TEST_USER_ID,
            action_type="task.created",
            entity_type="task",
            entity_id=TEST_TASK_ID,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            company_id=TEST_COMPANY_ID,
            created_at=dt.datetime(2026, 12, 1, 10, 0, 0),
        )
        await repo.record_action(
            user_id=TEST_USER_ID,
            action_type="task.moved",
            entity_type="task",
            entity_id=TEST_TASK_ID,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            company_id=TEST_COMPANY_ID,
            created_at=dt.datetime(2026, 12, 1, 12, 0, 0),
        )
        await repo.record_action(
            user_id=TEST_USER_ID,
            action_type="task.moved",
            entity_type="task",
            entity_id=TEST_TASK_ID,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            company_id=TEST_COMPANY_ID,
            created_at=dt.datetime(2026, 12, 8, 9, 0, 0),
        )

        page_1 = await repo.list_actions(
            user_id=TEST_USER_ID,
            board_id=TEST_BOARD_ID,
            company_id=TEST_COMPANY_ID,
            period_start=dt.date(2026, 12, 1),
            period_end=dt.date(2026, 12, 31),
            page=1,
            limit=2,
        )
        page_2 = await repo.list_actions(
            user_id=TEST_USER_ID,
            period_start=dt.date(2026, 12, 1),
            period_end=dt.date(2026, 12, 31),
            page=2,
            limit=2,
        )
        moved_only = await repo.list_actions(
            user_id=TEST_USER_ID,
            project_id=TEST_PROJECT_ID,
            action_type="task.moved",
        )
        dt_window = await repo.list_actions(
            user_id=TEST_USER_ID,
            period_start=dt.datetime(2026, 12, 1, 10, 0, 0),
            period_end=dt.datetime(2026, 12, 1, 12, 0, 0),
        )

        with pytest.raises(ValueError, match="page must be >= 1"):
            await repo.list_actions(page=0)
        with pytest.raises(ValueError, match="limit must be between 1 and 100"):
            await repo.list_actions(limit=101)
        with pytest.raises(ValueError, match="period_start must be <= period_end"):
            await repo.list_actions(
                period_start=dt.date(2026, 12, 10),
                period_end=dt.date(2026, 12, 1),
            )

    assert page_1.total == 3
    assert [item.created_at for item in page_1.items] == [
        dt.datetime(2026, 12, 8, 9, 0, 0),
        dt.datetime(2026, 12, 1, 12, 0, 0),
    ]
    assert [item.created_at for item in page_2.items] == [dt.datetime(2026, 12, 1, 10, 0, 0)]
    assert moved_only.total == 2
    assert dt_window.total == 2


@pytest.mark.asyncio
async def test_action_log_aggregations_by_type_and_interval() -> None:
    """Проверяет агрегации по action_type и интервалам day/week/month."""
    async with async_session_factory() as session:
        repo = ActionLogRepository(session)
        await repo.record_action(
            user_id=TEST_USER_ID,
            action_type="task.created",
            entity_type="task",
            entity_id=TEST_TASK_ID,
            project_id=TEST_PROJECT_ID,
            created_at=dt.datetime(2026, 12, 1, 10, 0, 0),
        )
        await repo.record_action(
            user_id=TEST_USER_ID,
            action_type="task.moved",
            entity_type="task",
            entity_id=TEST_TASK_ID,
            project_id=TEST_PROJECT_ID,
            created_at=dt.datetime(2026, 12, 1, 12, 0, 0),
        )
        await repo.record_action(
            user_id=TEST_USER_ID,
            action_type="task.moved",
            entity_type="task",
            entity_id=TEST_TASK_ID,
            project_id=TEST_PROJECT_ID,
            created_at=dt.datetime(2026, 12, 8, 9, 0, 0),
        )

        by_type = await repo.count_by_action_type(user_id=TEST_USER_ID, project_id=TEST_PROJECT_ID)
        by_day = await repo.aggregate_by_interval(interval="day", user_id=TEST_USER_ID)
        by_week = await repo.aggregate_by_interval(interval="week", user_id=TEST_USER_ID)
        by_month = await repo.aggregate_by_interval(interval="month", user_id=TEST_USER_ID)

        with pytest.raises(ValueError, match="Unsupported interval"):
            await repo.aggregate_by_interval(interval="year")  # type: ignore[arg-type]

    assert by_type == {"task.created": 1, "task.moved": 2}
    assert [(b.bucket, b.count) for b in by_day] == [("2026-12-01", 2), ("2026-12-08", 1)]
    assert [(b.bucket, b.count) for b in by_week] == [("2026-W49", 2), ("2026-W50", 1)]
    assert [(b.bucket, b.count) for b in by_month] == [("2026-12", 3)]


@pytest.mark.asyncio
async def test_task_dwell_time_concurrent_open_and_averages() -> None:
    """Проверяет параллельное open_interval (без 1213/дублей), close_interval и среднее."""
    t0 = dt.datetime(2026, 12, 6, 10, 0, 0)
    t1 = dt.datetime(2026, 12, 6, 11, 0, 0)
    t2 = dt.datetime(2026, 12, 6, 12, 0, 0)
    t3 = dt.datetime(2026, 12, 6, 13, 30, 0)

    async def worker_open() -> int:
        async with async_session_factory() as session:
            row = await TaskDwellTimeRepository(session).open_interval(
                task_id=TEST_TASK_ID,
                column_id=10,
                project_id=TEST_PROJECT_ID,
                board_id=TEST_BOARD_ID,
                entered_at=t0,
                user_id=TEST_USER_ID,
            )
            return row.id

    opened_ids = await asyncio.gather(*(worker_open() for _ in range(5)))
    assert len(set(opened_ids)) == 1

    async with async_session_factory() as session:
        repo = TaskDwellTimeRepository(session)
        assert await repo.close_interval(task_id=TEST_TASK_ID, column_id=99, left_at=t1) is None

        # Повторный open с другим entered_at пока интервал открыт -> та же запись
        reopened = await repo.open_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            entered_at=t1,
            user_id=TEST_USER_ID,
        )
        assert reopened.id == opened_ids[0]

        closed_1 = await repo.close_interval(task_id=TEST_TASK_ID, column_id=10, left_at=t1)
        assert closed_1 is not None and closed_1.dwell_seconds == 3600

        second_open = await repo.open_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            entered_at=t2,
            user_id=TEST_USER_ID,
        )
        closed_2 = await repo.close_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            left_at=t3,
            entered_at=t2,
        )
        closed_2_again = await repo.close_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            left_at=t3,
            entered_at=t2,
        )
        assert closed_2 is not None and closed_2_again is not None
        assert closed_2.id == second_open.id == closed_2_again.id
        assert closed_2.dwell_seconds == 5400

        await repo.open_interval(
            task_id=TEST_TASK_ID,
            column_id=12,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            entered_at=t3,
            user_id=TEST_USER_ID,
        )

        by_col = {
            s.column_id: s for s in await repo.get_average_by_column(project_id=TEST_PROJECT_ID)
        }
        board_stats = {
            s.column_id: s for s in await repo.get_average_by_column(board_id=TEST_BOARD_ID)
        }
        sys_stats = {s.column_id: s for s in await repo.get_average_by_column()}

    assert by_col[10].avg_dwell_seconds == 4500.0
    assert by_col[10].task_count == 1
    assert by_col[12].avg_dwell_seconds is None
    assert by_col[12].task_count == 1
    assert board_stats[10].avg_dwell_seconds == 4500.0
    assert sys_stats[10].avg_dwell_seconds is not None


@pytest.mark.asyncio
async def test_user_task_load_concurrent_null_project_and_stats() -> None:
    """Проверяет параллельный upsert (в т.ч. project_id=None без 1213), динамику и среднее."""

    async def worker_null_project(total: int) -> None:
        async with async_session_factory() as session:
            await UserTaskLoadRepository(session).upsert_daily_load(
                user_id=TEST_USER_ID,
                project_id=None,
                date=dt.date(2026, 12, 1),
                total_tasks=total,
                active_tasks=5,
                completed_tasks=total - 5,
            )

    await asyncio.gather(*(worker_null_project(10 + i) for i in range(5)))

    async with async_session_factory() as session:
        repo = UserTaskLoadRepository(session)
        null_count = await session.scalar(
            select(func.count(UserTaskLoadModel.id)).where(
                UserTaskLoadModel.user_id == TEST_USER_ID,
                UserTaskLoadModel.project_id.is_(None),
            )
        )
        empty_avg = await repo.get_average_load(user_id=TEST_USER_ID, project_id=TEST_PROJECT_ID)
        assert empty_avg.days_count == 0
        assert empty_avg.avg_total_tasks == 0.0

        await repo.upsert_daily_load(
            user_id=TEST_USER_ID,
            project_id=TEST_PROJECT_ID,
            date=dt.date(2026, 12, 1),
            total_tasks=4,
            active_tasks=2,
            completed_tasks=2,
        )
        updated = await repo.upsert_daily_load(
            user_id=TEST_USER_ID,
            project_id=TEST_PROJECT_ID,
            date=dt.date(2026, 12, 1),
            total_tasks=6,
            active_tasks=3,
            completed_tasks=3,
        )
        await repo.upsert_daily_load(
            user_id=TEST_USER_ID,
            project_id=TEST_PROJECT_ID,
            date=dt.date(2026, 12, 3),
            total_tasks=8,
            active_tasks=4,
            completed_tasks=4,
        )
        await session.commit()

        dynamics = await repo.get_dynamics(user_id=TEST_USER_ID, project_id=TEST_PROJECT_ID)
        avg_load = await repo.get_average_load(user_id=TEST_USER_ID, project_id=TEST_PROJECT_ID)

    assert null_count == 1
    assert updated.total_tasks == 6
    assert len(dynamics) == 2
    assert avg_load.avg_total_tasks == 7.0
    assert avg_load.days_count == 2


@pytest.mark.asyncio
async def test_ktu_and_summary_repositories_concurrent_and_overlap() -> None:
    """Проверяет параллельный upsert КТУ и all-time сводок (None) без дедлоков."""
    period_start = dt.date(2026, 12, 1)
    period_end = dt.date(2026, 12, 31)
    calc_time = dt.datetime(2026, 12, 6, 15, 0, 0)

    async def worker_upsert_ktu(ktu_val: str) -> None:
        async with async_session_factory() as session:
            await KtuRepository(session).upsert_ktu(
                user_id=TEST_USER_ID,
                project_id=TEST_PROJECT_ID,
                period_start=period_start,
                period_end=period_end,
                user_sp_sum=Decimal("10.00"),
                total_sp_sum=Decimal("40.00"),
                ktu_value=Decimal(ktu_val),
                calculated_at=calc_time,
            )
            await session.commit()

    async def worker_upsert_all_time_summary(val: str) -> None:
        async with async_session_factory() as session:
            await AnalyticsSummaryRepository(session).upsert_summary(
                scope_type="project",
                scope_id=TEST_PROJECT_ID,
                metric_key="total_tasks",
                metric_value=Decimal(val),
                period_start=None,
                period_end=None,
                calculated_at=calc_time,
            )

    await asyncio.gather(
        worker_upsert_ktu("25.00"),
        worker_upsert_ktu("30.00"),
        *(worker_upsert_all_time_summary(f"{20 + i}.0000") for i in range(5)),
    )

    async with async_session_factory() as session:
        ktu_repo = KtuRepository(session)
        summary_repo = AnalyticsSummaryRepository(session)

        await summary_repo.upsert_summary(
            scope_type="project",
            scope_id=TEST_PROJECT_ID,
            metric_key="tasks_completed",
            metric_value=Decimal("10.0000"),
            period_start=period_start,
            period_end=period_end,
            calculated_at=calc_time,
        )
        await summary_repo.upsert_summary(
            scope_type="project",
            scope_id=TEST_PROJECT_ID,
            metric_key="tasks_completed",
            metric_value=Decimal("15.0000"),
            period_start=period_start,
            period_end=period_end,
            calculated_at=calc_time,
        )
        await session.commit()

        ktu_count = await session.scalar(
            select(func.count(KtuRecordModel.id)).where(KtuRecordModel.user_id == TEST_USER_ID)
        )
        all_time_count = await session.scalar(
            select(func.count(AnalyticsSummaryModel.id)).where(
                AnalyticsSummaryModel.scope_type == "project",
                AnalyticsSummaryModel.scope_id == TEST_PROJECT_ID,
                AnalyticsSummaryModel.period_start.is_(None),
            )
        )
        by_project = await ktu_repo.get_by_project(
            project_id=TEST_PROJECT_ID,
            period_start=dt.date(2026, 12, 10),
            period_end=dt.date(2026, 12, 20),
        )
        by_user = await ktu_repo.get_by_user(user_id=TEST_USER_ID)
        period_summary = await summary_repo.get_summary(
            scope_type="project",
            scope_id=TEST_PROJECT_ID,
            period_start=period_start,
            period_end=period_end,
        )
        all_time_summary = await summary_repo.get_summary(
            scope_type="project",
            scope_id=TEST_PROJECT_ID,
        )
        with pytest.raises(ValueError, match="Unsupported scope_type"):
            await summary_repo.get_summary(
                scope_type="invalid",  # type: ignore[arg-type]
                scope_id=TEST_PROJECT_ID,
            )

    assert ktu_count == 1
    assert all_time_count == 1
    assert len(by_project) == 1
    assert len(by_user) == 1
    assert by_project[0].ktu_value in {Decimal("25.00"), Decimal("30.00")}
    assert len(period_summary) == 1
    assert period_summary[0].metric_value == Decimal("15.0000")
    assert len(all_time_summary) == 1


@pytest.mark.asyncio
async def test_close_interval_stale_replay_does_not_close_new_open_interval() -> None:
    """Повтор старого close_interval не затрагивает новый открытый интервал."""
    t_10 = dt.datetime(2026, 12, 6, 10, 0, 0)
    t_11 = dt.datetime(2026, 12, 6, 11, 0, 0)
    t_11_30 = dt.datetime(2026, 12, 6, 11, 30, 0)
    t_12 = dt.datetime(2026, 12, 6, 12, 0, 0)
    t_12_30 = dt.datetime(2026, 12, 6, 12, 30, 0)

    async with async_session_factory() as session:
        repo = TaskDwellTimeRepository(session)
        first = await repo.open_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            entered_at=t_10,
            user_id=TEST_USER_ID,
        )
        closed_first = await repo.close_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            left_at=t_11,
        )
        second = await repo.open_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            entered_at=t_12,
            user_id=TEST_USER_ID,
        )

        # Повтор старого события закрытия (11:00) без entered_at не должен закрыть интервал 12:00
        replayed = await repo.close_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            left_at=t_11,
        )
        # Устаревшее закрытие раньше entered_at=12:00 (11:30) не должно сохраниться
        stale_before_open = await repo.close_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            left_at=t_11_30,
        )
        with pytest.raises(ValueError, match="period_start must be <= period_end"):
            await repo.close_interval(
                task_id=TEST_TASK_ID,
                column_id=10,
                entered_at=t_12,
                left_at=t_11,
            )

        second_in_db = await session.scalar(
            select(TaskDwellTimeModel)
            .where(TaskDwellTimeModel.id == second.id)
            .execution_options(populate_existing=True)
        )
        assert second_in_db is not None
        assert second_in_db.left_at is None
        assert second_in_db.dwell_seconds is None

        closed_by_id = await repo.close_interval(
            task_id=TEST_TASK_ID,
            column_id=10,
            left_at=t_12_30,
            interval_id=second.id,
        )

    assert closed_first is not None and closed_first.dwell_seconds == 3600
    assert replayed is not None and replayed.id == first.id
    assert replayed.left_at == t_11
    assert replayed.dwell_seconds == 3600
    assert stale_before_open is None
    assert closed_by_id is not None
    assert closed_by_id.id == second.id
    assert closed_by_id.dwell_seconds == 1800
