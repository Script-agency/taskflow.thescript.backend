import datetime as dt
from collections.abc import AsyncIterator
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select

from app.calculators.ktu import (
    KtuCalculator,
    extract_task_sp,
    resolve_ktu_period,
)
from app.infrastructure.db import KtuRecordModel, async_session_factory, engine
from app.infrastructure.php_client import PHPClient
from app.infrastructure.repositories import KtuRepository

TEST_PROJECT_ID = 9960
TEST_USER_1_ID = 999301
TEST_USER_2_ID = 999302
TEST_USER_3_ID = 999303


async def _cleanup_ktu_rows() -> None:
    """Удаляет тестовые записи КТУ из MySQL."""
    async with async_session_factory() as session:
        await session.execute(
            delete(KtuRecordModel).where(KtuRecordModel.project_id == TEST_PROJECT_ID),
        )
        await session.commit()


@pytest_asyncio.fixture
async def clean_ktu_db() -> AsyncIterator[None]:
    """Изолирует тестовые строки в таблице analytics_ktu_records."""
    await _cleanup_ktu_rows()
    try:
        yield
    finally:
        await _cleanup_ktu_rows()
        await engine.dispose()


def test_resolve_ktu_period_defaults_and_validation() -> None:
    """Проверяет дефолтный период (текущий календарный месяц) и валидацию границ."""
    start, end = resolve_ktu_period(reference_date=dt.date(2026, 2, 14))
    assert start == dt.date(2026, 2, 1)
    assert end == dt.date(2026, 2, 28)

    assert resolve_ktu_period(period_end=dt.date(2026, 12, 15)) == (
        dt.date(2026, 12, 1),
        dt.date(2026, 12, 15),
    )
    assert resolve_ktu_period(period_start=dt.date(2026, 11, 10)) == (
        dt.date(2026, 11, 10),
        dt.date(2026, 11, 30),
    )
    with pytest.raises(ValueError, match="period_start must be <= period_end"):
        resolve_ktu_period(dt.date(2026, 12, 20), dt.date(2026, 12, 1))


def test_extract_task_sp_stickers_complexity_and_exclusions() -> None:
    """Проверяет извлечение SP из стикеров/полей, complexity/difficulty и исключение пустых."""
    # Несколько SP-стикеров на одной задаче (в т.ч. data как JSON-строка) суммируются
    task_multi_sp = {
        "id": 1,
        "stickers": [
            {"name": "SP", "data": '{"value": 3}'},
            {"name": "SP: 2.5", "data": None},
            {"name": "bug", "data": None},
        ],
        "deletedAt": "",
    }
    assert extract_task_sp(task_multi_sp) == Decimal("5.5")

    # Прямое поле storyPoints (например, уже обогащённое PHPClient)
    assert extract_task_sp({"id": 2, "storyPoints": "8"}) == Decimal("8")

    # Fallback на complexity и difficulty (поля и стикеры)
    assert extract_task_sp({"id": 3, "complexity": 4}) == Decimal("4")
    assert extract_task_sp({"id": 4, "difficulty": "2,5"}) == Decimal("2.5")
    task_ru_comp = {"id": 5, "stickers": [{"name": "сложность: 3", "data": None}]}
    assert extract_task_sp(task_ru_comp) == Decimal("3")

    # Задачи без SP/сложности, с 0/отрицательными, нечисловыми или удалённые -> None
    assert extract_task_sp({"id": 6, "stickers": [{"name": "urgent"}]}) is None
    assert extract_task_sp({"id": 7, "storyPoints": 0, "complexity": -1}) is None
    assert extract_task_sp({"id": 8, "complexity": "hard"}) is None
    assert extract_task_sp({"id": 9, "storyPoints": 5, "deletedAt": "2026-12-05T10:00:00Z"}) is None


