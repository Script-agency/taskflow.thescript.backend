import asyncio
import datetime as dt
from collections.abc import AsyncIterator, Mapping
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.calculators.dwell_time import (
    ColumnDwellTimeDto,
    DwellTimeCalculator,
    format_dwell_human,
)
from app.config import settings
from app.infrastructure.db import TaskDwellTimeModel
from app.infrastructure.repositories import ColumnDwellStats, TaskDwellTimeRepository

TEST_USER_ID = 999201
TEST_PROJECT_ID = 9940
TEST_BOARD_ID = 9950
TEST_TASK_1_ID = 99201
TEST_TASK_2_ID = 99202
TEST_TASK_3_ID = 99203


async def _cleanup_dwell_rows(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Удаляет тестовые записи dwell time из MySQL."""
    async with session_factory() as session:
        await session.execute(
            delete(TaskDwellTimeModel).where(
                TaskDwellTimeModel.task_id.in_(
                    [TEST_TASK_1_ID, TEST_TASK_2_ID, TEST_TASK_3_ID],
                ),
            ),
        )
        await session.commit()


@pytest_asyncio.fixture
async def dwell_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Изолирует тесты в MySQL через локальный NullPool engine без dispose глобального engine."""
    test_engine = create_async_engine(settings.mysql_dsn, poolclass=NullPool)
    session_factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    await _cleanup_dwell_rows(session_factory)
    try:
        yield session_factory
    finally:
        await _cleanup_dwell_rows(session_factory)
        await test_engine.dispose()


def test_format_dwell_human_values() -> None:
    """Проверяет форматирование длительности и финальной колонки."""
    assert format_dwell_human(None) == "final"
    assert format_dwell_human(86400, is_final=True) == "final"
    assert format_dwell_human(0) == "0 sec"
    assert format_dwell_human(45) == "45 sec"
    assert format_dwell_human(60) == "1 min"
    assert format_dwell_human(1800) == "30 min"
    assert format_dwell_human(3600) == "1 hour"
    assert format_dwell_human(7200) == "2 hours"
    assert format_dwell_human(86400) == "1 day"
    assert format_dwell_human(172800) == "2 days"


@pytest.mark.asyncio
async def test_handle_event_redis_task_created() -> None:
    """Проверяет обработку TaskCreated в формате RedisEventPublisher."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    calc = DwellTimeCalculator(repo)

    await calc.handle_event(
        {
            "event_type": "TaskCreated",
            "entity_type": "Task",
            "entity_id": 10,
            "project_id": 2,
            "board_id": 3,
            "user_id": 42,
            "payload": {"column_id": 1},
            "occurred_at": "2026-12-06 10:00:00",
        },
    )

    repo.open_interval.assert_awaited_once_with(
        task_id=10,
        column_id=1,
        project_id=2,
        board_id=3,
        entered_at=dt.datetime(2026, 12, 6, 10, 0, 0),
        user_id=42,
    )


@pytest.mark.asyncio
async def test_handle_event_redis_task_moved_aware_iso() -> None:
    """Проверяет обработку TaskMovedToColumn с aware ISO timestamp."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    calc = DwellTimeCalculator(repo)

    await calc.handle_event(
        {
            "event_type": "TaskMovedToColumn",
            "entity_type": "Task",
            "entity_id": 10,
            "project_id": 2,
            "board_id": 3,
            "user_id": 42,
            "payload": {"oldColumnId": 1, "newColumnId": 2},
            "occurred_at": "2026-12-06T17:00:00+05:00",
        },
    )

    repo.close_interval.assert_awaited_once_with(
        task_id=10,
        column_id=1,
        left_at=dt.datetime(2026, 12, 6, 12, 0, 0),
    )
    repo.open_interval.assert_awaited_once_with(
        task_id=10,
        column_id=2,
        project_id=2,
        board_id=3,
        entered_at=dt.datetime(2026, 12, 6, 12, 0, 0),
        user_id=42,
    )


@pytest.mark.asyncio
async def test_handle_event_action_log_task_created() -> None:
    """Проверяет обработку TaskCreated в формате строки analytics_action_log."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    calc = DwellTimeCalculator(repo)

    await calc.handle_event(
        {
            "action_type": "TaskCreated",
            "entity_type": "Task",
            "entity_id": 15,
            "project_id": 2,
            "board_id": 3,
            "user_id": 7,
            "metadata": {"column_id": 10},
            "created_at": dt.datetime(2026, 12, 6, 10, 30, 0, tzinfo=dt.UTC),
        },
    )

    repo.open_interval.assert_awaited_once_with(
        task_id=15,
        column_id=10,
        project_id=2,
        board_id=3,
        entered_at=dt.datetime(2026, 12, 6, 10, 30, 0),
        user_id=7,
    )


@pytest.mark.asyncio
async def test_handle_event_action_log_task_moved() -> None:
    """Проверяет обработку TaskMovedToColumn в формате строки analytics_action_log."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    calc = DwellTimeCalculator(repo)

    await calc.handle_event(
        {
            "action_type": "TaskMovedToColumn",
            "entity_type": "Task",
            "entity_id": 15,
            "project_id": 2,
            "board_id": 3,
            "user_id": 7,
            "metadata": {"oldColumnId": 10, "newColumnId": 11},
            "created_at": "2026-12-06 12:30:00",
        },
    )

    repo.close_interval.assert_awaited_once_with(
        task_id=15,
        column_id=10,
        left_at=dt.datetime(2026, 12, 6, 12, 30, 0),
    )
    repo.open_interval.assert_awaited_once_with(
        task_id=15,
        column_id=11,
        project_id=2,
        board_id=3,
        entered_at=dt.datetime(2026, 12, 6, 12, 30, 0),
        user_id=7,
    )


@pytest.mark.asyncio
async def test_handle_task_moved_same_column_does_not_open_or_close_interval() -> None:
    """Перемещение в ту же колонку не закрывает и не открывает интервал заново."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    existing_interval = TaskDwellTimeModel(
        task_id=10,
        column_id=2,
        project_id=2,
        board_id=3,
        entered_at=dt.datetime(2026, 12, 6, 10, 0, 0),
        left_at=None,
        dwell_seconds=None,
        user_id=42,
    )
    repo.get_open_interval.return_value = existing_interval
    calc = DwellTimeCalculator(repo)

    closed, current = await calc.handle_task_moved(
        task_id=10,
        old_column_id=2,
        new_column_id=2,
        project_id=2,
        board_id=3,
        moved_at=dt.datetime(2026, 12, 6, 13, 0, 0),
    )

    assert closed is None
    assert current is existing_interval
    repo.get_open_interval.assert_awaited_once_with(task_id=10, column_id=2)
    repo.close_interval.assert_not_awaited()
    repo.open_interval.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_event_same_column_move_is_noop() -> None:
    """В handle_event перемещение в ту же колонку игнорируется без записи в БД."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    calc = DwellTimeCalculator(repo)

    await calc.handle_event(
        {
            "event_type": "TaskMovedToColumn",
            "entity_type": "Task",
            "entity_id": 10,
            "project_id": 2,
            "board_id": 3,
            "user_id": 42,
            "payload": {"oldColumnId": 5, "newColumnId": 5},
            "occurred_at": "2026-12-06 13:00:00",
        },
    )

    repo.close_interval.assert_not_awaited()
    repo.open_interval.assert_not_awaited()
    repo.get_open_interval.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_event_missing_timestamp_raises() -> None:
    """Отсутствие occurred_at и created_at в handle_event запрещено (без подмены на now())."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    calc = DwellTimeCalculator(repo)

    with pytest.raises(ValueError, match="Missing required field: occurred_at"):
        await calc.handle_event(
            {
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": 10,
                "project_id": 2,
                "board_id": 3,
                "payload": {"column_id": 1},
            },
        )

    repo.open_interval.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "error_pattern"),
    [
        (
            {"entity_id": 10, "occurred_at": "2026-12-06 10:00:00"},
            "Missing required field: event_type",
        ),
        (
            {
                "event_type": "CommentAdded",
                "entity_type": "Task",
                "entity_id": 10,
                "project_id": 2,
                "board_id": 3,
                "occurred_at": "2026-12-06 10:00:00",
            },
            "Unsupported dwell_time event",
        ),
        (
            {
                "event_type": "task.created",
                "entity_type": "Task",
                "entity_id": 10,
                "project_id": 2,
                "board_id": 3,
                "payload": {"column_id": 1},
                "occurred_at": "2026-12-06 10:00:00",
            },
            "Unsupported dwell_time event",
        ),
        (
            {
                "action_type": "TaskCreated",
                "entity_type": "Project",
                "entity_id": 99,
                "project_id": 2,
                "board_id": 3,
                "metadata": {"column_id": 10},
                "created_at": "2026-12-06 10:00:00",
            },
            "Unsupported entity_type",
        ),
        (
            {
                "event_type": "TaskMovedToColumn",
                "entity_type": "Task",
                "entity_id": 10,
                "project_id": 2,
                "board_id": 3,
                "payload": {"newColumnId": 2},
                "occurred_at": "2026-12-06 10:00:00",
            },
            "Missing required field: oldColumnId",
        ),
        (
            {
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": "not-an-int",
                "project_id": 2,
                "board_id": 3,
                "payload": {"column_id": 1},
                "occurred_at": "2026-12-06 10:00:00",
            },
            "Invalid integer field",
        ),
        (
            {
                "event_type": "TaskCreated",
                "entity_type": "Task",
                "entity_id": 10,
                "project_id": 2,
                "board_id": 3,
                "payload": {"column_id": 1},
                "occurred_at": "not-a-date",
            },
            "Invalid datetime value",
        ),
    ],
)
async def test_handle_event_validation_errors(
    payload: dict[str, Any],
    error_pattern: str,
) -> None:
    """Проверяет валидацию контракта событий в handle_event."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    calc = DwellTimeCalculator(repo)

    with pytest.raises(ValueError, match=error_pattern):
        await calc.handle_event(payload)


@pytest.mark.asyncio
async def test_build_report_includes_zero_task_columns_from_column_names() -> None:
    """Колонки из column_names без записей в БД включаются в отчёт с task_count=0."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    repo.get_average_by_column.return_value = [
        ColumnDwellStats(
            column_id=10,
            avg_dwell_seconds=86400.0,
            task_count=4,
            total_dwell_seconds=345600,
        ),
        ColumnDwellStats(
            column_id=11,
            avg_dwell_seconds=None,
            task_count=2,
            total_dwell_seconds=None,
        ),
    ]
    calc = DwellTimeCalculator(repo)
    names = {10: "To Do", 11: "In Progress", 12: "Review", 13: "Done"}

    report = await calc.calculate_by_board(
        200,
        final_column_ids={13},
        column_names=names,
    )

    assert report == [
        ColumnDwellTimeDto(
            column_id=10,
            column_name="To Do",
            avg_dwell_seconds=86400,
            avg_dwell_human="1 day",
            task_count=4,
            total_dwell_seconds=345600,
        ),
        ColumnDwellTimeDto(
            column_id=11,
            column_name="In Progress",
            avg_dwell_seconds=0,
            avg_dwell_human="0 sec",
            task_count=2,
            total_dwell_seconds=0,
        ),
        ColumnDwellTimeDto(
            column_id=12,
            column_name="Review",
            avg_dwell_seconds=0,
            avg_dwell_human="0 sec",
            task_count=0,
            total_dwell_seconds=0,
        ),
        ColumnDwellTimeDto(
            column_id=13,
            column_name="Done",
            avg_dwell_seconds=None,
            avg_dwell_human="final",
            task_count=0,
            total_dwell_seconds=None,
        ),
    ]
    schema_done = report[3].to_schema()
    assert schema_done.columnId == 13
    assert schema_done.avgDwellSeconds is None
    assert schema_done.avgDwellHuman == "final"
    assert schema_done.taskCount == 0


@pytest.mark.asyncio
async def test_calculate_scopes_defaults_and_empty() -> None:
    """Проверяет вызовы calculate_by_* по всем 4 разрезам, дефолтные имена и пустой ответ."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    repo.get_average_by_column.return_value = [
        ColumnDwellStats(
            column_id=10,
            avg_dwell_seconds=3600.0,
            task_count=2,
            total_dwell_seconds=7200,
        ),
        ColumnDwellStats(
            column_id=12,
            avg_dwell_seconds=7200.0,
            task_count=5,
            total_dwell_seconds=36000,
        ),
    ]
    calc = DwellTimeCalculator(repo)
    p_start = dt.date(2026, 12, 1)
    p_end = dt.date(2026, 12, 31)

    await calc.calculate_by_task(100, period_start=p_start, period_end=p_end, final_column_ids={12})
    repo.get_average_by_column.assert_awaited_with(
        task_id=100,
        period_start=p_start,
        period_end=p_end,
    )

    by_board = await calc.calculate_by_board(
        200,
        period_start=dt.datetime(2026, 12, 1, 5, 0, 0, tzinfo=dt.UTC),
        period_end=dt.datetime(2026, 12, 31, 23, 59, 0, tzinfo=dt.UTC),
        final_column_ids={12},
    )
    repo.get_average_by_column.assert_awaited_with(
        board_id=200,
        period_start=dt.datetime(2026, 12, 1, 5, 0, 0),
        period_end=dt.datetime(2026, 12, 31, 23, 59, 0),
    )
    assert [item.column_name for item in by_board] == ["Column 10", "Column 12"]
    assert by_board[1].avg_dwell_seconds is None
    assert by_board[1].avg_dwell_human == "final"

    await calc.calculate_by_project(300, period_start=p_start, final_column_ids={12})
    repo.get_average_by_column.assert_awaited_with(
        project_id=300,
        period_start=p_start,
        period_end=None,
    )

    await calc.calculate_by_system(period_end=p_end, final_column_ids={12})
    repo.get_average_by_column.assert_awaited_with(
        period_start=None,
        period_end=p_end,
    )

    repo.get_average_by_column.return_value = []
    assert await calc.calculate_by_project(999) == []


