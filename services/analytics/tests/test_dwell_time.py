import datetime as dt
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select

from app.calculators.dwell_time import (
    ColumnDwellTimeDto,
    DwellTimeCalculator,
    format_dwell_human,
)
from app.infrastructure.db import TaskDwellTimeModel, async_session_factory, engine
from app.infrastructure.repositories import ColumnDwellStats, TaskDwellTimeRepository

TEST_USER_ID = 999201
TEST_PROJECT_ID = 9940
TEST_BOARD_ID = 9950
TEST_TASK_1_ID = 99201
TEST_TASK_2_ID = 99202
TEST_TASK_3_ID = 99203


async def _cleanup_dwell_rows() -> None:
    """Удаляет тестовые записи dwell time из MySQL."""
    async with async_session_factory() as session:
        await session.execute(
            delete(TaskDwellTimeModel).where(
                TaskDwellTimeModel.task_id.in_(
                    [TEST_TASK_1_ID, TEST_TASK_2_ID, TEST_TASK_3_ID],
                ),
            ),
        )
        await session.commit()


@pytest_asyncio.fixture
async def clean_dwell_db() -> AsyncIterator[None]:
    """Изолирует тестовые строки в таблице analytics_task_dwell_time."""
    await _cleanup_dwell_rows()
    try:
        yield
    finally:
        await _cleanup_dwell_rows()
        await engine.dispose()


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
async def test_unit_handle_events_action_log_and_validation() -> None:
    """Проверяет TaskCreated/TaskMoved, формат analytics_action_log, Unix timestamp и ошибки."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    calc = DwellTimeCalculator(repo)

    # 1. CamelCase + ISO-дата со смещением часового пояса
    await calc.handle_event(
        {
            "event_type": "TaskCreatedEvent",
            "taskId": 10,
            "columnId": 1,
            "projectId": 2,
            "boardId": 3,
            "createdBy": 42,
            "occurredAt": "2026-12-06T15:00:00+05:00",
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

    # 2. Snake_case + aware datetime (UTC)
    repo.reset_mock()
    await calc.handle_event(
        {
            "event_type": "task_moved",
            "task_id": 10,
            "old_column_id": 1,
            "new_column_id": 2,
            "project_id": 2,
            "board_id": 3,
            "moved_by": 42,
            "occurred_at": dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=dt.UTC),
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

    # 3. Формат analytics_action_log: entity_id + вложенный metadata + Unix timestamp
    repo.reset_mock()
    ts_created = int(dt.datetime(2026, 12, 6, 10, 30, 0, tzinfo=dt.UTC).timestamp())
    await calc.handle_event(
        {
            "action_type": "task.created",
            "entity_type": "task",
            "entity_id": 15,
            "project_id": 2,
            "board_id": 3,
            "user_id": 7,
            "metadata": {"columnId": 10},
            "timestamp": ts_created,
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

    repo.reset_mock()
    await calc.handle_event(
        {
            "action_type": "task.moved",
            "entity_type": "task",
            "entity_id": 15,
            "project_id": 2,
            "board_id": 3,
            "user_id": 7,
            "metadata": {
                "oldColumnId": 10,
                "newColumnId": 11,
                "movedBy": 99,
            },
            "created_at": "2026-12-06T12:30:00Z",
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
        user_id=99,
    )

    # 4. Перемещение в ту же колонку не вызывает close_interval
    repo.reset_mock()
    closed, _ = await calc.handle_task_moved(
        task_id=10,
        old_column_id=2,
        new_column_id=2,
        project_id=2,
        board_id=3,
        moved_at=dt.datetime(2026, 12, 6, 13, 0, 0),
    )
    assert closed is None
    repo.close_interval.assert_not_awaited()
    repo.open_interval.assert_awaited_once()

    # 5. Ошибки валидации: нет event_type, неподдерживаемое событие, не-task entity_type,
    #    отсутствующие поля, битые числа и даты
    with pytest.raises(ValueError, match="Missing required field: event_type"):
        await calc.handle_event({"task_id": 10})
    with pytest.raises(ValueError, match="Unsupported dwell_time event"):
        await calc.handle_event(
            {
                "event_type": "comment_added",
                "task_id": 10,
                "project_id": 2,
                "board_id": 3,
            },
        )
    with pytest.raises(ValueError, match="Missing required field: task_id"):
        await calc.handle_event(
            {
                "action_type": "task.created",
                "entity_type": "project",
                "entity_id": 99,
                "project_id": 2,
                "board_id": 3,
                "metadata": {"columnId": 10},
            },
        )
    with pytest.raises(ValueError, match="Missing required field: old_column_id"):
        await calc.handle_event(
            {
                "event_type": "TaskMovedToColumnEvent",
                "taskId": 10,
                "newColumnId": 2,
                "projectId": 2,
                "boardId": 3,
            },
        )
    with pytest.raises(ValueError, match="Invalid integer field"):
        await calc.handle_event(
            {
                "event_type": "TaskCreatedEvent",
                "taskId": "not-an-int",
                "columnId": 1,
                "projectId": 2,
                "boardId": 3,
            },
        )
    with pytest.raises(ValueError, match="Invalid datetime value"):
        await calc.handle_event(
            {
                "event_type": "TaskCreatedEvent",
                "taskId": 10,
                "columnId": 1,
                "projectId": 2,
                "boardId": 3,
                "occurredAt": "not-a-date",
            },
        )


@pytest.mark.asyncio
async def test_unit_final_vs_open_nonfinal_defaults_empty_and_scopes() -> None:
    """Проверяет нефинальную колонку с NULL avg, финальную колонку, пустой ответ и периоды."""
    repo = AsyncMock(spec=TaskDwellTimeRepository)
    repo.get_average_by_column.return_value = [
        ColumnDwellStats(
            column_id=10,
            avg_dwell_seconds=86400.0,
            task_count=4,
            total_dwell_seconds=345600,
        ),
        # Нефинальная колонка только с открытыми интервалами -> 0 / "0 sec" (НЕ "final"!)
        ColumnDwellStats(
            column_id=11,
            avg_dwell_seconds=None,
            task_count=2,
            total_dwell_seconds=None,
        ),
        # Финальная колонка даже с закрытым интервалом -> None / "final"
        ColumnDwellStats(
            column_id=12,
            avg_dwell_seconds=3600.0,
            task_count=10,
            total_dwell_seconds=36000,
        ),
    ]
    calc = DwellTimeCalculator(repo)
    names = {10: "To Do", 11: "In Progress", 12: "Done"}
    p_start = dt.date(2026, 12, 1)
    p_end = dt.date(2026, 12, 31)

    by_task = await calc.calculate_by_task(
        100,
        period_start=p_start,
        period_end=p_end,
        final_column_ids={12},
        column_names=names,
    )
    repo.get_average_by_column.assert_awaited_with(
        task_id=100,
        period_start=p_start,
        period_end=p_end,
    )

    # Проверяем дефолтные имена колонок (column_names=None) и нормализацию aware datetime периода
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
    assert [item.column_name for item in by_board] == ["Column 10", "Column 11", "Column 12"]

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

    assert by_task == [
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
            column_name="Done",
            avg_dwell_seconds=None,
            avg_dwell_human="final",
            task_count=10,
            total_dwell_seconds=None,
        ),
    ]
    schema_item = by_task[2].to_schema()
    assert schema_item.columnId == 12
    assert schema_item.columnName == "Done"
    assert schema_item.avgDwellSeconds is None
    assert schema_item.avgDwellHuman == "final"
    assert schema_item.taskCount == 10

    # Пустой результат
    repo.get_average_by_column.return_value = []
    assert await calc.calculate_by_project(999) == []


@pytest.mark.asyncio
async def test_integration_sequential_moves_replay_open_nonfinal_and_periods(
    clean_dwell_db: None,
) -> None:
    """Сквозной тест: перемещения, replay-идемпотентность, открытая нефинальная колонка и период."""
    t_old_10 = dt.datetime(2026, 12, 1, 10, 0, 0)
    t_old_11 = dt.datetime(2026, 12, 1, 11, 0, 0)
    t_10 = dt.datetime(2026, 12, 6, 10, 0, 0)
    t_12 = dt.datetime(2026, 12, 6, 12, 0, 0)
    t_14 = dt.datetime(2026, 12, 6, 14, 0, 0)
    t_15 = dt.datetime(2026, 12, 6, 15, 0, 0)
    t_19 = dt.datetime(2026, 12, 6, 19, 0, 0)
    t_21 = dt.datetime(2026, 12, 6, 21, 0, 0)
    names = {10: "To Do", 11: "In Progress", 12: "Done", 13: "Backlog"}

    async with async_session_factory() as session:
        repo = TaskDwellTimeRepository(session)
        calc = DwellTimeCalculator(repo)

        # Задача 1: To Do (2ч) -> In Progress (3ч) -> To Do (4ч) -> In Progress (2ч) -> Done
        await calc.handle_task_created(
            task_id=TEST_TASK_1_ID,
            column_id=10,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            entered_at=t_10,
            user_id=TEST_USER_ID,
        )
        # Повторная доставка (replay) TaskCreatedEvent не создаёт дубликат
        await calc.handle_task_created(
            task_id=TEST_TASK_1_ID,
            column_id=10,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            entered_at=t_10,
            user_id=TEST_USER_ID,
        )
        closed_1, _ = await calc.handle_task_moved(
            task_id=TEST_TASK_1_ID,
            old_column_id=10,
            new_column_id=11,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            moved_at=t_12,
            user_id=TEST_USER_ID,
        )
        # Повторная доставка (replay) TaskMovedToColumnEvent идемпотентна
        closed_1_replay, _ = await calc.handle_task_moved(
            task_id=TEST_TASK_1_ID,
            old_column_id=10,
            new_column_id=11,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            moved_at=t_12,
            user_id=TEST_USER_ID,
        )
        closed_2, _ = await calc.handle_task_moved(
            task_id=TEST_TASK_1_ID,
            old_column_id=11,
            new_column_id=10,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            moved_at=t_15,
            user_id=TEST_USER_ID,
        )
        closed_3, _ = await calc.handle_task_moved(
            task_id=TEST_TASK_1_ID,
            old_column_id=10,
            new_column_id=11,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            moved_at=t_19,
            user_id=TEST_USER_ID,
        )
        closed_4, opened_done = await calc.handle_task_moved(
            task_id=TEST_TASK_1_ID,
            old_column_id=11,
            new_column_id=12,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            moved_at=t_21,
            user_id=TEST_USER_ID,
        )

        # Задача 2: To Do (4ч) -> Done
        await calc.handle_task_created(
            task_id=TEST_TASK_2_ID,
            column_id=10,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            entered_at=t_10,
            user_id=TEST_USER_ID,
        )
        await calc.handle_task_moved(
            task_id=TEST_TASK_2_ID,
            old_column_id=10,
            new_column_id=12,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            moved_at=t_14,
            user_id=TEST_USER_ID,
        )

        # Задача 3: 1 декабря была в To Do (1ч), затем перемещена в нефинальную Backlog (13)
        await calc.handle_task_created(
            task_id=TEST_TASK_3_ID,
            column_id=10,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            entered_at=t_old_10,
            user_id=TEST_USER_ID,
        )
        await calc.handle_task_moved(
            task_id=TEST_TASK_3_ID,
            old_column_id=10,
            new_column_id=13,
            project_id=TEST_PROJECT_ID,
            board_id=TEST_BOARD_ID,
            moved_at=t_old_11,
            user_id=TEST_USER_ID,
        )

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
        # Фильтр по 6 декабря исключает интервал задачи 3 от 1 декабря
        board_dec6 = {
            item.column_id: item
            for item in await calc.calculate_by_board(
                TEST_BOARD_ID,
                period_start=dt.date(2026, 12, 6),
                period_end=dt.date(2026, 12, 6),
                final_column_ids={12},
                column_names=names,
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

    assert closed_1 is not None and closed_1.dwell_seconds == 7200
    assert closed_1_replay is not None and closed_1_replay.id == closed_1.id
    assert closed_2 is not None and closed_2.dwell_seconds == 10800
    assert closed_3 is not None and closed_3.dwell_seconds == 14400
    assert closed_4 is not None and closed_4.dwell_seconds == 7200
    assert opened_done.left_at is None
    assert task_1_rows_count == 5
    assert len(open_rows) == 1 and open_rows[0].column_id == 12

    # Разрез task для задачи 1: To Do (2ч + 4ч = 6ч, avg 3ч), In Progress (3ч + 2ч = 5ч, avg 2.5ч)
    assert task_report[10].total_dwell_seconds == 21600
    assert task_report[10].avg_dwell_seconds == 10800
    assert task_report[10].avg_dwell_human == "3 hours"
    assert task_report[11].total_dwell_seconds == 18000
    assert task_report[11].avg_dwell_seconds == 9000
    assert task_report[11].avg_dwell_human == "2 hours"
    assert task_report[12].avg_dwell_seconds is None
    assert task_report[12].avg_dwell_human == "final"

    # Разрез board за 6 декабря (To Do: 2ч, 4ч, 4ч -> avg 12000 сек; 2 уникальные задачи)
    assert board_dec6[10].avg_dwell_seconds == 12000
    assert board_dec6[10].task_count == 2
    assert 13 not in board_dec6
    assert board_dec6[12].avg_dwell_seconds is None
    assert board_dec6[12].avg_dwell_human == "final"

    # Разрез project за всё время: нефинальная колонка 13 только с открытым интервалом -> 0 / 0 sec
    assert project_all[10].task_count == 3
    assert project_all[13].avg_dwell_seconds == 0
    assert project_all[13].avg_dwell_human == "0 sec"
    assert project_all[13].total_dwell_seconds == 0
    assert project_all[13].task_count == 1
    assert 10 in system_report and system_report[12].avg_dwell_human == "final"