@pytest.mark.asyncio
async def test_unit_ktu_formula_zero_division_and_sum_le_100() -> None:
    """Проверяет формулу КТУ, незавершённые задачи, деление на 0 и сумму <= 100%."""
    repo = AsyncMock(spec=KtuRepository)
    calc = KtuCalculator(repo)
    p_start = dt.date(2026, 12, 1)
    p_end = dt.date(2026, 12, 31)
    calc_dt = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)

    # 1. Проект без задач с SP -> деление на ноль обработано, возвращается []
    empty_res = await calc.calculate_from_tasks(
        project_id=10,
        tasks=[
            {"id": 1, "columnId": 12, "assignedTo": 1},
            {"id": 2, "columnId": 10, "assignedTo": 2, "storyPoints": 0},
        ],
        final_column_ids={12},
        period_start=p_start,
        period_end=p_end,
        calculated_at=calc_dt,
    )
    assert empty_res == []
    repo.upsert_ktu.assert_not_awaited()
    repo.delete_by_project_period.assert_awaited_once_with(
        project_id=10,
        period_start=p_start,
        period_end=p_end,
    )

    # 2. Смешанные задачи: завершённые + незавершённые + без SP + вне периода
    # В знаменателе за декабрь: 5 (u1, Done) + 3 (u2, Done) + 2 (u2, In Progress) = 10 SP
    # Задача id=4 без SP исключена; задача id=5 из ноября вне периода; задача id=6 удалена
    repo.reset_mock()
    tasks = [
        {
            "id": 1,
            "columnId": 12,
            "assignedTo": 101,
            "stickers": [{"name": "SP", "data": {"value": 5}}],
            "updatedAt": "2026-12-05T10:00:00Z",
        },
        {
            "id": 2,
            "columnId": 12,
            "assignedTo": 102,
            "complexity": 3,
            "updatedAt": "2026-12-06T10:00:00Z",
        },
        {
            "id": 3,
            "columnId": 11,
            "assignedTo": 102,
            "difficulty": 2,
            "createdAt": "2026-12-04T10:00:00Z",
        },
        {
            "id": 4,
            "columnId": 12,
            "assignedTo": 101,
            "updatedAt": "2026-12-07T10:00:00Z",
        },
        {
            "id": 5,
            "columnId": 12,
            "assignedTo": 101,
            "storyPoints": 10,
            "updatedAt": "2026-11-20T10:00:00Z",
        },
        {
            "id": 6,
            "columnId": 12,
            "assignedTo": 101,
            "storyPoints": 7,
            "deletedAt": "2026-12-08T10:00:00Z",
            "updatedAt": "2026-12-08T10:00:00Z",
        },
    ]
    res = await calc.calculate_from_tasks(
        project_id=10,
        tasks=tasks,
        final_column_ids={12},
        period_start=p_start,
        period_end=p_end,
        calculated_at=calc_dt,
    )
    assert len(res) == 2
    assert res[0].user_id == 101
    assert res[0].user_sp_sum == Decimal("5.00")
    assert res[0].total_sp_sum == Decimal("10.00")
    assert res[0].ktu_value == Decimal("50.00")
    assert res[1].user_id == 102
    assert res[1].user_sp_sum == Decimal("3.00")
    assert res[1].total_sp_sum == Decimal("10.00")
    assert res[1].ktu_value == Decimal("30.00")
    assert sum((item.ktu_value for item in res), Decimal("0.00")) <= Decimal("100.00")
    assert res[0].to_schema().ktuValue == 50.0
    assert repo.upsert_ktu.await_count == 2
    repo.commit.assert_awaited_once()

    # 3. Краевой случай округления: 6 участников по 1/6 SP (16.6666...%) -> сумма <= 100.00%
    six_tasks = [
        {"id": i, "columnId": 12, "assignedTo": 200 + i, "storyPoints": 1} for i in range(1, 7)
    ]
    six_res = await calc.calculate_from_tasks(
        project_id=10,
        tasks=six_tasks,
        final_column_ids={12},
        period_start=p_start,
        period_end=p_end,
        persist=False,
    )
    total_ktu = sum((item.ktu_value for item in six_res), Decimal("0.00"))
    assert all(item.ktu_value == Decimal("16.66") for item in six_res)
    assert total_ktu == Decimal("99.96")
    assert total_ktu <= Decimal("100.00")

    # 4. member_ids (участник с 0%), завершённая задача без assignedTo и NaN timestamp
    edge_res = await calc.calculate_from_tasks(
        project_id=10,
        tasks=[
            {
                "id": 10,
                "columnId": 12,
                "assignedTo": 301,
                "storyPoints": 5,
                "updatedAt": float("nan"),
                "createdAt": "2026-12-05T10:00:00Z",
            },
            {
                "id": 11,
                "columnId": 12,
                "assignedTo": None,
                "storyPoints": 5,
                "createdAt": "2026-12-06T10:00:00Z",
            },
        ],
        final_column_ids={12},
        period_start=p_start,
        period_end=p_end,
        member_ids={301, 302},
        persist=False,
    )
    assert [(r.user_id, r.user_sp_sum, r.total_sp_sum, r.ktu_value) for r in edge_res] == [
        (301, Decimal("5.00"), Decimal("10.00"), Decimal("50.00")),
        (302, Decimal("0.00"), Decimal("10.00"), Decimal("0.00")),
    ]