@pytest.mark.asyncio
async def test_integration_handle_event_moves_replay_and_periods(
    dwell_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Сквозной тест handle_event на реальном MySQL: перемещения, replay, колонки и периоды."""
    names = {10: "To Do", 11: "In Progress", 12: "Done", 13: "Backlog"}

    def _created(task_id: int, column_id: int, occurred_at: str) -> dict[str, Any]:
        return {
            "event_type": "TaskCreated",
            "entity_type": "Task",
            "entity_id": task_id,
            "project_id": TEST_PROJECT_ID,
            "board_id": TEST_BOARD_ID,
            "user_id": TEST_USER_ID,
            "payload": {"column_id": column_id},
            "occurred_at": occurred_at,
        }

    def _moved(
        task_id: int,
        old_col: int,
        new_col: int,
        occurred_at: str,
    ) -> dict[str, Any]:
        return {
            "event_type": "TaskMovedToColumn",
            "entity_type": "Task",
            "entity_id": task_id,
            "project_id": TEST_PROJECT_ID,
            "board_id": TEST_BOARD_ID,
            "user_id": TEST_USER_ID,
            "payload": {"oldColumnId": old_col, "newColumnId": new_col},
            "occurred_at": occurred_at,
        }

    async with dwell_session_factory() as session:
        calc = DwellTimeCalculator(TaskDwellTimeRepository(session))

        # Задача 1: To Do (2ч) -> In Progress (3ч) -> To Do (4ч) -> In Progress (2ч) -> Done
        await calc.handle_event(_created(TEST_TASK_1_ID, 10, "2026-12-06 10:00:00"))
        # Replay TaskCreated идемпотентен
        await calc.handle_event(_created(TEST_TASK_1_ID, 10, "2026-12-06 10:00:00"))
        await calc.handle_event(_moved(TEST_TASK_1_ID, 10, 11, "2026-12-06 12:00:00"))
        # Replay TaskMovedToColumn идемпотентен
        await calc.handle_event(_moved(TEST_TASK_1_ID, 10, 11, "2026-12-06 12:00:00"))
        # No-op перемещение в ту же колонку не портит интервалы
        await calc.handle_event(_moved(TEST_TASK_1_ID, 11, 11, "2026-12-06 13:00:00"))
        await calc.handle_event(_moved(TEST_TASK_1_ID, 11, 10, "2026-12-06 15:00:00"))
        await calc.handle_event(_moved(TEST_TASK_1_ID, 10, 11, "2026-12-06 19:00:00"))
        await calc.handle_event(_moved(TEST_TASK_1_ID, 11, 12, "2026-12-06 21:00:00"))

        # Задача 2: To Do (4ч) -> Done
        await calc.handle_event(_created(TEST_TASK_2_ID, 10, "2026-12-06 10:00:00"))
        await calc.handle_event(_moved(TEST_TASK_2_ID, 10, 12, "2026-12-06 14:00:00"))

        # Задача 3: 1 декабря в To Do (1ч), затем открыта в Backlog (13)
        await calc.handle_event(_created(TEST_TASK_3_ID, 10, "2026-12-01 10:00:00"))
        await calc.handle_event(_moved(TEST_TASK_3_ID, 10, 13, "2026-12-01 11:00:00"))

        task_1_rows_count = await session.scalar(
            select(func.count(TaskDwellTimeModel.id)).where(
                TaskDwellTimeModel.task_id == TEST_TASK_1_ID,
            ),
        )
        open_rows = list(
            (
                await session.scalars(
                    select(TaskDwellTimeModel).where(
                        TaskDwellTimeModel.task_id == TEST_TASK_1_ID,
                        TaskDwellTimeModel.left_at.is_(None),
                    ),
                )
            ).all(),
        )

        task_report = {
            item.column_id: item
            for item in await calc.calculate_by_task(
                TEST_TASK_1_ID,
                final_column_ids={12},
                column_names=names,
            )
        }
        board_dec6_with_names = {
            item.column_id: item
            for item in await calc.calculate_by_board(
                TEST_BOARD_ID,
                period_start=dt.date(2026, 12, 6),
                period_end=dt.date(2026, 12, 6),
                final_column_ids={12},
                column_names=names,
            )
        }
        board_dec6_no_names = {
            item.column_id: item
            for item in await calc.calculate_by_board(
                TEST_BOARD_ID,
                period_start=dt.date(2026, 12, 6),
                period_end=dt.date(2026, 12, 6),
                final_column_ids={12},
            )
        }
        project_all = {
            item.column_id: item
            for item in await calc.calculate_by_project(
                TEST_PROJECT_ID,
                final_column_ids={12},
                column_names=names,
            )
        }
        system_report = {
            item.column_id: item
            for item in await calc.calculate_by_system(
                final_column_ids={12},
                column_names=names,
            )
        }

        with pytest.raises(ValueError, match="period_start must be <= period_end"):
            await calc.calculate_by_project(
                TEST_PROJECT_ID,
                period_start=dt.date(2026, 12, 10),
                period_end=dt.date(2026, 12, 1),
            )

    assert task_1_rows_count == 5
    assert len(open_rows) == 1 and open_rows[0].column_id == 12

    # Задача 1: To Do (2ч + 4ч = 6ч, avg 3ч), In Progress (3ч + 2ч = 5ч, avg 2.5ч)
    assert task_report[10].total_dwell_seconds == 21600
    assert task_report[10].avg_dwell_seconds == 10800
    assert task_report[10].avg_dwell_human == "3 hours"
    assert task_report[11].total_dwell_seconds == 18000
    assert task_report[11].avg_dwell_seconds == 9000
    assert task_report[11].avg_dwell_human == "2 hours"
    assert task_report[12].avg_dwell_seconds is None
    assert task_report[12].avg_dwell_human == "final"
    assert task_report[13].task_count == 0
    assert task_report[13].avg_dwell_seconds == 0

    # За 6 декабря: To Do (2ч, 4ч, 4ч -> avg 12000 сек; 2 задачи).
    # Колонка 13 (Backlog) без записей за 6 декабря попадает в отчёт с task_count=0 при column_names
    assert board_dec6_with_names[10].avg_dwell_seconds == 12000
    assert board_dec6_with_names[10].task_count == 2
    assert board_dec6_with_names[13].task_count == 0
    assert board_dec6_with_names[13].avg_dwell_human == "0 sec"
    assert 13 not in board_dec6_no_names

    assert project_all[10].task_count == 3
    assert project_all[13].avg_dwell_seconds == 0
    assert project_all[13].avg_dwell_human == "0 sec"
    assert project_all[13].task_count == 1
    assert 10 in system_report and system_report[12].avg_dwell_human == "final"


@pytest.mark.asyncio
async def test_integration_concurrent_handle_event_no_duplicates(
    dwell_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Две параллельные сессии обрабатывают одинаковые PHP-события без дублей в MySQL."""
    created_payload = {
        "event_type": "TaskCreated",
        "entity_type": "Task",
        "entity_id": TEST_TASK_1_ID,
        "project_id": TEST_PROJECT_ID,
        "board_id": TEST_BOARD_ID,
        "user_id": TEST_USER_ID,
        "payload": {"column_id": 10},
        "occurred_at": "2026-12-06 10:00:00",
    }
    moved_payload = {
        "event_type": "TaskMovedToColumn",
        "entity_type": "Task",
        "entity_id": TEST_TASK_1_ID,
        "project_id": TEST_PROJECT_ID,
        "board_id": TEST_BOARD_ID,
        "user_id": TEST_USER_ID,
        "payload": {"oldColumnId": 10, "newColumnId": 11},
        "occurred_at": "2026-12-06 12:00:00",
    }

    async def _run_event(payload: Mapping[str, Any]) -> None:
        async with dwell_session_factory() as session:
            calc = DwellTimeCalculator(TaskDwellTimeRepository(session))
            await calc.handle_event(payload)

    await asyncio.gather(_run_event(created_payload), _run_event(created_payload))
    await asyncio.gather(_run_event(moved_payload), _run_event(moved_payload))

    async with dwell_session_factory() as read_session:
        rows = list(
            (
                await read_session.scalars(
                    select(TaskDwellTimeModel)
                    .where(TaskDwellTimeModel.task_id == TEST_TASK_1_ID)
                    .order_by(TaskDwellTimeModel.entered_at.asc(), TaskDwellTimeModel.id.asc()),
                )
            ).all(),
        )

    assert len(rows) == 2
    assert rows[0].column_id == 10
    assert rows[0].dwell_seconds == 7200
    assert rows[1].column_id == 11
    assert rows[1].left_at is None
