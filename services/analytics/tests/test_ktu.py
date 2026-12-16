import asyncio
import datetime as dt
from collections.abc import AsyncIterator, Mapping, Sequence
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.calculators.ktu import (
    KtuCalculator,
    extract_task_sp,
    resolve_ktu_period,
)
from app.config import settings
from app.infrastructure.db import KtuRecordModel
from app.infrastructure.php_client import PHPClient, PHPNotFoundError
from app.infrastructure.repositories import KtuRepository, KtuUpsertPayload

TEST_PROJECT_ID = 9960
TEST_USER_1_ID = 999301
TEST_USER_2_ID = 999302
TEST_USER_3_ID = 999303


def _make_task(
    task_id: int,
    *,
    column_id: int,
    assigned_to: int | None,
    stickers: Sequence[Mapping[str, Any]] | None = None,
    created_at: str = "2026-12-02 10:00:00",
    updated_at: str = "2026-12-05 10:00:00",
    deleted_at: str | None = None,
    completed_at: str | None = None,
) -> dict[str, Any]:
    """Собирает задачу строго в формате PHP TaskDto + StickerDto."""
    task: dict[str, Any] = {
        "id": task_id,
        "columnId": column_id,
        "assignedTo": assigned_to,
        "stickers": list(stickers) if stickers is not None else [],
        "createdAt": created_at,
        "updatedAt": updated_at,
        "deletedAt": deleted_at,
    }
    if completed_at is not None:
        task["completedAt"] = completed_at
    return task