@pytest.mark.asyncio
async def test_unit_calculate_for_project_with_php_client() -> None:
    """Проверяет calculate_for_project через PHPClient и ошибку при отсутствии клиента."""
    repo = AsyncMock(spec=KtuRepository)
    calc_no_client = KtuCalculator(repo)
    with pytest.raises(RuntimeError, match="PHPClient is required"):
        await calc_no_client.calculate_for_project(10)

    php_client = AsyncMock(spec=PHPClient)
    php_client.get_project_columns.return_value = [
        {"id": 10, "name": "To Do", "isFinal": False},
        {"id": 12, "name": "Done", "isFinal": True},
    ]
    php_client.get_project_tasks_metadata.return_value = [
        {"id": 1, "columnId": 12, "assignedTo": 501, "storyPoints": 8},
        {"id": 2, "columnId": 10, "assignedTo": 502, "storyPoints": 2},
    ]

    calc = KtuCalculator(repo, php_client=php_client)
    res = await calc.calculate_for_project(
        10,
        period_start=dt.date(2026, 12, 1),
        period_end=dt.date(2026, 12, 31),
        token="secret-token",
        persist=False,
    )
    php_client.get_project_columns.assert_awaited_once_with(10, token="secret-token")
    php_client.get_project_tasks_metadata.assert_awaited_once_with(10, token="secret-token")
    assert [(r.user_id, r.ktu_value) for r in res] == [
        (501, Decimal("80.00")),
        (502, Decimal("0.00")),
    ]


@pytest.mark.asyncio
async def test_integration_ktu_persistence_recalculation_and_reads(
    clean_ktu_db: None,
) -> None:
    """Сквозной тест: сохранение КТУ в analytics_ktu_records, пересчёт и чтение."""
    p_start = dt.date(2026, 12, 1)
    p_end = dt.date(2026, 12, 31)
    t_calc_1 = dt.datetime(2026, 12, 8, 12, 0, 0)
    t_calc_2 = dt.datetime(2026, 12, 9, 12, 0, 0)

    async with async_session_factory() as session:
        repo = KtuRepository(session)
        calc = KtuCalculator(repo)

        # Первый расчёт: u1=6 SP (Done), u2=4 SP (Done) -> 60% и 40% (сумма 100%)
        first = await calc.calculate_from_tasks(
            project_id=TEST_PROJECT_ID,
            tasks=[
                {"id": 1, "columnId": 12, "assignedTo": TEST_USER_1_ID, "storyPoints": 6},
                {"id": 2, "columnId": 12, "assignedTo": TEST_USER_2_ID, "complexity": 4},
                {"id": 3, "columnId": 12, "assignedTo": TEST_USER_3_ID},
            ],
            final_column_ids={12},
            period_start=p_start,
            period_end=p_end,
            calculated_at=t_calc_1,
        )
        assert sum((item.ktu_value for item in first), Decimal("0.00")) == Decimal("100.00")

        # Повторный расчёт (пересчёт после добавления незавершённой задачи u3 и снятия u2):
        # u1=6 SP (Done), u3=4 SP (In Progress) -> total=10 SP; u1=60%, u3=0%, старый u2 удалён
        await calc.calculate_from_tasks(
            project_id=TEST_PROJECT_ID,
            tasks=[
                {"id": 1, "columnId": 12, "assignedTo": TEST_USER_1_ID, "storyPoints": 6},
                {"id": 4, "columnId": 11, "assignedTo": TEST_USER_3_ID, "difficulty": 4},
            ],
            final_column_ids={12},
            period_start=p_start,
            period_end=p_end,
            calculated_at=t_calc_2,
        )

    # Проверяем чтение из отдельной async-сессии (данные реально закоммичены)
    async with async_session_factory() as read_session:
        read_calc = KtuCalculator(KtuRepository(read_session))
        by_project = await read_calc.get_by_project(
            TEST_PROJECT_ID,
            period_start=p_start,
            period_end=p_end,
        )
        by_user_1 = await read_calc.get_by_user(
            TEST_USER_1_ID,
            period_start=p_start,
            period_end=p_end,
        )
        rows_count = await read_session.scalar(
            select(func.count(KtuRecordModel.id)).where(
                KtuRecordModel.project_id == TEST_PROJECT_ID,
            ),
        )

    assert rows_count == 2
    assert [(r.user_id, r.ktu_value) for r in by_project] == [
        (TEST_USER_1_ID, Decimal("60.00")),
        (TEST_USER_3_ID, Decimal("0.00")),
    ]
    assert sum((r.ktu_value for r in by_project), Decimal("0.00")) <= Decimal("100.00")
    assert len(by_user_1) == 1 and by_user_1[0].user_sp_sum == Decimal("6.00")