async def _cleanup_ktu_rows(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Удаляет тестовые записи КТУ из MySQL."""
    async with session_factory() as session:
        await session.execute(
            delete(KtuRecordModel).where(KtuRecordModel.project_id == TEST_PROJECT_ID),
        )
        await session.commit()


@pytest_asyncio.fixture
async def ktu_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Изолирует тесты в MySQL через локальный NullPool engine без dispose глобального engine."""
    test_engine = create_async_engine(settings.mysql_dsn, poolclass=NullPool)
    session_factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    await _cleanup_ktu_rows(session_factory)
    try:
        yield session_factory
    finally:
        await _cleanup_ktu_rows(session_factory)
        await test_engine.dispose()


def test_resolve_ktu_period_defaults_timezone_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет дефолтный период с учётом get_current_analytics_date и валидацию границ."""
    monkeypatch.setattr(
        "app.calculators.ktu.get_current_analytics_date",
        lambda: dt.date(2026, 2, 14),
    )
    assert resolve_ktu_period() == (dt.date(2026, 2, 1), dt.date(2026, 2, 28))

    assert resolve_ktu_period(reference_date=dt.date(2026, 11, 5)) == (
        dt.date(2026, 11, 1),
        dt.date(2026, 11, 30),
    )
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


def test_extract_task_sp_contract_priority_and_exclusions() -> None:
    """Проверяет контракт стикеров, приоритет SP -> complexity -> difficulty и исключения."""
    # Несколько SP-стикеров суммируются
    task_multi_sp = _make_task(
        1,
        column_id=12,
        assigned_to=1,
        stickers=[
            {"name": "SP", "data": {"value": 3}},
            {"name": "SP", "data": {"value": 2.5}},
            {"name": "bug", "data": None},
        ],
    )
    assert extract_task_sp(task_multi_sp) == Decimal("5.5")

    # Детерминированный приоритет: SP важнее complexity и difficulty независимо от порядка в списке
    task_sp_wins = _make_task(
        2,
        column_id=12,
        assigned_to=1,
        stickers=[
            {"name": "difficulty", "data": {"value": 2}},
            {"name": "complexity", "data": {"value": 4}},
            {"name": "SP", "data": {"value": 7}},
        ],
    )
    assert extract_task_sp(task_sp_wins) == Decimal("7")

    # Детерминированный приоритет: complexity важнее difficulty даже если difficulty идёт первым
    task_complexity_wins = _make_task(
        3,
        column_id=12,
        assigned_to=1,
        stickers=[
            {"name": "difficulty", "data": {"value": 2}},
            {"name": "complexity", "data": {"value": 4}},
        ],
    )
    assert extract_task_sp(task_complexity_wins) == Decimal("4")

    # Fallback на difficulty
    task_difficulty = _make_task(
        4,
        column_id=12,
        assigned_to=1,
        stickers=[{"name": "difficulty", "data": {"value": "1.5"}}],
    )
    assert extract_task_sp(task_difficulty) == Decimal("1.5")

    # Несуществующие в PHP TaskDto верхнеуровневые поля не обходят контракт стикеров
    assert extract_task_sp({"id": 5, "storyPoints": 8, "complexity": 4, "difficulty": 2}) is None

    # Неконтрактные стикеры, нулевые/отрицательные/нечисловые значения и удалённые задачи -> None
    assert extract_task_sp(_make_task(6, column_id=12, assigned_to=1, stickers=[])) is None
    assert (
        extract_task_sp(
            _make_task(7, column_id=12, assigned_to=1, stickers=[{"name": "SP: 5", "data": None}]),
        )
        is None
    )
    assert (
        extract_task_sp(
            _make_task(
                8,
                column_id=12,
                assigned_to=1,
                stickers=[{"name": "SP", "data": {"points": 5}}],
            ),
        )
        is None
    )
    assert (
        extract_task_sp(
            _make_task(
                9,
                column_id=12,
                assigned_to=1,
                stickers=[{"name": "SP", "data": {"value": 0}}],
            ),
        )
        is None
    )
    assert (
        extract_task_sp(
            _make_task(
                10,
                column_id=12,
                assigned_to=1,
                stickers=[{"name": "complexity", "data": {"value": "hard"}}],
            ),
        )
        is None
    )
    assert (
        extract_task_sp(
            _make_task(
                11,
                column_id=12,
                assigned_to=1,
                stickers=[{"name": "SP", "data": {"value": 5}}],
                deleted_at="2026-12-05 10:00:00",
            ),
        )
        is None
    )


@pytest.mark.asyncio
async def test_unit_ktu_empty_project_handles_zero_division() -> None:
    """Проект без задач с валидным SP возвращает [] и очищает устаревшие записи под локом."""
    repo = AsyncMock(spec=KtuRepository)
    calc = KtuCalculator(repo)
    p_start = dt.date(2026, 12, 1)
    p_end = dt.date(2026, 12, 31)

    empty_res = await calc.calculate_from_tasks(
        project_id=10,
        tasks=[
            _make_task(1, column_id=12, assigned_to=1, stickers=[]),
            _make_task(
                2,
                column_id=10,
                assigned_to=2,
                stickers=[{"name": "SP", "data": {"value": 0}}],
            ),
        ],
        final_column_ids={12},
        period_start=p_start,
        period_end=p_end,
    )

    assert empty_res == []
    repo.replace_project_period.assert_awaited_once_with(
        project_id=10,
        period_start=p_start,
        period_end=p_end,
        records=(),
        commit=True,
    )


@pytest.mark.asyncio
async def test_unit_ktu_formula_carryover_unfinished_and_invalid_dates() -> None:
    """Проверяет формулу КТУ, переходящую между месяцами активную задачу и отсев битых дат."""
    repo = AsyncMock(spec=KtuRepository)
    calc = KtuCalculator(repo)
    p_start = dt.date(2026, 12, 1)
    p_end = dt.date(2026, 12, 31)
    calc_dt = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)

    # В знаменателе за декабрь:
    # - id=1: 5 SP (u1, Done в декабре)
    # - id=2: 3 SP (u2, Done в декабре, complexity-стикер)
    # - id=3: 2 SP (u2, In Progress — создана в ноябре, не менялась в декабре -> в знаменателе)
    # Итого total_sp = 10 SP; u1 = 50.00%, u2 = 30.00%.
    # Исключаются: id=4 (без SP), id=5 (Done в ноябре), id=6 (удалена),
    # id=7 (активна, но создана в январе 2027), id=8 (битая дата), id=9 (без дат вообще).
    tasks: list[dict[str, Any]] = [
        _make_task(
            1,
            column_id=12,
            assigned_to=101,
            stickers=[{"name": "SP", "data": {"value": 5}}],
            created_at="2026-12-01 09:00:00",
            updated_at="2026-12-05 10:00:00",
        ),
        _make_task(
            2,
            column_id=12,
            assigned_to=102,
            stickers=[{"name": "complexity", "data": {"value": 3}}],
            created_at="2026-12-02 09:00:00",
            updated_at="2026-12-06 10:00:00",
        ),
        _make_task(
            3,
            column_id=11,
            assigned_to=102,
            stickers=[{"name": "difficulty", "data": {"value": 2}}],
            created_at="2026-11-15 10:00:00",
            updated_at="2026-11-20 10:00:00",
        ),
        _make_task(
            4,
            column_id=12,
            assigned_to=101,
            stickers=[],
            created_at="2026-12-03 10:00:00",
            updated_at="2026-12-07 10:00:00",
        ),
        _make_task(
            5,
            column_id=12,
            assigned_to=101,
            stickers=[{"name": "SP", "data": {"value": 10}}],
            created_at="2026-11-10 10:00:00",
            updated_at="2026-11-20 10:00:00",
        ),
        _make_task(
            6,
            column_id=12,
            assigned_to=101,
            stickers=[{"name": "SP", "data": {"value": 7}}],
            created_at="2026-12-01 10:00:00",
            updated_at="2026-12-08 10:00:00",
            deleted_at="2026-12-08 10:00:00",
        ),
        _make_task(
            7,
            column_id=11,
            assigned_to=102,
            stickers=[{"name": "SP", "data": {"value": 4}}],
            created_at="2027-01-05 10:00:00",
            updated_at="2027-01-05 10:00:00",
        ),
        _make_task(
            8,
            column_id=12,
            assigned_to=101,
            stickers=[{"name": "SP", "data": {"value": 9}}],
            created_at="not-a-date",
            updated_at="also-bad",
        ),
        {
            "id": 9,
            "columnId": 12,
            "assignedTo": 101,
            "stickers": [{"name": "SP", "data": {"value": 6}}],
            "deletedAt": None,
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
    repo.replace_project_period.assert_awaited_once_with(
        project_id=10,
        period_start=p_start,
        period_end=p_end,
        records=[
            KtuUpsertPayload(
                user_id=101,
                user_sp_sum=Decimal("5.00"),
                total_sp_sum=Decimal("10.00"),
                ktu_value=Decimal("50.00"),
                calculated_at=dt.datetime(2026, 12, 10, 12, 0, 0),
            ),
            KtuUpsertPayload(
                user_id=102,
                user_sp_sum=Decimal("3.00"),
                total_sp_sum=Decimal("10.00"),
                ktu_value=Decimal("30.00"),
                calculated_at=dt.datetime(2026, 12, 10, 12, 0, 0),
            ),
        ],
        commit=True,
    )


@pytest.mark.asyncio
async def test_unit_ktu_completed_at_precedence_rounding_and_member_ids() -> None:
    """Проверяет приоритет completedAt, округление ROUND_DOWN (сумма <= 100%) и member_ids."""
    repo = AsyncMock(spec=KtuRepository)
    calc = KtuCalculator(repo)
    p_start = dt.date(2026, 12, 1)
    p_end = dt.date(2026, 12, 31)

    # 6 участников по 1/6 SP -> 16.66% каждый, сумма 99.96% <= 100.00%
    six_tasks = [
        _make_task(
            i,
            column_id=12,
            assigned_to=200 + i,
            stickers=[{"name": "SP", "data": {"value": 1}}],
            created_at="2026-12-01 10:00:00",
            updated_at="2026-12-10 10:00:00",
        )
        for i in range(1, 7)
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

    # completedAt имеет приоритет над updatedAt; участник без задач получает 0.00%
    edge_res = await calc.calculate_from_tasks(
        project_id=10,
        tasks=[
            _make_task(
                10,
                column_id=12,
                assigned_to=301,
                stickers=[{"name": "SP", "data": {"value": 5}}],
                created_at="2026-11-20 10:00:00",
                completed_at="2026-12-05 10:00:00",
                updated_at="2027-01-02 10:00:00",
            ),
            _make_task(
                11,
                column_id=12,
                assigned_to=None,
                stickers=[{"name": "SP", "data": {"value": 5}}],
                created_at="2026-12-01 10:00:00",
                updated_at="2026-12-06 10:00:00",
            ),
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
async def test_unit_calculate_for_project_with_php_client_and_members() -> None:
    """calculate_for_project загружает колонки, задачи и участников (участник без задач -> 0%)."""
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
        _make_task(
            1,
            column_id=12,
            assigned_to=501,
            stickers=[{"name": "SP", "data": {"value": 8}}],
            created_at="2026-12-01 10:00:00",
            updated_at="2026-12-05 10:00:00",
        ),
        _make_task(
            2,
            column_id=10,
            assigned_to=502,
            stickers=[{"name": "SP", "data": {"value": 2}}],
            created_at="2026-12-02 10:00:00",
            updated_at="2026-12-03 10:00:00",
        ),
    ]
    php_client.get_project_members.return_value = [
        {"projectId": 10, "userId": 501, "role": "owner"},
        {"projectId": 10, "userId": 502, "role": "member"},
        {"projectId": 10, "userId": 503, "role": "member"},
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
    php_client.get_project_members.assert_awaited_once_with(10, token="secret-token")
    assert [(r.user_id, r.ktu_value) for r in res] == [
        (501, Decimal("80.00")),
        (502, Decimal("0.00")),
        (503, Decimal("0.00")),
    ]


@pytest.mark.asyncio
async def test_unit_calculate_for_project_propagates_404_on_members() -> None:
    """calculate_for_project не подменяет PHP 404 на пустой список участников и не затирает КТУ."""
    repo = AsyncMock(spec=KtuRepository)
    php_client = AsyncMock(spec=PHPClient)
    php_client.get_project_columns.return_value = [
        {"id": 12, "name": "Done", "isFinal": True},
    ]
    php_client.get_project_tasks_metadata.return_value = [
        _make_task(
            1,
            column_id=12,
            assigned_to=501,
            stickers=[{"name": "SP", "data": {"value": 8}}],
            created_at="2026-12-01 10:00:00",
            updated_at="2026-12-05 10:00:00",
        ),
    ]
    php_client.get_project_members.side_effect = PHPNotFoundError(
        "Resource not found: /project/10/member",
    )

    calc = KtuCalculator(repo, php_client=php_client)
    with pytest.raises(PHPNotFoundError):
        await calc.calculate_for_project(
            10,
            period_start=dt.date(2026, 12, 1),
            period_end=dt.date(2026, 12, 31),
            persist=True,
        )

    repo.replace_project_period.assert_not_awaited()


@pytest.mark.asyncio
async def test_unit_get_by_project_and_user_apply_default_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_by_project и get_by_user применяют текущий месяц по умолчанию при None-границах."""
    monkeypatch.setattr(
        "app.calculators.ktu.get_current_analytics_date",
        lambda: dt.date(2026, 12, 15),
    )
    repo = AsyncMock(spec=KtuRepository)
    repo.get_by_project.return_value = []
    repo.get_by_user.return_value = []
    calc = KtuCalculator(repo)

    await calc.get_by_project(10)
    repo.get_by_project.assert_awaited_once_with(
        project_id=10,
        period_start=dt.date(2026, 12, 1),
        period_end=dt.date(2026, 12, 31),
    )

    await calc.get_by_user(42)
    repo.get_by_user.assert_awaited_once_with(
        user_id=42,
        period_start=dt.date(2026, 12, 1),
        period_end=dt.date(2026, 12, 31),
    )


@pytest.mark.asyncio
async def test_integration_ktu_persistence_recalculation_and_reads(
    ktu_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Сквозной тест: сохранение КТУ в analytics_ktu_records, пересчёт и чтение."""
    p_start = dt.date(2026, 12, 1)
    p_end = dt.date(2026, 12, 31)
    t_calc_1 = dt.datetime(2026, 12, 8, 12, 0, 0)
    t_calc_2 = dt.datetime(2026, 12, 9, 12, 0, 0)

    async with ktu_session_factory() as session:
        calc = KtuCalculator(KtuRepository(session))

        # Первый расчёт: u1=6 SP (Done), u2=4 complexity (Done) -> 60% и 40% (сумма 100%)
        first = await calc.calculate_from_tasks(
            project_id=TEST_PROJECT_ID,
            tasks=[
                _make_task(
                    1,
                    column_id=12,
                    assigned_to=TEST_USER_1_ID,
                    stickers=[{"name": "SP", "data": {"value": 6}}],
                ),
                _make_task(
                    2,
                    column_id=12,
                    assigned_to=TEST_USER_2_ID,
                    stickers=[{"name": "complexity", "data": {"value": 4}}],
                ),
                _make_task(3, column_id=12, assigned_to=TEST_USER_3_ID, stickers=[]),
            ],
            final_column_ids={12},
            period_start=p_start,
            period_end=p_end,
            calculated_at=t_calc_1,
        )
        assert sum((item.ktu_value for item in first), Decimal("0.00")) == Decimal("100.00")

        # Повторный расчёт: u1=6 SP (Done), u3=4 difficulty (в работе) -> u1=60%, u3=0%, u2 удалён
        await calc.calculate_from_tasks(
            project_id=TEST_PROJECT_ID,
            tasks=[
                _make_task(
                    1,
                    column_id=12,
                    assigned_to=TEST_USER_1_ID,
                    stickers=[{"name": "SP", "data": {"value": 6}}],
                ),
                _make_task(
                    4,
                    column_id=11,
                    assigned_to=TEST_USER_3_ID,
                    stickers=[{"name": "difficulty", "data": {"value": 4}}],
                ),
            ],
            final_column_ids={12},
            period_start=p_start,
            period_end=p_end,
            calculated_at=t_calc_2,
        )

    async with ktu_session_factory() as read_session:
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


@pytest.mark.asyncio
async def test_integration_ktu_concurrent_recalculation_no_deadlock(
    ktu_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Параллельные пересчёты КТУ одного проекта сериализуются advisory-локом без deadlock."""
    p_start = dt.date(2026, 12, 1)
    p_end = dt.date(2026, 12, 31)
    tasks = [
        _make_task(
            1,
            column_id=12,
            assigned_to=TEST_USER_1_ID,
            stickers=[{"name": "SP", "data": {"value": 6}}],
        ),
        _make_task(
            2,
            column_id=12,
            assigned_to=TEST_USER_2_ID,
            stickers=[{"name": "SP", "data": {"value": 4}}],
        ),
    ]

    async def _recalculate() -> None:
        async with ktu_session_factory() as session:
            calc = KtuCalculator(KtuRepository(session))
            await calc.calculate_from_tasks(
                project_id=TEST_PROJECT_ID,
                tasks=tasks,
                final_column_ids={12},
                period_start=p_start,
                period_end=p_end,
                member_ids={TEST_USER_1_ID, TEST_USER_2_ID, TEST_USER_3_ID},
            )

    await asyncio.gather(_recalculate(), _recalculate())

    async with ktu_session_factory() as read_session:
        read_calc = KtuCalculator(KtuRepository(read_session))
        rows = await read_calc.get_by_project(
            TEST_PROJECT_ID,
            period_start=p_start,
            period_end=p_end,
        )

    assert [(r.user_id, r.ktu_value) for r in rows] == [
        (TEST_USER_1_ID, Decimal("60.00")),
        (TEST_USER_2_ID, Decimal("40.00")),
        (TEST_USER_3_ID, Decimal("0.00")),
    ]
